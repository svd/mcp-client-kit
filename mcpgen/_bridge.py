"""Standalone MCP backend.

Everything above this file (generated wrappers, codegen, seam) is unchanged —
only this backend swaps. Auth uses the official `mcp` SDK OAuthClientProvider with a thin
FileTokenStorage that stores an absolute `expires_at` per token.

Pre-flight refresh: `get_tokens()` returns None for a near/expired access token
(see below). To stop that None from reaching the SDK — which would trigger a full
browser re-auth (authorization_code flow) instead of a silent refresh —
`_pre_flight_refresh()` renews the access token out-of-band (plain httpx, RFC 8414
discovery) before the session opens.

Why pre-flight is load-bearing, not why the SDK "cannot refresh": the SDK's
`async_auth_flow` does have a silent `refresh_token`-grant branch, but it is
unreachable for a fresh-process CLI. `_initialize()` loads tokens from storage
without calling `update_token_expiry`, so `token_expiry_time` stays None and
`is_token_valid()` reports any disk-loaded access token as valid whatever its real
expiry. The stale token goes out blind, the resource server answers 401, and on 401
the SDK runs `authorization_code` (browser), not a refresh grant.

The `get_tokens` None-gate is a cheap backstop: it short-circuits one 401 round-trip
when pre-flight fails for other reasons.

VERSION-SENSITIVE: verified against mcp 1.27.2 (dep bounded `<2`) with
eval_preflight.py. If a future SDK calls `update_token_expiry` inside `_initialize`,
the cold-start gap closes and the SDK's own proactive refresh fires — re-run
eval_preflight.py and re-evaluate whether pre-flight is still needed.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import errno as _errno
import json
import logging
import os
import re
import shlex
import stat
import sys
import threading
import time
import warnings
import weakref
import webbrowser
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, TypeVar
from urllib.parse import parse_qs, parse_qsl, urlparse

import anyio
import httpx
from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider, OAuthRegistrationError, TokenStorage
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.shared.auth import (
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthToken,
)
from mcp.shared.exceptions import McpError
from mcp.types import (
    METHOD_NOT_FOUND,
    BlobResourceContents,
    CallToolResult,
    InitializeResult,
    PaginatedRequestParams,
    ReadResourceResult,
    TextResourceContents,
)
from pydantic import AnyUrl, TypeAdapter, UrlConstraints

if sys.version_info < (3, 11):  # pragma: no cover - version-gated
    # ExceptionGroup became a builtin in 3.11. anyio requires this backport below
    # that, so it is present wherever the MCP SDK is; the isinstance checks in
    # _carries_interrupt and _describe need the same class anyio raises.
    from exceptiongroup import BaseExceptionGroup

_T = TypeVar("_T")

DEFAULT_CREDS_PATH = Path.home() / ".mcpgen" / "credentials.json"
DEFAULT_CONFIG_PATH = Path.home() / ".mcpgen" / "config.json"

_PENDING_KEY = "pending_login"
"""Key of the pending-login record `_login.begin_login()` keeps in a server's credential
entry. Defined here because `migrate_creds` reads it too."""

# Credential backend — selects where OAuth tokens are stored.
# Resolution order (first wins):
#   1. CLI --cred-backend flag (passed through to FileTokenStorage)
#   2. MCPGEN_CRED_BACKEND env var
#   3. ~/.mcpgen/config.json  "cred_backend" key
#   4. default: "file"
_CRED_BACKEND_ENV = "MCPGEN_CRED_BACKEND"
_VALID_BACKENDS: frozenset[str] = frozenset({"file", "keyring", "auto"})
_KEYRING_SERVICE: str = "mcpgen"
_KEYRING_USER: str = "credentials"

_KEYRING_LOCK_PATH: Path = DEFAULT_CREDS_PATH.with_name("keyring")
"""Lock rendezvous for the keyring store.

The keyring holds one global item under the fixed service and user above, so its lock
path is fixed too — `--creds` is ignored on this backend and keying the lock on it would
put two processes on different sidecars around the same item. `_store_lock` appends
`.lock`, so the file lands at `~/.mcpgen/keyring.lock`."""


def _load_client_config(path: Path | None = None) -> dict:
    """Load ~/.mcpgen/config.json (or override path). Returns {} if absent/invalid."""
    target = path or DEFAULT_CONFIG_PATH
    if not target.exists():
        return {}
    try:
        return json.loads(target.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _save_client_config(updates: dict, path: Path | None = None) -> None:
    """Merge *updates* into the client config file, creating it if absent.

    Reads the existing config (if any), overlays *updates*, then writes back
    atomically with 0600 permissions. Other keys in the config are preserved.
    """
    target = path or DEFAULT_CONFIG_PATH
    data = _load_client_config(target)
    data.update(updates)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.tmp.{os.getpid()}")  # see FileTokenStorage._file_save
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(data, indent=2).encode())
    except BaseException:
        os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.close(fd)
    os.replace(tmp, target)


def resolve_cred_backend(cli_value: str | None = None) -> str:
    """Return the resolved credential backend name.

    Resolution order: CLI arg → MCPGEN_CRED_BACKEND env → config file → "file".
    Raises ValueError for unknown values at any level.
    """
    if cli_value is not None:
        if cli_value not in _VALID_BACKENDS:
            raise ValueError(f"Unknown cred backend {cli_value!r}. Valid choices: {sorted(_VALID_BACKENDS)}")
        return cli_value
    env = os.environ.get(_CRED_BACKEND_ENV)
    if env:
        if env not in _VALID_BACKENDS:
            raise ValueError(f"{_CRED_BACKEND_ENV}={env!r} unknown. Valid choices: {sorted(_VALID_BACKENDS)}")
        return env
    cfg = _load_client_config()
    backend = cfg.get("cred_backend")
    if backend:
        if backend not in _VALID_BACKENDS:
            raise ValueError(f"config cred_backend={backend!r} unknown. Valid choices: {sorted(_VALID_BACKENDS)}")
        return backend
    return "file"


def _detect_keyring() -> str:
    """Return 'keyring' if a working OS keyring backend is available, else 'file'."""
    try:
        import keyring as _kr

        ring = _kr.get_keyring()
        module = getattr(type(ring), "__module__", "") or ""
        if "fail" in module:
            return "file"
        return "keyring"
    except Exception:
        return "file"


# ── Raw keyring helpers (raise on error — no silent fallback) ────────────────


def _require_store(parsed: object, doc: str) -> dict:
    """*parsed* if it is a credential store, else raise as if the bytes had not parsed.

    A store is a JSON *object* keyed by server name. `[]`, `null`, `42` and a bare string
    all parse cleanly and are none of them a store, usually from a bad hand-edit.

    The raise is `json.JSONDecodeError` at offset 0 — the defect is the top-level value —
    so every existing reader of the store, including `login()`'s quarantine, handles a
    wrong-shaped store the same way it handles unparseable bytes.
    """
    if not isinstance(parsed, dict):
        raise json.JSONDecodeError(f"credential store is not a JSON object (got {type(parsed).__name__})", doc, 0)
    return parsed


def _keyring_read_raw() -> dict:
    """Read all credentials from the OS keyring. Raises on any failure."""
    import keyring as _kr  # lazy — tests can monkeypatch sys.modules["keyring"]

    raw = _kr.get_password(_KEYRING_SERVICE, _KEYRING_USER)
    return _require_store(json.loads(raw), raw) if raw else {}


def _keyring_write_raw(data: dict) -> None:
    """Write all credentials to the OS keyring. Raises on any failure."""
    import keyring as _kr

    _kr.set_password(_KEYRING_SERVICE, _KEYRING_USER, json.dumps(data, indent=2))


def _keyring_clear_raw() -> None:
    """Delete the credentials entry from the OS keyring (no-op if absent).

    Only suppresses PasswordDeleteError (entry not found). All other failures
    — locked keychain, access denied, backend error — propagate so callers
    can surface them rather than falsely reporting deletion success.
    """
    import keyring as _kr

    try:
        _kr.delete_password(_KEYRING_SERVICE, _KEYRING_USER)
    except _kr.errors.PasswordDeleteError:
        pass  # already absent


# Named HTTP+OAuth servers are loaded from a user config — never hardcoded, so no
# org-specific endpoints land in this repo. Search order:
#   1. $MCPGEN_SERVERS                        (explicit path)
#   2. ~/.mcpgen/servers.json                 ({"name": "url", ...} or mcpServers)
#   3. ./.mcp.json                            (Claude Code format: {"mcpServers": {...}})
# The first readable one is the main config. Every ~/.mcpgen/servers.d/*.json is then read,
# in name order, and adds the servers the main config and earlier drop-ins do not name; an
# explicit config_path reads that file alone. Any name not found is treated as a raw URL
# (no auth). See servers.example.json.
_SERVERS_CONFIG_ENV = "MCPGEN_SERVERS"
_SERVERS_SEARCH = [
    Path.home() / ".mcpgen" / "servers.json",
    Path.cwd() / ".mcp.json",
]
_SERVERS_DROPIN_DIR = Path.home() / ".mcpgen" / "servers.d"
_servers_cache: dict[str, str] | None = None
# Per-server OAuth client_name overrides, keyed by server name. Populated alongside
# _servers_cache by servers(). A server with no override in config is absent here and
# falls back to the default template (see _resolve_client_name()).
_client_names_cache: dict[str, str] = {}
# Stdio server specs keyed by server name. Each value is a dict with keys "command"
# (str), "args" (list[str]), and "env" (dict[str, str] | None). Populated alongside
# _servers_cache by servers() from config entries that have "command" but no "url".
_stdio_cache: dict[str, dict] = {}
# Static HTTP headers keyed by server name. Populated alongside _servers_cache by
# servers() from config entries that have both "url" and "headers". Values in "headers"
# have ``${VAR}`` references expanded at parse time (same as stdio "env").
_headers_cache: dict[str, dict[str, str]] = {}
# Declared transport type keyed by server name, e.g. {"legacy": "sse"}. Populated
# alongside _servers_cache by servers(). Only entries with an explicit "type" are
# present. Used to refuse SSE up front — this client has no SSE transport adapter,
# and without the guard an SSE URL silently takes the Streamable HTTP path.
_types_cache: dict[str, str] = {}
# Pre-registered OAuth clients keyed by server name, from an entry's "oauthClient" block.
# Populated alongside _servers_cache by servers(); see _parse_static_clients().
_static_clients_cache: dict[str, dict] = {}


def _filter_str_dict(raw: dict, *, require_nonempty_key: bool = False) -> dict[str, str]:
    """Filter a raw config dict to {str: str} keeping only scalar (non-bool) values.

    Values have ``${VAR}`` references expanded against the host environment.
    Entries with non-scalar values are dropped silently.  When
    ``require_nonempty_key`` is True, entries with empty-string keys are also
    dropped (used for HTTP headers where RFC 9110 forbids empty field names).
    """
    result = {}
    for k, v in raw.items():
        if isinstance(v, (str, int, float)) and not isinstance(v, bool):
            sk = str(k)
            if require_nonempty_key and not sk:
                continue
            result[sk] = os.path.expandvars(str(v))
    return result


def _parse_servers(
    raw: dict,
) -> tuple[dict[str, str], dict[str, str], dict[str, dict], dict[str, dict[str, str]]]:
    """Parse config into ({name: url}, {name: client_name}, {name: stdio_spec}, {name: headers}).

    Accept {"name": "url"} or Claude Code {"mcpServers": {"name": {"url": ...}}}.
    The dict form may carry an optional "clientName" (or "client_name" alias) that
    overrides the OAuth client_name sent at Dynamic Client Registration.

    Stdio entries (those with "command" but no "url") are collected in the third
    return dict.  Each stdio_spec has keys "command" (str), "args" (list[str]), and
    "env" (dict[str, str] | None).  Values in "env" have ``${VAR}`` references
    expanded against the host environment so secrets stored as env-var references
    resolve at parse time.

    HTTP entries with a "headers" dict have those headers collected in the fourth
    return dict with ``${VAR}`` references expanded, enabling static header auth
    (e.g. ``Authorization: Bearer ${GITHUB_PAT}``) without ``--bearer``.
    """
    block = raw.get("mcpServers", raw)
    urls: dict[str, str] = {}
    names: dict[str, str] = {}
    cmds: dict[str, dict] = {}
    hdrs: dict[str, dict[str, str]] = {}
    for name, val in block.items():
        if isinstance(val, str):
            urls[name] = val
        elif isinstance(val, dict) and val.get("url"):
            urls[name] = val["url"]
            override = val.get("clientName") or val.get("client_name")
            if override:
                names[name] = override
            raw_headers = val.get("headers") or {}
            if isinstance(raw_headers, dict):
                parsed_h = _filter_str_dict(raw_headers, require_nonempty_key=True)
                if parsed_h:
                    hdrs[name] = parsed_h
        elif isinstance(val, dict) and val.get("command"):
            raw_args = val.get("args") or []
            args = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
            raw_env = val.get("env") or {}
            env: dict[str, str] | None = None
            if isinstance(raw_env, dict):
                parsed_e = _filter_str_dict(raw_env)
                if parsed_e:
                    env = parsed_e
            cmds[name] = {"command": str(val["command"]), "args": args, "env": env}
    return urls, names, cmds, hdrs


def _parse_server_types(raw: dict) -> dict[str, str]:
    """Return {name: declared transport type} for entries carrying an explicit "type".

    Kept separate from _parse_servers() so that function's 4-tuple contract, which
    several callers unpack positionally, stays stable.
    """
    block = raw.get("mcpServers", raw)
    types: dict[str, str] = {}
    for name, val in block.items():
        if isinstance(val, dict):
            declared = val.get("type")
            if isinstance(declared, str) and declared:
                types[name] = declared.lower()
    return types


_STATIC_CLIENT_KEYS = {
    "client_id": ("clientId", "client_id"),
    "client_secret": ("clientSecret", "client_secret"),
    "redirect_uris": ("redirectUris", "redirect_uris"),
    "token_endpoint_auth_method": ("tokenEndpointAuthMethod", "token_endpoint_auth_method"),
    "issuer": ("issuer",),
}


_ENV_REF = re.compile(r"\$\{(\w+)\}")


def _expand_env_refs(text: str) -> str:
    """*text* with each ``${VAR}`` replaced by VAR's value; an unset VAR's reference stays.

    Only the braced form: a client secret may contain a bare ``$NAME`` or ``%NAME%``,
    which ``os.path.expandvars`` would replace.
    """
    return _ENV_REF.sub(lambda m: os.environ.get(m.group(1), m.group(0)), text)


def _parse_static_clients(raw: dict) -> dict[str, dict]:
    """Return {name: client} for HTTP entries carrying an "oauthClient" block.

    Each client is ``{"client_id", "client_secret", "redirect_uris", "token_endpoint_auth_method", "issuer"}``
    with absent members as None (``redirect_uris`` as ``[]``), read from the camelCase keys or
    their snake_case aliases. String values have ``${VAR}`` references expanded, so a secret
    can stay in the environment. A ``redirect_uris`` that is not a list of strings is kept
    as written, for ``StaticClient`` to refuse when the client is used: an empty list would
    lift the restriction to registered URIs. A block without a client id is dropped. Kept
    apart from _parse_servers() for the same reason as _parse_server_types().
    """
    block = raw.get("mcpServers", raw)
    clients: dict[str, dict] = {}
    for name, val in block.items():
        spec = val.get("oauthClient") if isinstance(val, dict) else None
        if not isinstance(spec, dict):
            continue
        client: dict[str, Any] = {}
        for member, keys in _STATIC_CLIENT_KEYS.items():
            value = next((spec[k] for k in keys if k in spec), None)
            if member == "redirect_uris":
                if value is None:
                    client[member] = []
                elif isinstance(value, list) and all(isinstance(u, str) for u in value):
                    client[member] = [_expand_env_refs(u) for u in value]
                else:
                    client[member] = value
            else:
                client[member] = _expand_env_refs(value) if isinstance(value, str) and value else None
        if client["client_id"]:
            clients[name] = client
    return clients


def server_config(server_name: str, *, config_path: str | Path | None = None) -> tuple[dict[str, str], dict | None]:
    """The {name: url} registry and *server_name*'s parsed "oauthClient" block (or None).

    Both come from one `servers()` read, so an explicit *config_path*, which is read fresh
    on every call, is read once and the two cannot come from different versions of it.
    """
    known = servers(config_path=config_path)
    client = _static_clients_cache.get(server_name)
    return known, (dict(client) if client else None)


def servers(*, refresh: bool = False, config_path: str | Path | None = None) -> dict[str, str]:
    """Return the {name: url} registry loaded from user config (cached).

    config_path: if given, read that file exclusively (authoritative — no env or
    search-order fallback) and always fresh, bypassing the cache.  A missing or
    unparseable explicit config raises rather than silently returning an empty dict.
    """
    if config_path is None and _servers_cache is not None and not refresh:
        return _servers_cache
    if config_path is not None:
        # Authoritative path — fail fast, no search-order fallback.
        path = Path(config_path)
        if not path.exists():
            raise FileNotFoundError(f"config not found: {config_path}")
        try:
            block = _read_server_block(path)
        except (json.JSONDecodeError, OSError, AttributeError) as e:
            raise ValueError(f"failed to parse config {path}: {e}") from e
        return _load_registry(block)
    candidates: list[Path] = []
    if os.environ.get(_SERVERS_CONFIG_ENV):
        candidates.append(Path(os.environ[_SERVERS_CONFIG_ENV]))
    candidates += _SERVERS_SEARCH
    block, owner = {}, {}
    for path in candidates:
        if path.exists():
            try:
                block = _read_server_block(path)
            except (json.JSONDecodeError, OSError, AttributeError):
                continue
            owner = dict.fromkeys(block, path)
            break
    _add_dropins(block, owner)
    return _load_registry(block)


def _read_server_block(path: Path) -> dict:
    """The server entries of the config at *path*: its ``mcpServers`` mapping, or the whole
    file in the flat ``{"name": "url"}`` form. Raises AttributeError when either is not a
    mapping, and whatever the read or the JSON parse raises."""
    raw = json.loads(path.read_text())
    if not isinstance(raw, dict):
        raise AttributeError(f"expected a JSON object, got {type(raw).__name__}")
    block = raw.get("mcpServers", raw)
    if not isinstance(block, dict):
        raise AttributeError(f"expected mcpServers to be an object, got {type(block).__name__}")
    return dict(block)


def _add_dropins(block: dict, owner: dict[str, Path]) -> None:
    """Add the entries of each ``_SERVERS_DROPIN_DIR/*.json``, in name order, to *block*.

    A name *block* already holds keeps its entry, so the main config wins over every drop-in
    and an earlier drop-in over a later one; each clash is printed with both files. *owner*
    maps each name to the file its entry came from. A drop-in that cannot be read or is not a
    server mapping is skipped with a note. Notes are printed, not ``warnings.warn``, for the
    reason ``_report_unlocked`` gives.
    """
    try:
        paths = sorted(p for p in _SERVERS_DROPIN_DIR.glob("*.json") if p.is_file())
    except OSError:
        return
    for path in paths:
        try:
            entries = _read_server_block(path)
        except (json.JSONDecodeError, OSError, AttributeError) as e:
            print(f"[mcpgen] note: skipping server drop-in {path}: {e}", file=sys.stderr)
            continue
        for name, entry in entries.items():
            if name in block:
                print(
                    f"[mcpgen] note: server {name!r} in {path} is shadowed by {owner[name]}",
                    file=sys.stderr,
                )
                continue
            block[name] = entry
            owner[name] = path


def _load_registry(block: dict) -> dict[str, str]:
    """Fill the server caches from the merged server entries *block*; return the {name: url} registry."""
    global _servers_cache, _client_names_cache, _stdio_cache, _headers_cache, _types_cache, _static_clients_cache
    raw = {"mcpServers": block}
    _servers_cache, _client_names_cache, _stdio_cache, _headers_cache = _parse_servers(raw)
    _types_cache = _parse_server_types(raw)
    _static_clients_cache = _parse_static_clients(raw)
    return _servers_cache


def _resolve_client_name(server_name: str) -> str:
    """OAuth client_name for a server: config override, else default template."""
    if _servers_cache is None:
        servers()
    return _client_names_cache.get(server_name) or f"mcpgen ({server_name})"


def _client_metadata(server_name: str, callback_uri: str, client_name: str | None = None) -> OAuthClientMetadata:
    """Dynamic-registration metadata (RFC 7591). Shared by both OAuth entry points.

    `token_endpoint_auth_method="none"` is load-bearing. Omit it and the AS applies
    the RFC 7591 §2 default of `client_secret_basic` and issues a `client_secret`;
    the SDK then sends an `Authorization: Basic` header *and* `client_id` in the form
    body — two client authentication methods in one request, which servers that
    enforce RFC 6749 §2.3 reject with `400 invalid_request`. Registering as a public
    client (RFC 8252 §8.4) is the correct posture for a distributed CLI anyway, and
    the SDK's PKCE (S256, unconditional) is what actually secures the flow.
    """
    return OAuthClientMetadata(
        client_name=client_name or _resolve_client_name(server_name),
        redirect_uris=[callback_uri],  # type: ignore[list-item]  # Pydantic coerces str→AnyUrl
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",
    )


def _explain_registration_error(exc: OAuthRegistrationError) -> OAuthRegistrationError:
    """Annotate `invalid_client_metadata` with its most likely cause, credential removed.

    An AS that does not support public clients must reject our registration
    (RFC 7591 §2) rather than downgrade it. No such server is known, so there is no
    override flag — only a legible failure if one turns up.

    Every registration error passes through here, so the redaction sits here rather than
    at the raise sites. It is needed because the SDK reports a 2xx registration body that
    fails validation as `OAuthRegistrationError(f"Invalid registration response: {pydantic}")`,
    and an RFC 7591 response carries `client_secret`, quoted back as a repr —
    the spelling `_SECRET_REPR_RE` matches.
    """
    text = _redact_secret_text(str(exc))
    if "invalid_client_metadata" not in text:
        return OAuthRegistrationError(text) if text != str(exc) else exc
    return OAuthRegistrationError(
        f"{text}\n\n"
        "Likely cause: mcpgen registers as a public client "
        "(token_endpoint_auth_method=none), and this authorization server appears to "
        "require a client_secret. Please report this at "
        "https://github.com/svd/mcp-client-kit/issues with the message above."
    )


# Treat a cached token as expired this many seconds before its real expiry.
_MARGIN = 120

# Sub-500 statuses from the token endpoint that mean "ask again later", not "the
# grant is dead":
#   408 — the proxy layer never processed the request; RFC 9110 §15.5.9 says to repeat it.
#   429 — rate limited; the next attempt is expected to succeed.
_RETRYABLE_REFRESH_STATUS = frozenset({408, 429})

# RFC 6749 §5.2 error codes that mean the cached credential is gone, so a browser round
# is the fix:
#   invalid_grant       — the refresh token is expired, revoked, or was never ours.
#   invalid_client      — the client registration was rejected.
#   unauthorized_client — this client may not use the refresh_token grant.
# The last two fault the registration rather than the token; `login()` drops the cached
# `client_info` first, so the SDK registers anew and does replace what failed. A server
# whose policy forbids refresh for this client class answers the same way to the new
# registration — one avoidable browser prompt, but headless callers keep a route back.
#
# The remaining §5.2 codes (invalid_request, unsupported_grant_type, invalid_scope)
# fault the *request*: the grant is untouched, and logging in again resends it.
_DEAD_GRANT_ERRORS = frozenset({"invalid_grant", "invalid_client", "unauthorized_client"})

# Error codes naming a temporary condition. §5.2 defines neither — they belong to the
# authorization endpoint (§4.1.2.1) — but servers reuse them at the token endpoint, and
# both mean the same request may work later. RFC 8628's `slow_down` is excluded: it is a
# device-flow polling code that cannot arrive on a refresh_token grant.
_RETRYABLE_REFRESH_ERRORS = frozenset({"temporarily_unavailable", "server_error"})

# How long interactive login waits for the browser to hit the local callback server.
# Some authorization servers drop the user on cancel without an error redirect, so the
# callback never arrives. Generous enough to cover a consent screen and an MFA prompt.
# Headless login is unbounded — a human pasting a URL may take any amount of time.
_CALLBACK_TIMEOUT = 300


class ReauthenticationRequired(Exception):
    """Tokens absent or the grant is dead. Run: mcpgen login <server>"""


_SDK_AUTH_LOGGER = "mcp.client.auth.oauth2"


_IN_LOGIN: ContextVar[bool] = ContextVar("mcpgen_in_login", default=False)
"""True while `login()` runs its OAuth flow, in its task and the transport tasks it starts."""


class _ReportedFlowErrorFilter(logging.Filter):
    """Drops the SDK's "OAuth flow error" records for errors that reach mcpgen's caller anyway.

    The SDK logs every exception in its authorization branch with `logger.exception` and
    re-raises it. Two kinds are reported by the caller, so the traceback only buries the
    one line that matters:

    - ``ReauthenticationRequired``: a session over a dead refresh token reaches that branch,
      where `_http_session`'s redirect handler raises it by design. A run fanning out N
      calls would write N tracebacks before the one report.
    - any exception during `login()` (`_IN_LOGIN`): the flow there is the login itself, and
      every failure in it propagates out of `login()`. `mcpgen login` prints it as one line,
      or as a traceback when it is a bug.

    Every other record on that logger passes, including records without an exception.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        if exc is None:
            return True
        return not (_IN_LOGIN.get() or isinstance(exc, ReauthenticationRequired))


if not any(isinstance(f, _ReportedFlowErrorFilter) for f in logging.getLogger(_SDK_AUTH_LOGGER).filters):
    logging.getLogger(_SDK_AUTH_LOGGER).addFilter(_ReportedFlowErrorFilter())


class LoginWontHelp(Exception):
    """Base for auth failures another browser round cannot fix.

    The counterpart to ``ReauthenticationRequired``. It is named for what a caller can
    act on rather than for a cause: sending the user through the browser again changes
    nothing. Batch callers should catch this and abort rather than re-prompting once per
    item. Catch a subclass only when the difference between them matters.
    """


class PostLoginCheckFailed(LoginWontHelp):
    """The OAuth flow finished and the token is cached, but the check after it failed.

    The token was issued, which says nothing about whether the resource server
    accepted it. A 502 from the origin, a post-login 401 over scope or audience,
    and an MCP-level error from ``list_tools()`` all raise this.
    """


class TokenRefreshUnavailable(LoginWontHelp):
    """The cached grant was not renewed, and no browser round would have changed that.

    Everything the token endpoint can answer that is *not* the authorization server
    naming a dead credential lands here: a transport error, a 5xx, a retryable status or
    error code, a block page from an intermediary, and an error code that faults the
    request rather than the grant. In all of them the refresh token is untouched, so the
    browser has nothing to replace.

    The message says which one it was, and whether retrying is worthwhile.
    """


def _resolve_lock_primitive() -> Callable[[int], None] | None:
    """Return a blocking exclusive-lock function for a file descriptor, or None.

    Both primitives are released by the OS when the holder's descriptor closes,
    which includes the process dying — so a SIGKILL mid-write leaves no stale
    lock to time out or break, and there is no recovery path to get wrong.
    """
    if sys.platform == "win32":  # pragma: no cover - Windows
        try:
            import msvcrt
        except ImportError:
            return None
        # LK_LOCK is the closest Windows gets to a blocking acquire, but it is bounded:
        # about ten retries a second apart, then OSError, which `_store_lock` treats as
        # having no primitive. One byte is enough — every holder asks for the same range.
        return lambda fd: msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
    try:
        import fcntl
    except ImportError:  # pragma: no cover - no platform primitive at all
        return None
    return lambda fd: fcntl.flock(fd, fcntl.LOCK_EX)


_lock_fd: Callable[[int], None] | None = _resolve_lock_primitive()
"""Platform lock primitive, resolved once at import. ``None`` means this
interpreter has neither ``fcntl`` nor ``msvcrt``, and ``_store_lock`` degrades to
a no-op — the pre-lock behaviour, which is a lost update under concurrency and
not a failed credential write."""

_held_locks = threading.local()
"""Lock paths this thread is already inside. ``flock`` is held per *open file
description*, so a nested acquire would ``open()`` again and block on a lock this
same thread holds — a self-deadlock, not an error. Thread-local and not global on
purpose: two threads must still contend, which is what makes the threaded
concurrency tests exercise the real primitive."""


def _report_unlocked(verb: str, lock_path: Path, exc: Exception) -> None:
    """Say that this operation is running without the store lock.

    Printed, not ``warnings.warn``: under ``-W error`` a warning would fail the
    credential write this degrade exists to keep working, and under ``-W ignore`` it
    would leave locking silently off.
    """
    print(
        f"[mcpgen] cannot {verb} the credential store lock {lock_path} ({exc}); "
        f"proceeding without cross-process locking.",
        file=sys.stderr,
        flush=True,
    )


@contextmanager
def _store_lock(credentials_path: Path) -> Iterator[None]:
    """Serialise whole-store read-modify-write cycles against other mcpgen processes.

    The lock is a sidecar file next to *credentials_path* and is the rendezvous for
    **both** backends: the keyring has no lock target of its own and the same
    read-modify-write shape, so both anchor to one path on disk. The scope is advisory
    and mcpgen-to-mcpgen — another program writing the same keyring entry is not
    coordinated, and cannot be.

    The lock file is created and never removed. Unlinking it would race: a process
    holding a descriptor to the unlinked inode locks a file nobody else can reach, and
    both proceed at once. An empty 0600 file is cheaper than that.

    Every way of not getting the lock degrades to running without one, with a message on
    stderr — the same answer as a platform with no primitive at all. No lock costs a lost
    update under concurrency; raising would cost a failed credential write. That covers a
    directory the lock cannot create (the keyring backend otherwise never touches disk),
    `ENOLCK` from an NFS mount, and Windows, where `LK_LOCK` gives up after about ten
    seconds. A genuinely broken directory still raises where it matters: `_file_save`
    does its own unguarded `mkdir`, so a file-backend write fails at the write.

    The acquire is blocking and the async ``TokenStorage`` methods call it on the event
    loop. Inside one ``login()`` no store write overlaps the callback wait —
    ``set_client_info`` runs during registration before the browser opens,
    ``set_tokens`` after the callback future resolves — so a lock held elsewhere delays a
    write rather than costing a redirect. Holds are microseconds on the file backend; the
    one long holder is ``migrate_creds``. Moving the acquire to ``asyncio.to_thread``
    would require making ``_held_locks`` a ``ContextVar`` first.
    """
    held: set[str] = getattr(_held_locks, "paths", None) or set()
    _held_locks.paths = held
    # Resolved, so two spellings of one file are one key. A miss would open a second
    # descriptor to a lock this thread already holds and block on itself forever.
    key = os.path.realpath(credentials_path)
    if _lock_fd is None or key in held:
        yield
        return
    lock_path = credentials_path
    try:
        # Inside the guard: `with_name` raises `ValueError`, not `OSError`, on a path
        # with no final component. `--creds /` reaches here on the keyring backend, which
        # ignores the option, so an unused path must not take the operation down.
        lock_path = credentials_path.with_name(credentials_path.name + ".lock")
        # `mode` hardens only a directory this call creates; an existing one is left as
        # it is, including a working directory reached through a relative `--creds`.
        # Hardening belongs to `_file_save`, where the secrets land — the lock file is
        # empty and protects nothing.
        credentials_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    except (OSError, ValueError) as exc:
        _report_unlocked("create", lock_path, exc)
        yield
        return
    try:
        try:
            _lock_fd(fd)
        except OSError as exc:
            _report_unlocked("acquire", lock_path, exc)
            yield
            return
        held.add(key)
        try:
            yield
        finally:
            held.discard(key)
    finally:
        os.close(fd)


@contextmanager
def _store_locks(backend: str, credentials_path: Path) -> Iterator[None]:
    """Take every lock a *backend* operation can write under.

    The file backend writes only at *credentials_path*, so its sidecar is enough. The
    keyring backend takes both, because ``_keyring_save`` falls back to ``_file_save`` at
    *credentials_path* whenever the keyring raises; holding only the keyring lock would
    leave that fallback write racing a file-backend process at the same path.

    Order is fixed — keyring lock first wherever both are taken — so two holders cannot
    deadlock. The set follows the backend resolved at entry and is never revised, so a
    mid-operation fallback to the file backend keeps both locks.
    """
    if backend != "keyring":
        with _store_lock(credentials_path):
            yield
        return
    with _store_lock(_KEYRING_LOCK_PATH), _store_lock(credentials_path):
        yield


class FileTokenStorage(TokenStorage):
    """OAuth token + client info store, keyed by server name.

    Backend selection via the ``backend`` argument (already resolved by
    ``resolve_cred_backend()`` at construction site):

    - ``"file"``    (default) — hardened plaintext JSON at *credentials_path*
                    (``chmod 0600`` file, ``0700`` dir, atomic write via tmp file).
    - ``"keyring"`` — OS keyring (macOS Keychain / Windows Credential Locker /
                    Linux SecretService). Falls back to the hardened file if no
                    working backend is available, with a warning.
    - ``"auto"``    — keyring if ``_detect_keyring()`` finds a working backend,
                    else file silently.

    The public ``_load()`` / ``_save()`` seam routes to the active backend so
    ``_pre_flight_refresh`` and ``login()`` need no changes.
    """

    def __init__(
        self,
        server_name: str,
        credentials_path: Path = DEFAULT_CREDS_PATH,
        backend: str = "file",
    ) -> None:
        self._key = server_name
        self._path = credentials_path
        self._backend = _detect_keyring() if backend == "auto" else backend
        # Snapshot, not kept in step with `_backend`: `_warn_keyring_fallback` flips that
        # one to "file" on the first keyring error, and a lock set following it would
        # drop the keyring lock part-way through an operation that read under it.
        self._lock_backend = self._backend

    # ── File backend ──────────────────────────────────────────────────────────

    def _file_load(self) -> dict:
        if not self._path.exists():
            return {}
        mode = stat.S_IMODE(os.stat(self._path).st_mode)
        if mode != 0o600:
            os.chmod(self._path, 0o600)
            warnings.warn(
                f"[mcpgen] {self._path} had permissions {oct(mode)}; fixed to 0600.",
                stacklevel=3,
            )
        # Explicit UTF-8: `_file_save` writes `json.dumps(...).encode()`, which is UTF-8, so
        # a locale-dependent read would round-trip a non-ASCII server name wrong on Windows.
        raw = self._path.read_text(encoding="utf-8")
        return _require_store(json.loads(raw), raw)

    def _file_save(self, data: dict) -> None:
        parent = self._path.parent
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, 0o700)
        # Pid-unique staging name, same convention as cli._atomic_write_text: a fixed
        # ".tmp" would let two mcpgen processes clobber each other's partial write.
        # Serialising the writes themselves is `_store_lock`'s job. The cost is one
        # stranded tmp file per SIGKILL — the write path unlinks its own on any raised
        # exception, and a 0600 partial JSON next to the store is inert.
        tmp = self._path.with_name(f"{self._path.name}.tmp.{os.getpid()}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(data, indent=2).encode())
        except BaseException:
            # Close and remove the partial tmp so it doesn't accumulate or leak.
            os.close(fd)
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        os.close(fd)
        os.replace(tmp, self._path)

    # ── Keyring backend ───────────────────────────────────────────────────────

    def _keyring_load(self) -> dict:
        try:
            return _keyring_read_raw()
        except Exception as exc:
            self._warn_keyring_fallback(str(exc))
            return self._file_load()

    def _keyring_save(self, data: dict) -> None:
        try:
            _keyring_write_raw(data)
        except Exception as exc:
            self._warn_keyring_fallback(str(exc))
            self._file_save(data)

    def _warn_keyring_fallback(self, reason: str) -> None:
        """Warn and permanently downgrade to the file backend for this instance.

        Mutation is intentional: after one keyring failure all subsequent
        _load/_save calls use the hardened file, avoiding repeated failures and
        warnings within the same process lifetime.
        """
        warnings.warn(
            f"[mcpgen] keyring unusable ({reason}); falling back to hardened file at {self._path}.",
            stacklevel=3,
        )
        self._backend = "file"

    # ── Dispatcher (public seam used by _pre_flight_refresh and login) ────────

    def _load(self) -> dict:
        if self._backend == "keyring":
            return self._keyring_load()
        return self._file_load()

    def _save(self, data: dict) -> None:
        if self._backend == "keyring":
            self._keyring_save(data)
        else:
            self._file_save(data)

    def _mutate(self, change: Callable[[dict], Any]) -> Any:
        """Apply *change* to the whole store under the lock, and return its result.

        Every write here is a read-modify-write of one shared document: a caller touches
        one server's entry and saves everyone's. The read happens *inside* the lock, so
        ``change`` never sees a snapshot another process has already superseded.

        ``change`` raising means no save, so a callback that fails half-way through its
        edits cannot leave a partial one on disk.

        Nothing inside the lock may ``await``. The reentrancy guard is thread-local,
        not task-local, so a second coroutine reaching this on the same thread while
        the first is suspended would find the key already held and skip the lock
        outright — mutual exclusion lost silently, which is worse than the deadlock
        the guard exists to prevent.
        """
        with _store_locks(self._lock_backend, self._path):
            data = self._load()
            result = change(data)
            self._save(data)
        return result

    # ── TokenStorage protocol ─────────────────────────────────────────────────

    async def get_tokens(self) -> OAuthToken | None:
        data = self._load()
        raw = data.get(self._key, {}).get("tokens")
        if raw is None:
            return None
        expires_at = raw.get("expires_at")
        if expires_at is not None and time.time() >= expires_at - _MARGIN:
            # Pre-flight refresh should have run; if still here, treat as absent.
            return None
        return OAuthToken(**raw)

    @staticmethod
    def _serialize_tokens(tokens: OAuthToken) -> dict:
        """The stored shape of a token. Shared so the two writers cannot drift."""
        serialized = tokens.model_dump(mode="json", exclude_none=True)
        if tokens.expires_in is not None:
            serialized["expires_at"] = int(time.time()) + int(tokens.expires_in)
        return serialized

    async def set_tokens(self, tokens: OAuthToken) -> None:
        serialized = self._serialize_tokens(tokens)

        def apply(data: dict) -> None:
            # RFC 6749 §6 makes `refresh_token` optional in a refresh response and says
            # to discard the old one only when a new one is issued; Google's token
            # endpoint omits it. Carry the stored one forward, or the next expiry has
            # nothing to send and opens a browser. Revocation never arrives as an
            # omission — it arrives as `invalid_grant`, already classified as dead.
            if "refresh_token" not in serialized:
                stored = (data.get(self._key) or {}).get("tokens") or {}
                if "refresh_token" in stored:
                    serialized["refresh_token"] = stored["refresh_token"]
            data.setdefault(self._key, {})["tokens"] = serialized

        self._mutate(apply)

    def _set_tokens_if_from(self, tokens: OAuthToken, expected_refresh_token: str) -> bool:
        """Write *tokens*, but only while the store still holds *expected_refresh_token*.

        ``set_tokens`` is the SDK-facing seam and writes unconditionally, which is right
        for it: the SDK's writes carry no earlier read to be stale against.
        ``_pre_flight_refresh`` does — it reads a refresh token, awaits a network round,
        and writes a response derived from what it read. The lock makes that write
        atomic, not correct: without this check, a login or second refresh landing during
        the round-trip is overwritten by a response chained to a superseded credential,
        which under refresh-token rotation is already dead and sends the next run to the
        browser.

        An entry ``delete_cred`` removed also compares unequal, so a late response cannot
        resurrect it. Returns whether the write happened; callers may ignore it, since
        losing this race means something newer is already in place.

        Known gap: a concurrent same-server ``login()`` leaves no entry to compare
        against between its stash-pop and its own write, so a refresh that succeeded in
        that window is discarded and the caller gets a re-authentication message.
        Same-server concurrent logins are last-writer-wins by design.
        """
        serialized = self._serialize_tokens(tokens)

        def apply(data: dict) -> bool:
            stored = (data.get(self._key) or {}).get("tokens") or {}
            if stored.get("refresh_token") != expected_refresh_token:
                return False
            # Same §6 rule as `set_tokens`. Here the value is already known: the check
            # above just established that the store still holds it.
            if "refresh_token" not in serialized:
                serialized["refresh_token"] = expected_refresh_token
            data.setdefault(self._key, {})["tokens"] = serialized
            return True

        return bool(self._mutate(apply))

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        data = self._load()
        raw = data.get(self._key, {}).get("client_info")
        if raw is None:
            return None
        return OAuthClientInformationFull(**raw)

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        serialized = client_info.model_dump(mode="json", exclude_none=True)

        def apply(data: dict) -> None:
            data.setdefault(self._key, {})["client_info"] = serialized

        self._mutate(apply)


# ── Backend-agnostic migration helpers ──────────────────────────────────────


def _read_backend(backend: str, credentials_path: Path) -> dict:
    """Read the full credentials dict from *backend* (raises on keyring failure)."""
    if backend == "keyring":
        return _keyring_read_raw()
    return FileTokenStorage("_migrate", credentials_path, backend="file")._file_load()


def _write_backend(backend: str, credentials_path: Path, data: dict) -> None:
    """Write the full credentials dict to *backend* (raises on keyring failure)."""
    if backend == "keyring":
        _keyring_write_raw(data)
    else:
        FileTokenStorage("_migrate", credentials_path, backend="file")._file_save(data)


def _clear_backend(backend: str, credentials_path: Path) -> None:
    """Remove all credentials from *backend*."""
    if backend == "keyring":
        _keyring_clear_raw()
    else:
        credentials_path.unlink(missing_ok=True)


def migrate_creds(
    from_backend: str,
    to_backend: str,
    *,
    servers: list[str] | None = None,
    credentials_path: Path = DEFAULT_CREDS_PATH,
    purge: bool = False,
    set_default: bool = False,
    config_path: Path | None = None,
) -> dict:
    """Copy stored credentials from one backend to another.

    Parameters
    ----------
    from_backend:
        Source backend — ``"file"`` or ``"keyring"``.
    to_backend:
        Target backend — ``"file"`` or ``"keyring"``.
    servers:
        Optional list of server names to migrate. ``None`` migrates all.
        Raises ``ValueError`` if a requested name is absent in the source.
    credentials_path:
        Path to the file backend's credentials JSON (default:
        ``~/.mcpgen/credentials.json``).
    purge:
        When ``True``, remove only the migrated entries from the source backend
        after a verified write. When ``False`` (default), the source is kept.
    set_default:
        When ``True``, write ``cred_backend=<to_backend>`` into the client
        config file so future commands default to the new backend.
    config_path:
        Override path for the client config (default:
        ``~/.mcpgen/config.json``).

    A pending two-step login (the entry's ``pending_login``) is not migrated: it is
    left out of each copied entry, and an entry holding nothing else is not copied,
    counted or purged. A target entry's pending login is kept when a copied entry
    replaces that entry. Purging removes a copied entry whole, its pending login
    included.

    Returns
    -------
    dict
        ``{"from": str, "to": str, "migrated": int, "overwritten": int,
           "purged": bool, "set_default": bool}``
    """
    # Validate
    concrete = {"file", "keyring"}
    for label, val in [("from_backend", from_backend), ("to_backend", to_backend)]:
        resolved = _detect_keyring() if val == "auto" else val
        if resolved not in concrete:
            raise ValueError(f"{label}={val!r} is not a concrete backend. Valid choices: {sorted(concrete)}")
    from_backend = _detect_keyring() if from_backend == "auto" else from_backend
    to_backend = _detect_keyring() if to_backend == "auto" else to_backend

    if from_backend == to_backend:
        raise ValueError(f"from_backend and to_backend are both {from_backend!r}; nothing to migrate.")

    # One lock set for the whole migration, so the read-merge-write of the target and the
    # read-pop-write of the source are one operation rather than four races. One backend
    # is always the keyring (`from_backend == to_backend` raises above), so the keyring
    # set is always right; it also excludes keyring writes made from other `--creds`
    # paths. This is the longest hold anywhere — an OS keychain prompt inside the window
    # bounds it by how long someone takes to answer. Other mcpgen processes wait.
    with _store_locks("keyring", credentials_path):
        # Read source
        source_all = _read_backend(from_backend, credentials_path)

        # Filter to requested servers
        if servers is not None:
            missing = [s for s in servers if s not in source_all]
            if missing:
                raise ValueError(
                    f"Requested server(s) not found in {from_backend!r} backend: " + ", ".join(repr(s) for s in missing)
                )
            source_subset = {k: source_all[k] for k in servers}
        else:
            source_subset = source_all

        # Pending logins are not copied: `complete_login()` takes one from the store
        # `begin_login()` wrote it to. An entry holding nothing else is not copied either,
        # so it never overwrites a credential in the target.
        copied = {}
        for k, entry in source_subset.items():
            if isinstance(entry, dict):
                entry = {key: value for key, value in entry.items() if key != _PENDING_KEY}
                if not entry:
                    continue
            copied[k] = entry

        if not copied:
            return {
                "from": from_backend,
                "to": to_backend,
                "migrated": 0,
                "overwritten": 0,
                "purged": False,
                "set_default": False,
            }

        # Merge into target (source wins on collision)
        target = _read_backend(to_backend, credentials_path)
        overwritten = sum(1 for k in copied if k in target)
        merged = {**target, **copied}
        for k in copied:
            pending = target.get(k, {}).get(_PENDING_KEY) if isinstance(target.get(k), dict) else None
            if pending is not None and isinstance(merged[k], dict):
                merged[k] = {**merged[k], _PENDING_KEY: pending}
        _write_backend(to_backend, credentials_path, merged)

        # Verify write
        verified = _read_backend(to_backend, credentials_path)
        missing_after = [k for k in copied if k not in verified]
        if missing_after:
            raise RuntimeError(
                f"Migration verification failed: the following server(s) are absent from "
                f"the {to_backend!r} backend after write: {', '.join(missing_after)}"
            )

        # Optional purge: remove the copied entries from the source, each with its pending
        # login. An entry that was not copied stays.
        did_purge = False
        if purge:
            source_remaining = _read_backend(from_backend, credentials_path)
            for k in copied:
                source_remaining.pop(k, None)
            if source_remaining:
                _write_backend(from_backend, credentials_path, source_remaining)
            else:
                _clear_backend(from_backend, credentials_path)
            did_purge = True

    # Optional config default
    did_set_default = False
    if set_default:
        _save_client_config({"cred_backend": to_backend}, config_path)
        did_set_default = True

    return {
        "from": from_backend,
        "to": to_backend,
        "migrated": len(copied),
        "overwritten": overwritten,
        "purged": did_purge,
        "set_default": did_set_default,
    }


def list_creds(
    *,
    backend: str | None = None,
    credentials_path: Path = DEFAULT_CREDS_PATH,
    expired_only: bool = False,
) -> list[dict]:
    """List stored credentials.

    Returns a list of dicts — one per server whose entry holds ``tokens``, sorted
    by name — with the keys:

    - ``name``:              server name
    - ``expires_at``:        absolute Unix epoch (int) or ``None`` if no expiry
    - ``expired``:           ``True`` when ``time.time() >= expires_at - _MARGIN``
                             (same rule as :py:meth:`FileTokenStorage.get_tokens`)
    - ``has_refresh_token``: ``True`` when a refresh_token is stored

    Parameters
    ----------
    backend:
        Credential backend to read.  Resolved via :func:`resolve_cred_backend`
        when ``None`` (env → config → ``"file"``).
    credentials_path:
        Path to the file backend (default ``~/.mcpgen/credentials.json``).
    expired_only:
        When ``True``, omit entries that are valid or have no expiry information.
    """
    resolved = resolve_cred_backend(backend)
    resolved = _detect_keyring() if resolved == "auto" else resolved
    data = _read_backend(resolved, credentials_path)
    now = time.time()
    out = []
    for name, entry in sorted(data.items()):
        tok = entry.get("tokens") if isinstance(entry, dict) else None
        if not tok:
            continue
        exp = tok.get("expires_at")
        expired = exp is not None and now >= exp - _MARGIN
        if expired_only and not expired:
            continue
        out.append(
            {
                "name": name,
                "expires_at": exp,
                "expired": expired,
                "has_refresh_token": bool(tok.get("refresh_token")),
            }
        )
    return out


def delete_cred(
    name: str,
    *,
    backend: str | None = None,
    credentials_path: Path = DEFAULT_CREDS_PATH,
) -> bool:
    """Delete the stored credential for *name*.

    Returns ``True`` if the entry existed (and was removed), ``False`` if it
    was not found. When the removed entry was the last one, the whole backend
    store is cleared (file unlinked / keyring key cleared) to avoid leaving an
    empty JSON object.

    Parameters
    ----------
    name:
        Server name whose credential to delete.
    backend:
        Credential backend to write.  Resolved via :func:`resolve_cred_backend`
        when ``None``.
    credentials_path:
        Path to the file backend (default ``~/.mcpgen/credentials.json``).
    """
    resolved = resolve_cred_backend(backend)
    resolved = _detect_keyring() if resolved == "auto" else resolved
    # The read is inside the lock: "was that the last entry?" decides whether the whole
    # store is unlinked, so a login for another server landing in that gap would be
    # deleted by a command that was never asked to touch it.
    with _store_locks(resolved, credentials_path):
        data = _read_backend(resolved, credentials_path)
        if name not in data:
            return False
        data.pop(name)
        if data:
            _write_backend(resolved, credentials_path, data)
        else:
            _clear_backend(resolved, credentials_path)
    return True


_SECRET_MEMBERS = frozenset({"access_token", "refresh_token", "id_token", "client_secret"})
"""Credential-bearing members that must never reach a log line: the token-response members
of RFC 6749 §5.1 and §4.1.4, plus `client_secret` (RFC 7591 §3.2.1), which gateways echo back
out of a failed token request and which outlives every token here — a dynamic client's secret
does not expire.

Matching ignores case *and* the word separator. §5.1 mandates lowercase snake_case, but it
binds the *authorization server*, and the bodies reaching `_body_excerpt` are the ones where
something else answered: a WAF, an API gateway, a vendor wrapper re-serialising through its
own convention as `accessToken` or `access-token`.

Nothing outside a credential is plausibly named any spelling of these four, so the fold costs
no diagnostic. Near misses do not collide: `access_token_expires_in` normalises to a longer
string and keeps its value."""

_SECRET_MEMBERS_NORM = frozenset(m.replace("_", "") for m in _SECRET_MEMBERS)
"""``_SECRET_MEMBERS`` with the separators removed, for key lookups after normalisation."""

# `access[-_]?token|…` — one alternation, built once, shared by both regexes below so the
# unparsed-body path can never fall a generation behind the structured one. The optional
# separator class is what reaches `accessToken` and `access-token`; `re.I` does the rest.
_SECRET_MEMBERS_RE_SRC = "|".join(m.replace("_", "[-_]?") for m in sorted(_SECRET_MEMBERS))

_SECRET_FORM_RE = re.compile(rf"\b({_SECRET_MEMBERS_RE_SRC})=[^&\s\"']*", re.I)
"""The same members in a form-encoded body. GitHub's token endpoint answers that way by
default, so the JSON path below is not the only one that can carry a live credential."""

_SECRET_JSON_RE = re.compile(rf'"({_SECRET_MEMBERS_RE_SRC})\\?"\s*:\s*\\?"(?:[^"\\]|\\.)*\\?(?:"|\Z)', re.I)
"""The same members in text the structured pass cannot reach, in two senses.

First, a body `httpx` refuses to parse: a response truncated mid-token by a proxy still
carries a live credential and fails `resp.json()` because it was cut short. Second,
`_redact_secrets` matches on dict *keys*, so a body that parses cleanly but carries the token
inside a *string* (`{"error_description": "{\\"access_token\\": \\"…\\"}"}`, a gateway echoing
an upstream body) has no secret key to find. Both regexes therefore run unconditionally after
the structured pass.

The value ends at a closing quote *or at the end of the text*, since requiring the quote would
let the most-truncated body through. `(?:[^"\\]|\\.)*` steps over an escaped quote inside the
value, and the three `\\?` allow the escaped-quote spelling — the nested-in-a-string case
above, plus a value truncated on a lone trailing backslash.

The over-match is deliberate: inside an escaped blob every quote is escaped, so the match runs
to the next *unescaped* quote and takes any siblings after it, leaving the excerpt
structurally unterminated there. Everything before the secret survives, and the loss is
bounded to the tail of a string that held a live credential. A lazier or length-bounded
pattern would leak the rest of the token instead."""

_SECRET_REPR_RE = re.compile(rf"'?\b({_SECRET_MEMBERS_RE_SRC})'?\s*[:=]\s*'(?:[^'\\]|\\.)*(?:'|\Z)", re.I)
"""The same members in a *Python* repr, which is neither of the two shapes above.

This is the spelling an exception message carries, not a response body. The MCP SDK raises
`OAuthTokenError(f"Invalid token response: {e}")` and `OAuthRegistrationError(...)` over a
pydantic `ValidationError`, and pydantic quotes the rejected `input_value` as a
single-quoted dict repr: `input_value={'accessToken': 'ya29…', 'refresh_token': '1//…'}`.
The two regexes above miss it — one needs a double quote, the other an `=`.

`[:=]` covers the dict spelling and the keyword/attribute spelling (`access_token='ya29…'`)
in one pattern. That second spelling is why this must run *before* `_SECRET_FORM_RE`, which
stops at the quote and would leave `access_token=<redacted>'SECRET'` — a substitution that
reads as redacted and is not.

The value anchor keeps it off prose: the member must be followed by `:` or `=` and then an
*opening single quote*, so `error_description='access_token was rejected'` survives intact.
The residual over-match eats a quoted phrase in `invalid 'access_token': 'expected a string'`,
which is indistinguishable in shape from a key carrying the credential — a bounded cost
against an unbounded one. `\\Z` catches a repr that arrives cut short with no `input_value=`
frame around it; framed ones are redacted wholesale by `_PYDANTIC_INPUT_VALUE_RE`.

Not matched: a value Python repr'd with double quotes because it contains an apostrophe
(`{'access_token': "ya'29"}`). Tokens are base64url or JWT material and cannot contain `'`,
so that spelling cannot carry one of these four members' real values."""


_PYDANTIC_INPUT_VALUE_RE = re.compile(r"\binput_value=.*?(?=,\s*input_type=|$)", re.M)
"""Pydantic's quoted-input frame, dropped whole rather than scrubbed member by member.

Member-wise redaction cannot cover this text: pydantic truncates the quoted repr mid-way with
a literal `...`, and the cut lands mid-key as readily as mid-value.
`{'accessToken': 'SECRET1'...efreshToken': 'SECRET2'}` is real output — the second key lost
its `r`, so no member pattern matches it while its value is intact. Where the cut lands
depends on the total repr length, which the server controls, so no key-anchored pattern
closes the class.

Keying on `input_value=` is independent of the cut: pydantic emits that marker, terminates the
frame with `, input_type=`, and truncates only inside the frame. The lazy `.*?` therefore does
not care what the value contains — nested dict, list, bare int, plain string all end at the
same lookahead. `$` under `re.M` bounds a message some upstream wrapper had already cut.

It also reaches a spelling no key pattern can: a *field-level* error on a secret field prints
`input_value='ya29…'` with the field name on the line above and no key beside the value.

The cost is the frame's non-secret siblings — `token_type`, `expires_in`, `scope` —
affordable because every pydantic validation this module can reach is over a token or
registration response, the two bodies it already declines to print raw. The diagnostic
survives outside the frame: the field name, `[type=missing]`, `input_type=dict`, the docs URL.

A value containing the literal `, input_type=` would end the match early; a token cannot,
being base64url or JWT material, and the member patterns still run over whatever tail is
left."""


def _redact_secret_text(text: str, *, pydantic_frames: bool = True) -> str:
    """*text* with every credential-shaped member removed, in all four spellings.

    One helper, so the two consumers — `_body_excerpt` for response bodies, `_describe` for
    exception messages — cannot drift and a fifth spelling added later reaches both.

    Order is load-bearing. The pydantic frame goes first, so the member patterns see only
    what it left behind. The repr pattern then precedes `_SECRET_FORM_RE`, which would
    otherwise half-match the `key='value'` spelling and stop at the quote, leaving the
    credential next to the word `<redacted>`.

    Pass `pydantic_frames=False` for text that is not one of *our* exception messages. A raw
    server body never carries a frame this module made, so the pattern has no work to do
    there, and an authorization server that puts `str(validation_error)` in its own
    `error_description` would lose the rest of that line for nothing. The member patterns
    still cover the body.
    """
    if pydantic_frames:
        text = _PYDANTIC_INPUT_VALUE_RE.sub("input_value=<redacted>", text)
    text = _SECRET_REPR_RE.sub(r"'\1': '<redacted>'", text)
    text = _SECRET_FORM_RE.sub(r"\1=<redacted>", text)
    return _SECRET_JSON_RE.sub(r'"\1": "<redacted>"', text)


def _norm_member(key: str) -> str:
    """*key* folded to the spelling ``_SECRET_MEMBERS_NORM`` is keyed by.

    Case and word separator both go, for the reason given at `_SECRET_MEMBERS`: the
    responders that reach here are the ones re-serialising through their own naming
    convention, and `accessToken` is what that convention most often produces.
    """
    return key.lower().replace("-", "").replace("_", "")


def _redact_secrets(value: object) -> object:
    """*value* with every ``_SECRET_MEMBERS`` member replaced, at any nesting depth.

    Scanning only the top level would miss the wrapped shape, which is not hypothetical:
    Slack answers `{"ok": true, "authed_user": {"access_token": …}}`, and that endpoint is
    the one `_pre_flight_refresh` singles out for in-band failure handling. A top-level
    scan finds no secret member there and hands the whole live token to the caller.
    """
    if isinstance(value, dict):
        return {
            k: "<redacted>" if isinstance(k, str) and _norm_member(k) in _SECRET_MEMBERS_NORM else _redact_secrets(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_secrets(v) for v in value]
    return value


def _body_excerpt(resp: httpx.Response) -> str:
    """*resp*'s body, with any credential in it removed, capped at ``_DESCRIBE_LIMIT``.

    A token endpoint's body is the one place a live credential is *expected*, and `cli.py`
    and the generated runner print these messages to stderr, into CI logs. The riskiest
    path is the innocuous-looking one: a 200 that fails to validate as an ``OAuthToken``
    (a `token_type` outside the `Bearer` literal, a non-integer `expires_in`) is still a
    full token response.

    Redaction runs before truncation, so a secret cannot survive by sitting past the cap.
    Everything *except* the credential is kept — `error`, `error_description`, an HTML
    block page are what make the message worth printing.
    """
    text = resp.text
    try:
        parsed = resp.json()
    except Exception:  # noqa: BLE001 — a body that is not JSON is handled by the regexes below
        parsed = None
    if parsed is not None:
        try:
            scrubbed = _redact_secrets(parsed)
            # Only re-serialise when something was actually removed: a clean body is worth
            # more to the reader in the server's own formatting than in `json.dumps`'.
            if scrubbed != parsed:
                text = json.dumps(scrubbed)
        except RecursionError:
            # `_redact_secrets` costs two frames per level, so it gives out at roughly half
            # the nesting `json.loads` accepts. The regexes below are iterative and depth-
            # blind, so falling through keeps the redaction instead of raising here.
            pass
    text = _redact_secret_text(text, pydantic_frames=False)
    if len(text) > _DESCRIBE_LIMIT:
        return text[:_DESCRIBE_LIMIT] + "…"
    return text


def _oauth_error_code(resp: httpx.Response) -> str | None:
    """The RFC 6749 §5.2 ``error`` code in *resp*, or None if it does not carry one.

    §5.2 defines the shape as a JSON object with a string ``error`` member, which
    identifies both the *speaker* and *what it objected to* — the only thing separating a
    dead credential from a rejected request. A proxy or WAF in front of an authorization
    server usually answers with HTML, so a body naming an RFC code is strong evidence the
    server itself replied. Not proof: a JSON-speaking API gateway can carry an ``error``
    member of its own, but its string will not match one of the three
    ``_DEAD_GRANT_ERRORS``, so it lands in the request-faulted branch — a slightly
    misleading message, never a wrong decision about the browser.

    A body *labelled* ``application/x-www-form-urlencoded`` is read too: that is what real
    token endpoints answer unless content negotiation succeeds, and GitHub's does by
    default, so without the fallback every rejection from such a server, `invalid_grant`
    included, would arrive with no error code.

    The label is required. An HTML block page carrying the text `error=invalid_grant` is
    not a body the authorization server sent, and reading a code out of it manufactures
    the evidence the terminal branch of `_pre_flight_refresh` depends on not having. An
    unlabelled form-encoded body therefore stays unclassified.

    The status cannot stand in for any of this. §5.2 requires the body on every 400 and
    401, so a 400 without one did not come from the authorization server, and a
    non-compliant server that reports a revoked grant with 403 still names it here.
    """
    try:
        parsed = resp.json()
    except Exception:  # noqa: BLE001 — an unparseable body may still be the form-encoded shape
        pass
    else:
        # A body that parsed as JSON is the server's statement, `error` member or not — and
        # that includes JSON which is not an object at all. Never re-read it as a form: the
        # two spellings cannot both be authoritative, and only one of them was sent.
        code = parsed.get("error") if isinstance(parsed, dict) else None
        return code if isinstance(code, str) else None

    media_type = resp.headers.get("content-type", "").split(";")[0].strip().lower()
    if media_type != "application/x-www-form-urlencoded":
        return None
    try:
        codes = [v for k, v in parse_qsl(resp.text) if k == "error"]
    except Exception:  # noqa: BLE001 — a body that will not parse as a form is not one of these
        return None
    # Exactly one, or nothing. A compliant server sends `error` once; two mean a mangled or
    # concatenated body, and picking a winner would be a guess. `None` routes to the
    # terminal branch, which costs a message rather than a browser prompt.
    if len(codes) != 1:
        return None
    # §5.2 defines the value over NQSCHAR, which excludes whitespace, so stripping can only
    # recover a code a line-oriented intermediary padded — a trailing newline would
    # otherwise turn `invalid_grant` into an unrecognised code. `or None` keeps an
    # all-whitespace value on the "no OAuth error body" path.
    return codes[0].strip() or None


def _stored_tokens(storage: FileTokenStorage) -> dict:
    """The token mapping currently in *storage*, or ``{}``.

    Keyed off ``storage._key`` rather than a name passed alongside: the storage already
    holds the server it was built for, and a caller supplying a different one would read
    the wrong entry without saying so.
    """
    return (storage._load().get(storage._key) or {}).get("tokens") or {}


def _verify_login_took(storage: FileTokenStorage, before: dict, started: float) -> None:
    """Check that a returned ``login()`` actually left a usable credential behind.

    *started* is the wall clock immediately before ``login()``, used only to tell a write
    this login made from one that was already there.

    ``login()`` reports success when the authorization server issued a token, which says
    nothing about whether the store kept it or the result is usable. Both failures leave
    a caller that logs in on demand prompting forever: the browser round keeps succeeding
    and the condition that triggered it keeps being true.

    Checked here, on the call that just prompted, rather than remembered across calls. A
    later call cannot tell these apart from an ordinary expiry — a revoked grant and a
    login that never took both present as "a token is present and the server refuses it"
    — so the distinction has to be drawn while the before-state is still known.

    Usable means what the rest of the file means by it: ``get_tokens`` and
    ``_pre_flight_refresh`` both treat a token as absent from ``expires_at - _MARGIN``
    onwards, so a credential landing inside that window is one the very next call sends
    back to the browser. Comparing against bare ``expires_at`` here would wave through
    exactly the loop this check exists to close.

    Landing inside that window is not by itself a loop, though, and the three cases split
    on the lifetime the token endpoint reported:

    * ``expires_in <= _MARGIN`` — the token is absent from the instant it is written.
      Reported whatever else is cached. A refresh *could* in principle renew into a longer
      lifetime, since the refresh response carries its own ``expires_in``, but a server
      handing out sub-margin tokens on code exchange has given no reason to expect its
      refresh responses differ — and accepting on that hope reopens the unbounded prompt
      loop for the server where they do not: renew, still inside the margin, ``get_tokens``
      answers ``None``, browser again, every call.
    * ``expires_in > _MARGIN``, nothing cached to refresh with — the post-login check ate
      the slack, and with no refresh token, ``client_id`` or ``token_endpoint`` the next
      call can only prompt. Also a loop.
    * ``expires_in > _MARGIN`` and refreshable — the next call's pre-flight renews
      out-of-band into a token that clears the margin. This works, and blocking it would
      hard-fail a short-lifetime-plus-refresh-token server, which is a recommended OAuth
      hardening pattern rather than a defect.

    The two loop cases raise ``LoginWontHelp``, as does a store that holds nothing new:
    repeating an OAuth round that already worked cannot fix any of them. ``from None`` suppresses
    the ``ReauthenticationRequired`` the re-auth caller is handling when it raises — that
    cause describes the *stale* credential, not the new one being rejected here. The
    first-time caller has no active exception, where it is a harmless no-op.
    """
    entry = storage._load().get(storage._key) or {}
    after = entry.get("tokens") or {}
    if not after or after == before:
        # Read `_backend` after the load, not before: `_keyring_load` falls back to the file
        # on a read failure and flips the attribute as it goes, so a name taken earlier can
        # describe a store the value did not come from.
        if storage._backend == "keyring":
            _raise_if_login_fell_back_to_file(storage, before, after, started)
        store = "the OS keychain" if storage._backend == "keyring" else str(storage._path)
        # `_lock_backend` keeps the backend this instance resolved to, so the two differing
        # means the keychain failed a read mid-call and this instance dropped to the file.
        # `login()` resolves afresh, so it may have written the keychain after all, and the
        # verdict is then about a store nothing else will read — say so rather than assert
        # permanence a retry in a new process would contradict.
        flipped = storage._lock_backend == "keyring" and storage._backend == "file"
        closing = (
            "The OS keychain was unusable during this call and this check dropped to the "
            "file, so a retry may find the credential where this could not look."
            if flipped
            else "Logging in again would repeat a round that already succeeded."
        )
        raise LoginWontHelp(
            f"Login for {storage._key} completed, but {store} holds no new credential "
            f"afterwards. The token was issued and then not kept — a store that accepted the "
            f"write without persisting it, or another process clearing the entry. {closing}"
        ) from None

    expires_at = after.get("expires_at")
    if expires_at is None or time.time() < expires_at - _MARGIN:
        return

    # `_serialize_tokens` writes the two together, so a stored `expires_at` normally comes
    # with the lifetime the token endpoint reported. Absent, the margin is all there is to
    # go on, which is the refreshable question below rather than a verdict of its own.
    expires_in = after.get("expires_in")
    refreshable = _can_pre_flight_refresh(entry, after)
    if expires_in is not None and int(expires_in) <= _MARGIN:
        # Decided here rather than hedged in the text: a retry costs a browser round when
        # the entry cannot renew, which is the round the first half of the message just
        # called pointless.
        next_step = (
            "The credential was stored and can refresh, so the next call renews it "
            "out-of-band and may land on a longer lifetime — retry before logging in again."
            if refreshable
            else "Nothing cached can renew it either, so only a server that issues longer lifetimes will help."
        )
        raise LoginWontHelp(
            f"Login for {storage._key} completed, but the token endpoint reported a lifetime of "
            f"{int(expires_in)}s, inside the {_MARGIN}s margin every reader here applies — the "
            f"token counts as absent from the moment it is written, so another login would only "
            f"repeat this. {next_step}"
        ) from None

    if refreshable:
        return  # the next call's pre-flight renews out-of-band, clear of the margin

    lifetime = f"the {int(expires_in)}s lifetime" if expires_in is not None else "the lifetime"
    raise LoginWontHelp(
        f"Login for {storage._key} completed, but {lifetime} it issued is already spent — the "
        f"post-login check ran inside it, and a token counts as absent {_MARGIN}s before its "
        f"expiry. Nothing cached can renew it: a pre-flight refresh needs a refresh_token, a "
        f"client_id and a token_endpoint, and this entry is missing at least one. Every call "
        f"could only prompt again."
    ) from None


def _raise_if_login_fell_back_to_file(storage: FileTokenStorage, before: dict, after: dict, started: float) -> None:
    """Name a split store when this instance reads the keychain and login could not write it.

    Both keychain states are needed and they are not interchangeable. *before* is what the
    file must differ from to count as a fallback write; *after* is what the keychain holds
    now, which is what the message describes. They diverge when the keychain accepted
    login's stash-pop and then refused the token save, leaving it empty while *before* is
    not — where describing it from *before* would name an entry that is no longer there.

    ``login()`` builds its own ``FileTokenStorage``. A keychain it cannot write — an ACL
    denying writes, or a read that failed on its instance and not on this one — flips *that*
    instance to the file backend mid-login, so the new token
    lands in ``credentials.json`` while this instance — and every later instance, since
    ``resolve_cred_backend`` re-resolves and ``_detect_keyring`` never probes a write —
    goes on reading the keychain. The credential exists and nothing will ever read it.

    So the verdict is unchanged and correct: another browser round repeats the same
    divergence. Only the diagnosis differs, and it has to, because the generic message
    says the token was not kept, which here is false in a way that sends the operator
    looking in the wrong place.

    Silent unless the file was written during this login, so drift in ``_keyring_save``'s
    fallback costs wording rather than a verdict. The mtime is what separates a fallback
    write from the ordinary residue of ``mcpgen migrate-creds file keyring``, which keeps
    the source file (``purge`` defaults to false) — that leftover differs from the keychain
    entry as reliably as a fallback write does, and calling it one would send the operator
    to a credential months out of date.
    """
    try:
        if storage._path.stat().st_mtime < started:
            return
        file_after = (storage._file_load().get(storage._key) or {}).get("tokens") or {}
    except Exception:
        return  # an unreadable file is not a diagnosis; fall through to the generic message
    if not file_after or file_after == before:
        return
    held = "still holds the old entry" if after else "holds no entry"
    raise LoginWontHelp(
        f"Login for {storage._key} completed, but the OS keychain {held} while the new token "
        f"went to {storage._path}: login could not write the keychain and fell back to the "
        f"file — which the keyring backend never reads. Logging in again would repeat "
        f"exactly that. Repair the keychain "
        f"item's access control, or read from the file instead with `--cred-backend file` "
        f"or MCPGEN_CRED_BACKEND=file, which picks up the token already there. Not "
        f"`migrate-creds`: it merges source over target, so copying the keychain onto the "
        f"file would overwrite that token with the stale one."
    ) from None


def _can_pre_flight_refresh(entry: dict, tokens: dict) -> bool:
    """Whether ``_pre_flight_refresh`` has everything it needs to renew *entry*.

    The three guards below it raise ``ReauthenticationRequired`` — a browser prompt —
    one per missing field, and it keeps those separate messages rather than calling this,
    since a caller who cannot refresh wants to know *which* piece is missing. This states
    the same condition for a caller that only needs the answer, and has to stay in step
    with them: a fourth requirement added there and not here would let
    ``_verify_login_took`` accept a credential that then prompts on every call.
    """
    return bool(
        tokens.get("refresh_token")
        and (entry.get("client_info") or {}).get("client_id")
        and entry.get("token_endpoint")
    )


async def _pre_flight_refresh(server_name: str, storage: FileTokenStorage) -> None:
    """Refresh access token if near/past expiry via plain httpx (no MCP SDK).

    Renews the access token out-of-band before the session opens, so
    get_tokens() returns a live credential instead of None. Load-bearing: the
    official `mcp` SDK's silent refresh branch is unreachable at cold start, so
    without this the SDK sends the stale token blind → 401 → browser re-auth.
    Mirrors the mcpgen pre-flight. See the module docstring
    for the verified mechanism and version caveat.

    Raises
    ------
    ReauthenticationRequired
        The credential is gone: nothing cached to refresh with (no refresh_token, no
        client_id, no token_endpoint), or the authorization server named it dead
        (`invalid_grant`, `invalid_client`, `unauthorized_client`) on any status
        including 200. Browser login fixes it.
    TokenRefreshUnavailable
        Everything else. The authorization server was unreachable, something in front
        of it answered, it faulted the request rather than the credential, or a 200
        carried something that is not a token. The refresh token is untouched — a
        browser round has nothing to replace.
    """
    data = storage._load()
    entry = data.get(server_name, {})
    tokens_raw = entry.get("tokens") or {}

    expires_at = tokens_raw.get("expires_at")
    if expires_at is None or time.time() < expires_at - _MARGIN:
        return  # token fresh or no expiry info; nothing to do

    refresh_token = tokens_raw.get("refresh_token")
    if not refresh_token:
        raise ReauthenticationRequired(f"No refresh_token for '{server_name}'. Run: mcpgen login {server_name}")

    client_id = entry.get("client_info", {}).get("client_id")
    if not client_id:
        raise ReauthenticationRequired(f"No client_id cached for '{server_name}'. Run: mcpgen login {server_name}")

    token_endpoint = entry.get("token_endpoint")
    if not token_endpoint:
        raise ReauthenticationRequired(
            f"No token_endpoint cached for '{server_name}' (credentials pre-date this version). "
            f"Run: mcpgen login {server_name}"
        )

    payload: dict[str, str] = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }
    client_secret = entry.get("client_info", {}).get("client_secret")
    if client_secret:
        payload["client_secret"] = client_secret

    # Classify what comes back: the grant and the server that renews it fail independently,
    # and treating every failure as "log in again" sends the user to the browser for an
    # outage the browser cannot fix — once per item in a batch.
    #
    # `Accept: application/json` asks for the RFC 6749 §5.2 error body the classification
    # below reads most directly. It is a request, not a guarantee; a server that answers
    # form-encoded regardless (GitHub's does) is handled by the form-encoded fallback in
    # `_oauth_error_code`.
    try:
        # No auth flow runs on this client, so its default headers are enough to carry the
        # User-Agent — httpx would otherwise name itself here and nothing would name mcpgen.
        async with httpx.AsyncClient(headers={"User-Agent": _user_agent()}) as client:
            resp = await client.post(token_endpoint, data=payload, headers={"Accept": "application/json"})
    except Exception as exc:  # noqa: BLE001 — the Raises contract above admits exactly two types
        # Not `httpx.HTTPError`: `InvalidURL` and `CookieConflict` derive from `Exception`
        # directly, and a `token_endpoint` read from a hand-editable credentials file can
        # produce the first. The catch is as wide as the Raises contract above.
        raise TokenRefreshUnavailable(
            f"Could not reach the token endpoint for '{server_name}': {_describe(exc)}. "
            f"The refresh token is untouched; retry when the authorization server is back."
        ) from exc

    # A 200 is decided by whether it *is* a token, and the error code is not even read
    # unless that fails. Some servers pad a good token response with a blank `error`
    # member; consulting the code first would fail a refresh that plainly succeeded.
    if resp.status_code == 200:
        try:
            token = OAuthToken(**resp.json())
        except Exception as exc:  # noqa: BLE001 — JSON, pydantic, and TypeError all mean the same here
            # A 200 that is not a token is either an interstitial served with the wrong
            # status or a server reporting failure in-band — Slack's rotation endpoint
            # answers `{"ok": false, "error": ...}` this way. Either can be a dead grant,
            # so name the command that settles it.
            #
            # Both raises are `from None` for redaction, not style: `exc` is the pydantic
            # `ValidationError` from `OAuthToken(**…)`, which quotes the token response
            # back as `input_value`. The chain travels with the exception to callers that
            # do not catch these types, and the interpreter then prints it to stderr, into
            # CI logs. `from None` suppresses it for every consumer at once. If the
            # per-field detail is ever wanted, add `exc.errors(include_input=False)` to
            # the message rather than restoring the chain.
            if _oauth_error_code(resp) in _DEAD_GRANT_ERRORS:
                raise ReauthenticationRequired(
                    f"The token endpoint for '{server_name}' reported a dead credential with a 200: "
                    f"{_body_excerpt(resp)}. Run: mcpgen login {server_name}"
                ) from None
            # `type(exc).__name__`, not `_describe(exc)`: the message would otherwise quote
            # the `input_value` the chain no longer carries.
            raise TokenRefreshUnavailable(
                f"The token endpoint for '{server_name}' returned 200 but not a token "
                f"({type(exc).__name__}). Body: {_body_excerpt(resp)}. The refresh token is "
                f"untouched; retry later, and if it persists run: mcpgen login {server_name}"
            ) from None
        # Not `set_tokens`: this response was derived from `refresh_token`, read
        # before the request went out. If the store has moved on since, whatever
        # moved it is newer than this — see `_set_tokens_if_from`.
        storage._set_tokens_if_from(token, refresh_token)
        return

    # Past here the response is a failure, and what it *says* decides which kind. The
    # credential is dead only when the authorization server names which of its own
    # credentials died, in its own error format. Status is not a substitute: a 400
    # from a WAF and a 400 from the server carrying `invalid_grant` are different
    # events, and only the second one is fixed by opening a browser.
    error_code = _oauth_error_code(resp)

    # Dead-grant codes are checked before the retryable statuses, so a 503 carrying
    # `invalid_grant` is read as the grant: a proxy does not invent that code. Being wrong
    # costs one browser prompt; filing a genuine revocation as retryable never prompts.
    if error_code in _DEAD_GRANT_ERRORS:
        raise ReauthenticationRequired(
            f"Token refresh failed ({resp.status_code}, {error_code}): "
            f"{_body_excerpt(resp)}. Run: mcpgen login {server_name}"
        )

    # 5xx, the retryable statuses, and the codes that name a passing condition can
    # only be the authorization server or something in front of it, never the grant.
    if (
        resp.status_code >= 500
        or resp.status_code in _RETRYABLE_REFRESH_STATUS
        or error_code in _RETRYABLE_REFRESH_ERRORS
    ):
        # "Retry later" is not actionable on its own. A 429 or 503 that says when is
        # the difference between a scripted backoff and a guess, so pass it through.
        retry_after = resp.headers.get("retry-after")
        when = f" Retry-After: {retry_after}." if retry_after else ""
        raise TokenRefreshUnavailable(
            f"Token refresh failed ({resp.status_code}) for '{server_name}': "
            f"{_body_excerpt(resp)}. The refresh token is untouched; retry later.{when}"
        )

    # An error code in neither set: the server faulting the *request* rather than the
    # credential — invalid_request, unsupported_grant_type, invalid_scope — where logging
    # in again sends the identical refresh request back. A code from outside the RFC lands
    # here too and could be either, so the message leads with the diagnosis but still
    # names the command.
    if error_code is not None:
        raise TokenRefreshUnavailable(
            f"The authorization server for '{server_name}' rejected the refresh request itself "
            f"({resp.status_code}, {error_code}): {_body_excerpt(resp)}. The refresh token "
            f"is untouched, so this is most likely a client or server configuration problem rather "
            f"than a dead credential. If the configuration checks out, run: mcpgen login {server_name}"
        )

    # No error code at all — a 403 from a WAF, a 3xx to a captive portal, a 404 from a
    # moved endpoint, a bare 401 from an auth proxy, or a 2xx that is not 200. §5.2
    # requires the body above on a real rejection, so nothing here reached the
    # authorization server as a token request. Unlike `_DEAD_GRANT_ERRORS`, no statement
    # from the server names the credential, and a bare status is more often a proxy than a
    # spec-violating authorization server — so this reports rather than prompts, and
    # prints the recovery command for the terse-server case.
    raise TokenRefreshUnavailable(
        f"Token refresh for '{server_name}' was answered with {resp.status_code} and no OAuth error "
        f"body, which is not how an authorization server reports a bad grant: "
        f"{_body_excerpt(resp)}. The refresh token is untouched; retry later, and if it "
        f"persists run: mcpgen login {server_name}"
    )


def package_version() -> str:
    """The installed mcp-client-kit version, or ``"unknown"`` outside an installed tree."""
    from importlib.metadata import version as _pkg_version

    try:
        return _pkg_version("mcp-client-kit")
    except Exception:  # noqa: BLE001 — an uninstalled tree still has to run
        return "unknown"


@lru_cache(maxsize=1)
def _user_agent() -> str:
    """The identity mcpgen presents to a server that has none from the caller.

    Cached because `importlib.metadata` re-walks ``sys.path`` on every lookup and the
    answer is fixed for the process. A test that fakes the version must `cache_clear()`.
    """
    return f"mcpgen/{package_version()} (python-httpx)"


def _user_agent_hook(user_agent: str) -> Callable[[httpx.Request], Awaitable[None]]:
    """A request event hook that names *user_agent* on requests carrying no UA of their own.

    Load-bearing for OAuth against a bot-protected host: ``mcp.client.auth.oauth2``
    hand-builds its ``httpx.Request`` objects and yields them from the auth flow, and httpx
    does not merge client default headers into requests yielded that way. So metadata
    discovery and dynamic registration go out with no User-Agent at all, and a Cloudflare
    WAF answers those 403 while the client's own requests — which do carry the client
    headers — succeed. A request event hook is the one place that fires on both, which is
    why the client's ``headers=`` cannot do this job alone.
    """

    async def _ensure_user_agent(request: httpx.Request) -> None:
        request.headers.setdefault("user-agent", user_agent)

    return _ensure_user_agent


@asynccontextmanager
async def _open_http(url: str, *, headers: dict[str, str] | None = None, auth: httpx.Auth | None = None):
    """Open a StreamableHTTP transport, yielding (read, write, get_session_id).

    Wraps ``streamable_http_client`` (the non-deprecated successor to the
    removed ``streamablehttp_client``) with an MCP-default httpx client so
    callers can still inject headers or an auth handler.
    """
    # A User-Agent the caller set is the identity they asked for, and it has to reach the
    # auth-flow requests too — where only the hook can put it. The caller's spelling is
    # dropped in favour of the canonical one rather than merged alongside it: the header
    # block comes out of hand-written server config, where `user-agent` is a natural way
    # to write it, and keeping both keys would put the field on the wire twice. RFC 9110
    # §5.5 makes User-Agent a singleton, and a doubled one is the sort of anomaly the bot
    # filters this hook exists for score against.
    caller = headers or {}
    caller_key = next((k for k in caller if k.lower() == "user-agent"), None)
    user_agent = caller[caller_key] if caller_key else _user_agent()
    headers = {"User-Agent": user_agent, **{k: v for k, v in caller.items() if k.lower() != "user-agent"}}
    async with create_mcp_http_client(headers=headers, auth=auth) as client:
        # The OAuth handshake runs on this client, so this is where the User-Agent hook
        # has to go — the headers above never reach the requests the flow hand-builds.
        # `create_mcp_http_client` takes no `event_hooks`, hence the assignment after
        # construction; it keeps whatever hooks the client already carries.
        client.event_hooks = {
            **client.event_hooks,
            "request": [*client.event_hooks.get("request", []), _user_agent_hook(user_agent)],
        }
        async with streamable_http_client(url, http_client=client) as streams:
            yield streams


_INITIALIZE_RESULTS: weakref.WeakKeyDictionary[Any, InitializeResult] = weakref.WeakKeyDictionary()
"""The ``InitializeResult`` of each live session ``session()`` yields; ``ClientSession`` keeps only its capabilities."""


async def _initialize(s: ClientSession) -> None:
    """Run the initialize handshake on *s* and record its result for ``initialize_result``."""
    _INITIALIZE_RESULTS[s] = await s.initialize()


def initialize_result(s: Any) -> InitializeResult | None:
    """The ``InitializeResult`` the server answered *s*'s handshake with: server info and instructions.

    None for a session that ``session()`` did not open.
    """
    return _INITIALIZE_RESULTS.get(s)


@asynccontextmanager
async def _http_session(
    server_name: str,
    server_url: str,
    *,
    client_name: str | None = None,
    cred_backend: str | None = None,
    creds_path: Path | None = None,
):
    """OAuth-authenticated HTTP MCP session. Pre-flight refresh before connecting.

    creds_path: read tokens from this file instead of DEFAULT_CREDS_PATH. Must match
        whatever login() wrote to, or the session reads an empty store.
    """
    storage = FileTokenStorage(
        server_name, creds_path or DEFAULT_CREDS_PATH, backend=resolve_cred_backend(cred_backend)
    )
    await _pre_flight_refresh(server_name, storage)

    # Unlike login(), this does NOT clear a stale confidential-client registration,
    # and must not: a pre-fix credential still refreshes fine here, because
    # _pre_flight_refresh sends client_id + client_secret in the body — that is
    # client_secret_post, a *single* auth method, so it never hit the double-auth
    # bug. Once the refresh token dies, _no_browser raises ReauthenticationRequired
    # → "Run: mcpgen login" → which does clear and re-register as a public client.
    data = storage._load()
    redirect_uris = data.get(server_name, {}).get("client_info", {}).get("redirect_uris", [])
    callback_uri = redirect_uris[0] if redirect_uris else "http://localhost:0/callback"

    async def _no_browser(url: str) -> None:
        raise ReauthenticationRequired(f"OAuth re-auth needed for '{server_name}'. Run: mcpgen login {server_name}")

    async def _no_callback() -> tuple[str, str | None]:
        raise ReauthenticationRequired(f"OAuth re-auth needed for '{server_name}'. Run: mcpgen login {server_name}")

    provider = OAuthClientProvider(
        server_url=server_url,
        client_metadata=_client_metadata(server_name, callback_uri, client_name),
        storage=storage,
        redirect_handler=_no_browser,
        callback_handler=_no_callback,
    )

    async with _open_http(server_url, auth=provider) as (read, write, _):
        async with ClientSession(read, write) as s:
            await _initialize(s)
            yield s


@asynccontextmanager
async def _stdio_session(command: str, args: list[str], env: dict[str, str] | None = None):
    """Stdio MCP session — no auth.

    env keys are merged on top of the SDK's safe inherited environment:
    ``{**get_default_environment(), **env}``.  The SDK's default allowlist is
    ``HOME, LOGNAME, PATH, SHELL, TERM, USER``; any keys not in that list (e.g.
    ``CONTEXT7_API_KEY``) must be passed explicitly via ``env`` — they are NOT
    automatically inherited from ``os.environ``.

    When ``env`` is None the child receives only ``get_default_environment()``.
    To forward shell env vars, use the ``--env KEY[=VAL]`` CLI flag, which
    constructs the ``env`` dict before calling this function.
    """
    params = StdioServerParameters(command=command, args=args, env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as s:
            await _initialize(s)
            yield s


@asynccontextmanager
async def _static_headers_session(url: str, headers: dict[str, str]):
    """HTTP MCP session with arbitrary static headers (e.g. from a config ``headers`` block).

    Bypasses OAuth entirely.  Supports any header, not just Authorization.
    """
    async with _open_http(url, headers=headers) as (read, write, _):
        async with ClientSession(read, write) as s:
            await _initialize(s)
            yield s


@asynccontextmanager
async def _bearer_session(url: str, bearer: str):
    """HTTP MCP session authenticated with a static Bearer token (e.g. a GitHub PAT).

    Bypasses OAuth entirely — the caller is responsible for providing a valid token.
    The token is held only in memory and never written to disk.
    """
    async with _static_headers_session(url, {"Authorization": f"Bearer {bearer}"}) as s:
        yield s


@asynccontextmanager
async def session(
    server: str,
    *,
    cmd: str | None = None,
    url: str | None = None,
    bearer: str | None = None,
    client_name: str | None = None,
    config_path: str | Path | None = None,
    cred_backend: str | None = None,
    creds_path: Path | None = None,
    env: dict[str, str] | None = None,
):
    """Yield an initialized MCP ClientSession.

    cmd: if provided, use stdio transport (no auth).
    bearer: static Bearer token — routes through HTTP with Authorization header,
        bypassing OAuth. Intended for APIs that use PATs (e.g. GitHub). Takes
        precedence over OAuth when both url and bearer are provided.
    url: inline server URL — routes through HTTP + OAuth keyed by `server` name,
        overriding config. client_name: inline OAuth client_name override.
    config_path: read the server registry from this file instead of the default search.
    creds_path: read OAuth tokens from this file instead of DEFAULT_CREDS_PATH. Only
        meaningful on the OAuth path — the stdio, bearer, static-header, and raw-URL
        transports store no credentials.
    server: a configured name (servers()) → HTTP + OAuth; otherwise a raw URL.
    env: extra env vars forwarded to the stdio subprocess (merged over the SDK's
        safe allowlist). Keys NOT in ``get_default_environment()`` (e.g. API keys)
        must be supplied here; they are NOT inherited from ``os.environ`` otherwise.
        No-op for non-stdio transports.
    """
    _servers = servers(config_path=config_path)
    # SSE is discovered by discovery.py but has no transport adapter here. Refuse
    # up front rather than letting the URL fall into the Streamable HTTP path and
    # fail with an opaque protocol error.
    #
    # Only --stdio and --url are exempt, because only those re-target the
    # transport. --bearer must NOT exempt: it is an auth override, so with a
    # config-declared SSE entry the URL still resolves from that same entry and
    # `--bearer` would route an SSE endpoint into _bearer_session → Streamable
    # HTTP → exactly the opaque error this guard exists to prevent.
    #
    # An inline --url carries no declared type, so config-declared entries are
    # all this can catch; that limit is documented rather than guessed at from
    # URL shape.
    if cmd is None and url is None and _types_cache.get(server) == "sse":
        raise ValueError(
            f"server {server!r} uses SSE transport, which this mcpgen version does not support. "
            'Re-register it with "type": "http" if the server speaks Streamable HTTP, '
            "or pass --stdio to run it locally."
        )
    resolved_url = url or _servers.get(server)
    # Resolve a stdio spec: explicit --stdio flag takes precedence over config.
    stdio_spec: dict | None = None
    if cmd is not None:
        parts = shlex.split(cmd)
        stdio_spec = {"command": parts[0], "args": parts[1:], "env": env}
    elif server in _stdio_cache and url is None and bearer is None:
        stdio_spec = dict(_stdio_cache[server])
        if env:
            stdio_spec["env"] = {**(stdio_spec.get("env") or {}), **env}
    if stdio_spec is not None:
        async with _stdio_session(**stdio_spec) as s:
            yield s
    elif bearer is not None:
        target = resolved_url or server
        async with _bearer_session(target, bearer) as s:
            yield s
    elif resolved_url is not None and _headers_cache.get(server):
        # Config-supplied static headers (e.g. Authorization: Bearer ${PAT}) — bypass OAuth.
        async with _static_headers_session(resolved_url, _headers_cache[server]) as s:
            yield s
    elif resolved_url is not None:
        async with _http_session(
            server,
            resolved_url,
            client_name=client_name,
            cred_backend=cred_backend,
            creds_path=creds_path,
        ) as s:
            yield s
    elif "://" not in server:
        raise ValueError(f"server {server!r} not found in config and is not a URL")
    else:
        # Raw URL, no auth
        async with _open_http(server) as (read, write, _):
            async with ClientSession(read, write) as s:
                await _initialize(s)
                yield s


class _SessionBlock:
    """Owns every live session for one ``McpBridgeCaller.connected()`` block.

    All context managers are entered and exited by a single owner task. This is
    load-bearing, not stylistic: ``stdio_client`` and ``streamable_http_client``
    open anyio task groups, and anyio requires a cancel scope to be exited in the
    task that entered it. A session opened lazily inside an ``asyncio.gather()``
    child and closed from the parent would raise "Attempted to exit cancel scope
    in a different task". Funnelling every open through the owner removes that
    failure mode by construction.
    """

    def __init__(self, caller: McpBridgeCaller) -> None:
        self._caller = caller
        self._requests: asyncio.Queue = asyncio.Queue()
        self._sessions: dict[str, Any] = {}
        # Guards the open path only. call_tool() and read_resource() themselves
        # run unserialized, so asyncio.gather() over wrappers stays genuinely
        # concurrent — the SDK's ClientSession multiplexes on JSON-RPC request id.
        self._open_lock = asyncio.Lock()
        self._ready = asyncio.Event()
        self._task: asyncio.Task | None = None

    async def _owner(self) -> None:
        """Serve open-requests until a None sentinel arrives, then unwind."""
        async with AsyncExitStack() as stack:
            # Entering an empty AsyncExitStack cannot fail, so signalling ready
            # here cannot deadlock the starter.
            self._ready.set()
            while True:
                item = await self._requests.get()
                if item is None:
                    return
                server, future = item
                try:
                    opened = await stack.enter_async_context(self._caller._session_cm(server))
                except BaseException as exc:  # noqa: BLE001 — relayed to the requester
                    if not future.done():
                        future.set_exception(exc)
                else:
                    if future.done():
                        # Requester was cancelled while waiting. The session is
                        # already on the stack and will close at block exit.
                        continue
                    future.set_result(opened)

    async def start(self) -> None:
        self._task = asyncio.create_task(self._owner())
        await self._ready.wait()

    async def close(self) -> None:
        """Stop the owner and wait for the stack to unwind in the owner's task."""
        await self._requests.put(None)
        if self._task is not None:
            await self._task

    async def session_for(self, server: str) -> Any:
        """Return this block's session for *server*, opening it on first use."""
        existing = self._sessions.get(server)
        if existing is not None:
            return existing
        async with self._open_lock:
            existing = self._sessions.get(server)
            if existing is not None:
                return existing
            future: asyncio.Future = asyncio.get_running_loop().create_future()
            await self._requests.put((server, future))
            opened = await future
            self._sessions[server] = opened
            return opened


class McpBridgeCaller:
    """McpCaller implementation backed by the standalone MCP client.

    *call_timeout* bounds each ``tools/call`` round trip, in seconds, through the
    SDK's per-request read timeout. On expiry the SDK raises an ``McpError`` with
    code 408, bare from ``call()`` and ``call_tool_result()`` alike. The server is not told to cancel the
    call (no ``notifications/cancelled``), so the tool may still run to
    completion. The timeout does not cover opening the session (the
    ``initialize`` handshake, OAuth) or closing it. The bound is the SDK's rather
    than an outer cancel scope so the session still unwinds normally: an outer
    cancellation would also cut short the stdio transport's shutdown, which is
    what terminates the server's process tree. None (the default) waits forever.
    """

    def __init__(
        self,
        *,
        cmd: str | None = None,
        url: str | None = None,
        bearer: str | None = None,
        client_name: str | None = None,
        config_path: str | Path | None = None,
        cred_backend: str | None = None,
        creds_path: Path | None = None,
        env: dict[str, str] | None = None,
        call_timeout: float | None = None,
    ) -> None:
        self._cmd = cmd
        self._url = url
        self._bearer = bearer
        self._client_name = client_name
        self._config_path = config_path
        self._cred_backend = cred_backend
        self._creds_path = creds_path
        self._env = env
        self._read_timeout = None if call_timeout is None else timedelta(seconds=call_timeout)
        self._block: _SessionBlock | None = None

    def _session_cm(self, server: str):
        """The session context manager for *server* under this caller's config."""
        return session(
            server,
            cmd=self._cmd,
            url=self._url,
            bearer=self._bearer,
            client_name=self._client_name,
            config_path=self._config_path,
            cred_backend=self._cred_backend,
            creds_path=self._creds_path,
            env=self._env,
        )

    @asynccontextmanager
    async def connected(self):
        """Reuse one initialized session per server for the duration of the block.

        Inside the block every ``call()`` and ``read_resource()`` to the same
        server reuses one ``ClientSession``: one ``initialize()``, one stdio
        subprocess, one OAuth pre-flight refresh. Outside the block each of them
        opens and closes a session per invocation.

            caller = McpBridgeCaller(cmd="python server.py")
            async with caller.connected():
                await gh.get_me(caller)
                await gh.list_issues(caller, owner="octocat", repo="hello-world")

        Connection arguments are fixed per caller instance, so within one block
        the server name fully determines the connection; two callers never share
        a session. Not re-entrant. Sessions close on exit, including when the
        block body raises.
        """
        if self._block is not None:
            raise RuntimeError("McpBridgeCaller.connected() is not re-entrant")
        block = _SessionBlock(self)
        await block.start()
        self._block = block
        try:
            yield self
        finally:
            self._block = None
            await block.close()

    async def call(self, server: str, tool: str, arguments: dict) -> Any:
        """Call *tool* and return its parsed payload (see ``_parse_tool_result``).

        One-shot outside ``connected()``, the block's session for *server* inside
        it. A call error raised in a one-shot session is re-raised bare once the
        session has closed (see ``_one_shot``), so ``except McpError`` around a
        generated wrapper catches it either way.
        """
        return _parse_tool_result(await self.call_tool_result(server, tool, arguments))

    async def call_tool_result(self, server: str, tool: str, arguments: dict) -> CallToolResult:
        """Call *tool* and return the SDK's unparsed ``CallToolResult``, ``isError`` included.

        For callers that must tell a tool's reported failure from its answer, which
        ``call()`` cannot: it parses an ``isError`` result like any other. Session
        handling, *call_timeout* and error propagation are ``call()``'s.
        ``_parse_tool_result`` turns the result into ``call()``'s payload.
        """

        async def invoke(s: Any) -> CallToolResult:
            return await s.call_tool(tool, arguments, read_timeout_seconds=self._read_timeout)

        block = self._block
        if block is None:
            return await self._one_shot(server, invoke)
        return await invoke(await block.session_for(server))

    async def read_resource(self, server: str, uri: str) -> Any:
        """Read the resource at *uri* and return its parsed contents (see ``parse_resource``)."""
        return parse_resource((await self.read_resource_result(server, uri)).contents)

    async def read_resource_result(self, server: str, uri: str) -> ReadResourceResult:
        """Read the resource at *uri* and return the SDK's unparsed ``ReadResourceResult``.

        Session handling is ``call()``'s: one-shot outside ``connected()``, the
        block's session for *server* inside it. A read error raised in a one-shot
        session is re-raised bare once the session has closed (see ``_one_shot``).
        """
        # Validated before any session opens, so a malformed URI costs no
        # subprocess spawn, handshake or OAuth refresh.
        url = _RESOURCE_URI.validate_python(uri)

        async def read(s: Any) -> ReadResourceResult:
            return await s.read_resource(url)

        block = self._block
        if block is None:
            return await self._one_shot(server, read)
        return await read(await block.session_for(server))

    async def _one_shot(self, server: str, op: Callable[[Any], Awaitable[_T]]) -> _T:
        """Run *op* on a fresh session for *server* and close it.

        An ``Exception`` raised by *op* is caught inside the session and re-raised
        after it closes. Raised through the session instead, it would cross the
        transport's anyio task groups and reach the caller as
        ``ExceptionGroup(ExceptionGroup(exc))``. Interrupts and anything the
        session itself raises (auth, transport) propagate unchanged. A failure
        the session raises while closing replaces the captured one, which is
        kept as its ``__context__`` when that is unset.
        """
        failure: Exception | None = None
        try:
            async with self._session_cm(server) as s:
                try:
                    return await op(s)
                except Exception as exc:  # noqa: BLE001 — re-raised below, outside the session
                    failure = exc
        except BaseException as close_exc:
            if failure is not None and close_exc.__context__ is None:
                close_exc.__context__ = failure
            raise
        assert failure is not None  # the body either returned or captured
        raise failure


def _parse_tool_result(result: CallToolResult) -> Any:
    """The payload ``McpBridgeCaller.call`` returns for *result*, whatever its ``isError``."""
    return parse([_summarize_content_item(item) for item in result.content])


def _summarize_content_item(item: Any) -> dict:
    """Reduce one MCP content block to a compact, JSON-safe dict.

    ``text`` blocks keep today's shape ({"type", "text"}). ``image`` / ``resource`` /
    ``resource_link`` blocks carry no useful `.text` — capturing only `.text` (as the
    old code did) silently degrades them to an empty string, hiding the payload from
    shape inference entirely. Record presence/metadata instead (never the raw
    base64/blob bytes, to keep shape-specs small).
    """
    item_type = getattr(item, "type", None)
    if item_type == "image":
        return {
            "type": "image",
            "mimeType": getattr(item, "mimeType", None),
            "has_data": bool(getattr(item, "data", None)),
        }
    if item_type == "resource":
        resource = getattr(item, "resource", None)
        return {
            "type": "resource",
            "mimeType": getattr(resource, "mimeType", None),
            "has_text": bool(getattr(resource, "text", None)),
            "has_blob": bool(getattr(resource, "blob", None)),
        }
    if item_type == "resource_link":
        uri = getattr(item, "uri", None)
        return {
            "type": "resource_link",
            "uri": str(uri) if uri is not None else None,
            "name": getattr(item, "name", None),
        }
    return {"type": item_type, "text": getattr(item, "text", "")}


def _parse_text(text: str) -> Any:
    """Parse a text payload into a Python value.

    JSON first; then ``ast.literal_eval`` for Python-repr payloads (e.g. servers
    that return single-quoted dicts like sqlite); then the plain string as a last
    resort so callers can still inspect the response. Tool text blocks and text
    resource contents both go through this chain.
    """
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        try:
            return ast.literal_eval(text)
        except (ValueError, SyntaxError):
            return text


def _parse_one(item: Any) -> Any:
    """Parse a single MCP content block into a Python value.

    Text blocks go through ``_parse_text``. Non-text content blocks (image /
    resource / resource_link) carry no `.text` to parse — return the block's own
    summary dict as-is rather than falling through to an empty string, so the
    shape-spec records something real.
    """
    item_type = item.get("type") if isinstance(item, dict) else getattr(item, "type", None)
    if item_type in ("image", "resource", "resource_link"):
        return item if isinstance(item, dict) else _summarize_content_item(item)
    text = item.get("text", "") if isinstance(item, dict) else getattr(item, "text", "")
    return _parse_text(text)


def parse(content_items: list) -> Any:
    """Extract the payload from an MCP tool result.

    MCP serializes a list return value as one content block per element, so a
    multi-block result must fold into a list — reading only the first block
    silently drops data, which is what this function used to do.

    A single block returns its value directly rather than a one-element list:
    that is the overwhelmingly common case and wrapping it would change the
    return type of every existing wrapper.

    ``structuredContent`` is deliberately not consulted. Its presence depends on
    whether the tool author annotated the return type, and its wrapping depends
    on whether the value is a JSON object, so relying on it would make
    correctness a function of someone else's type hints. Content blocks are
    transport-level and always present.
    """
    if not content_items:
        raise ValueError("MCP tool result has empty content")
    if len(content_items) == 1:
        return _parse_one(content_items[0])
    return [_parse_one(item) for item in content_items]


# The SDK types every resource URI as this annotation (``mcp.types.Resource.uri``,
# ``ResourceContents.uri``), so validating through it reproduces the SDK's
# normalization exactly: lower-cased scheme, percent-encoded spaces.
_RESOURCE_URI: TypeAdapter[AnyUrl] = TypeAdapter(Annotated[AnyUrl, UrlConstraints(host_required=False)])


def normalize_resource_uri(uri: str) -> str:
    """Return *uri* in the form the SDK puts on the wire and in listings.

    ``Dimension://ALL`` becomes ``dimension://ALL`` and ``a b`` becomes ``a%20b``.
    Every place a resource URI is used as a key must pass through here, or a key
    written from user input would not match the one read back from the server.
    Raises ``ValueError`` (pydantic ``ValidationError``) for a string that is not
    a URI.
    """
    return str(_RESOURCE_URI.validate_python(uri))


_ASCII_WHITESPACE = re.compile(r"[ \t\n\r\f\v]+")


def _parses_as_data(mime_type: str | None) -> bool:
    """True when text declared as *mime_type* goes through ``_parse_text``.

    An absent mimeType, ``text/plain`` and the JSON types (``application/json``,
    any ``+json`` suffix) do; any other declared type names a format of its own
    (Markdown, CSV, HTML, XML, YAML), whose text is kept as the server sent it.
    ``text/plain`` stays parsed because servers commonly label JSON with it.
    """
    if mime_type is None:
        return True
    essence = mime_type.split(";", 1)[0].strip().lower()
    return essence in ("", "text/plain", "application/json") or essence.endswith("+json")


def _parse_resource_one(item: TextResourceContents | BlobResourceContents) -> Any:
    if isinstance(item, TextResourceContents):
        return _parse_text(item.text) if _parses_as_data(item.mimeType) else item.text
    # Line-wrapped (MIME-style) base64 is accepted; anything outside the standard
    # alphabet, such as URL-safe base64, raises instead of silently decoding to
    # different bytes.
    return base64.b64decode(_ASCII_WHITESPACE.sub("", item.blob), validate=True)


def parse_resource(contents: Sequence[TextResourceContents | BlobResourceContents]) -> Any:
    """Extract the payload from the ``contents`` of an MCP ``resources/read`` result.

    Text contents declared as JSON, ``text/plain`` or with no mimeType parse
    exactly like tool text blocks (``_parse_text``); text of any other declared
    type is returned as the string (see ``_parses_as_data``). Blob contents are
    base64-decoded to ``bytes``, raising ``ValueError`` for invalid base64. One content returns its value directly, several return a list of
    per-content values in server order — the same folding as ``parse``.
    Per-content URIs and mimeTypes are not returned.
    """
    if not contents:
        raise ValueError("MCP resource read returned no contents")
    if len(contents) == 1:
        return _parse_resource_one(contents[0])
    return [_parse_resource_one(item) for item in contents]


_MAX_LIST_PAGES = 1000
"""Upper bound on pages fetched for one listing; a server that never stops paging fails loudly."""

LIST_PAGE_TIMEOUT = 60.0
"""Seconds ``_list_all_pages`` waits for each page; ``ClientSession`` sets no read timeout of its own."""


async def _list_all_pages(fetch: Callable[..., Awaitable[Any]], field: str) -> list:
    """Collect *field* from every page of a paginated MCP list request.

    The first request carries no params, as the SDK's own no-argument call does.
    An absent or empty ``nextCursor`` ends the listing. A cursor the server has
    already handed out, or more than ``_MAX_LIST_PAGES`` pages, raises
    ``ValueError`` rather than looping forever. A page that takes longer than
    ``LIST_PAGE_TIMEOUT`` raises ``TimeoutError``; the bound is per page, so a
    long listing that keeps answering is not cut short.
    """
    items: list = []
    seen: set[str] = set()
    params: PaginatedRequestParams | None = None
    for _ in range(_MAX_LIST_PAGES):
        with anyio.move_on_after(LIST_PAGE_TIMEOUT) as deadline:
            page = await fetch(params=params)
        if deadline.cancelled_caught:
            raise TimeoutError(f"MCP server sent no {field} page within {LIST_PAGE_TIMEOUT:g}s")
        items.extend(getattr(page, field))
        cursor = page.nextCursor
        if not cursor:
            return items
        if cursor in seen:
            raise ValueError(f"MCP server repeated pagination cursor {cursor!r} while listing {field}")
        seen.add(cursor)
        params = PaginatedRequestParams(cursor=cursor)
    raise ValueError(f"MCP server returned more than {_MAX_LIST_PAGES} pages while listing {field}")


def _dump_listing(item: Any) -> dict:
    return item.model_dump(mode="json", exclude_none=True, by_alias=True)


async def _every_page(fetch: Callable[..., Awaitable[Any]], field: str) -> tuple[list, bool]:
    return await _list_all_pages(fetch, field), False


async def _first_page(fetch: Callable[..., Awaitable[Any]], field: str) -> tuple[list, bool]:
    page = await fetch(params=None)
    return list(getattr(page, field)), bool(page.nextCursor)


async def _resource_listing(
    s: Any,
    *,
    statics: bool,
    pages: Callable[[Callable[..., Awaitable[Any]], str], Awaitable[tuple[list, bool]]],
) -> tuple[list[dict], bool, list[dict], bool]:
    """``(resources, more_resources, templates, more_templates)`` read via *pages*.

    Shared body of ``list_resource_inventory`` and ``preview_resource_inventory``;
    see the former for the capability gate, METHOD_NOT_FOUND and *statics*.
    """
    capabilities = s.get_server_capabilities()
    if capabilities is None or capabilities.resources is None:
        return [], False, [], False
    raw_resources, more_resources = await pages(s.list_resources, "resources") if statics else ([], False)
    resources = []
    for resource in raw_resources:
        entry = _dump_listing(resource)
        entry["uri"] = normalize_resource_uri(str(resource.uri))
        resources.append(entry)
    try:
        raw_templates, more_templates = await pages(s.list_resource_templates, "resourceTemplates")
    except McpError as exc:
        if exc.error.code != METHOD_NOT_FOUND:
            raise
        raw_templates, more_templates = [], False
    return resources, more_resources, [_dump_listing(t) for t in raw_templates], more_templates


async def list_resource_inventory(s: Any, *, statics: bool = True) -> tuple[list[dict], list[dict]]:
    """List every resource and resource template on the initialized session *s*.

    Returns ``(resources, templates)`` as plain JSON-safe dicts — the SDK models
    dumped by alias with ``None`` fields dropped — so each carries ``uri`` or
    ``uriTemplate`` plus whatever of ``name``, ``title``, ``description``,
    ``mimeType``, ``size``, ``icons``, ``annotations`` and ``_meta`` the server
    sent, and any non-standard fields too (the SDK models allow extras). A
    resource's ``uri`` is in ``normalize_resource_uri`` form; a template's
    ``uriTemplate`` is the server's string unchanged.

    A server that does not advertise the ``resources`` capability gets no
    requests and yields ``([], [])``. ``resources/templates/list`` answered with
    METHOD_NOT_FOUND yields no templates, since some servers implement only
    ``resources/list``; every other ``McpError`` propagates.

    ``statics=False`` sends no ``resources/list`` and yields ``[]`` for
    resources, for callers that want only the templates of a server that may
    list thousands of static resources.
    """
    resources, _, templates, _ = await _resource_listing(s, statics=statics, pages=_every_page)
    return resources, templates


async def preview_resource_inventory(s: Any, *, statics: bool = True) -> tuple[list[dict], bool, list[dict], bool]:
    """First page of each listing: ``(resources, more_resources, templates, more_templates)``.

    One request per list at most, no cursor followed: a ``more_*`` flag is True
    when the server offered a further page. Entries, the capability gate,
    METHOD_NOT_FOUND and *statics* are as in ``list_resource_inventory``.
    """
    return await _resource_listing(s, statics=statics, pages=_first_page)


# ---------------------------------------------------------------------------
# Login flow (browser-based initial OAuth)
# ---------------------------------------------------------------------------


def _parse_callback_query(query: str) -> tuple[str | None, str | None]:
    """Extract (code, state) from an OAuth redirect query string.

    Shared by both callback paths — the local HTTP server and the headless
    paste-the-URL prompt — so an authorization denial surfaces identically in
    either mode.

    Raises ValueError when the authorization server returned an error.
    """
    params = parse_qs(query)
    error = params.get("error", [None])[0]
    if error:
        description = params.get("error_description", ["(no description)"])[0]
        raise ValueError(f"OAuth authorization failed: {error} — {description}")
    return params.get("code", [None])[0], params.get("state", [None])[0]


def _is_headless() -> bool:
    """Return True when no interactive browser is reachable (container, no display).

    MCPGEN_HEADLESS overrides the detection in both directions: set it to
    1/true/yes/on to force the paste-the-URL flow, or to anything else (e.g. 0)
    to force the browser flow.
    """
    override = os.environ.get("MCPGEN_HEADLESS")
    if override is not None:
        return override.strip().lower() in ("1", "true", "yes", "on")
    # macOS/Windows: the user's own desktop — a browser is always reachable.
    if sys.platform in ("darwin", "win32"):
        return False
    return not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


async def _local_callback_server(port: int = 0) -> tuple[int, asyncio.Future]:
    """Start a local HTTP server to receive the OAuth redirect. Returns (port, future)."""
    loop = asyncio.get_event_loop()
    future: asyncio.Future[tuple[str | None, str | None]] = loop.create_future()

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        code: str | None = None
        state: str | None = None
        failure: ValueError | None = None
        try:
            data = await reader.read(4096)
            first_line = data.decode(errors="replace").split("\n")[0]
            path = first_line.split(" ")[1] if " " in first_line else ""
            try:
                code, state = _parse_callback_query(urlparse(path).query)
            except ValueError as exc:
                failure = exc
            body = (
                b"<html><body><h1>Login failed. You can close this tab.</h1></body></html>"
                if failure is not None
                else b"<html><body><h1>Login complete. You can close this tab.</h1></body></html>"
            )
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        finally:
            writer.close()
            if not future.done():
                if failure is not None:
                    future.set_exception(failure)
                else:
                    future.set_result((code, state))

    try:
        server = await asyncio.start_server(_handle, "localhost", port)
    except OSError as exc:
        if exc.errno == _errno.EADDRINUSE and port != 0:
            server = await asyncio.start_server(_handle, "localhost", 0)
        else:
            raise

    actual_port = server.sockets[0].getsockname()[1]

    async def _serve_until_done() -> None:
        async with server:
            # The future may carry an OAuth error (see _handle). Swallow it here —
            # this task exists only to keep the socket open until the callback
            # lands; the exception is delivered to callback_handler, which awaits
            # the same future.
            with suppress(BaseException):
                await future

    asyncio.create_task(_serve_until_done())
    return actual_port, future


def _persist_token_endpoint(
    storage: FileTokenStorage,
    server_name: str,
    provider: OAuthClientProvider | None,
) -> None:
    """Cache the exact token endpoint the SDK exchanged this token against.

    `_pre_flight_refresh` refuses to renew without it, so this has to be saved
    wherever a token is — including the paths where the session itself failed.
    Runs twice when the session fails *after* `initialize()`; the second write is
    the same value, so it costs a load/save and nothing else.

    `_get_token_endpoint()` is the SDK's own resolution: the discovered
    `oauth_metadata.token_endpoint`, or `<origin>/token` when the server publishes no
    discovery document. Asking it caches the endpoint that just issued the token in hand,
    rather than one reconstructed from the metadata.

    It is private API, accessed directly on purpose: a `getattr` chain would turn an SDK
    rename into a silent no-op — no endpoint written, every credential expiring into a
    browser prompt. `mcp` is pinned to a range, so let a rename raise;
    `test_sdk_provider_resolves_token_endpoint` pins the name.
    """
    if provider is None:  # only reachable before the handshake, when no token exists
        return
    endpoint = provider._get_token_endpoint()
    if not endpoint:
        return

    def apply(data: dict) -> None:
        data.setdefault(server_name, {})["token_endpoint"] = str(endpoint)

    storage._mutate(apply)


def _restore_stash(server_name: str, stashed: dict) -> Callable[[dict], None]:
    """Build the ``_mutate`` callback that puts *stashed* back for *server_name*.

    The re-check inside the lock is why this is a callback rather than a plain save: the
    handler's read predates the lock by a whole browser round, and writing the stash over
    a token another mcpgen process cached in the meantime is the lockout this restore
    exists to prevent.

    The check is on ``tokens`` alone, not the whole entry, because a login's own
    post-registration failure — cancelled consent, callback timeout — leaves fresh
    ``client_info`` with no tokens, and skipping the restore there would be the same
    lockout. The cost is a concurrent same-server login caught mid-registration: it
    presents a token-less entry too, so the stash lands over its registration and its
    exchange pairs fresh tokens with the stale ``client_id``. Same-server concurrent
    logins are last-writer-wins by design, and that pair is not silent — the next refresh
    draws ``invalid_client`` or ``invalid_grant``, so it costs one browser prompt.
    """

    def restore(fresh: dict) -> None:
        if not (fresh.get(server_name) or {}).get("tokens"):
            fresh[server_name] = stashed

    return restore


_DESCRIBE_LIMIT = 200
"""Per-leaf cap on the exception text in a one-line error. Shared with the response-body
bound in ``_pre_flight_refresh``: enough to identify the failure, short enough to read."""

_DESCRIBE_TOTAL_LIMIT = 600
"""Cap on a whole flattened exception group. The per-leaf bound alone lets an N-leaf
group produce an N × ~215-character "one-line" message; this is what keeps it one line."""


def _carries_interrupt(exc: BaseException) -> bool:
    """True if *exc* is, or wraps, a control-flow exception we must not relabel.

    anyio task groups wrap even a single exception, so a Ctrl-C raised inside the
    session surfaces as ``BaseExceptionGroup([KeyboardInterrupt])`` — a flat
    isinstance check on the outermost exception would miss it and report a server
    fault instead of an interrupt.

    A group holding *both* an interrupt and a real failure counts as an interrupt
    and propagates unconverted. That is deliberate: the user asked to stop, and
    the group still carries the other exception for anyone who wants it, whereas
    converting would discard the interrupt and keep the process running.
    """
    if isinstance(exc, (KeyboardInterrupt, SystemExit, asyncio.CancelledError)):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return any(_carries_interrupt(inner) for inner in exc.exceptions)
    return False


def _describe(exc: BaseException) -> str:
    """Render *exc* with its real cause visible, flattening exception groups.

    ``str(BaseExceptionGroup)`` is only ever "unhandled errors in a TaskGroup
    (1 sub-exception)" — useless to whoever has to decide whether the server
    returned 502, DNS failed, or TLS did. The transport error always arrives
    wrapped, so the leaves are the whole message.

    Each leaf is capped: an ``HTTPStatusError`` can carry a whole HTML error page
    in its message, and this ends up on one CLI line. Same reasoning — and same
    bound — as the response-body truncation in ``_pre_flight_refresh``. The joined
    result is capped too: leaves are bounded but their *number* is not, so the
    per-leaf bound alone does not keep a wide group to one readable line.

    Each leaf is also redacted: the MCP SDK reports a token or registration response that
    fails validation by interpolating the pydantic error, which quotes the rejected body
    back as a Python repr, and `login()` feeds this into `PostLoginCheckFailed`, which
    `cli.py` prints to stderr. Redaction runs per leaf and before both caps, so a secret
    cannot survive by sitting past one.
    """
    if isinstance(exc, BaseExceptionGroup):
        joined = "; ".join(_describe(inner) for inner in exc.exceptions)
        if len(joined) > _DESCRIBE_TOTAL_LIMIT:
            joined = joined[:_DESCRIBE_TOTAL_LIMIT] + "…"
        return joined
    text = _redact_secret_text(str(exc))
    if len(text) > _DESCRIBE_LIMIT:
        text = text[:_DESCRIBE_LIMIT] + "…"
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _load_store_for_login(storage: FileTokenStorage) -> dict:
    """Read the whole store for a login that is about to write its entry; call under the lock.

    A corrupt store must not stop this read: a login exists to produce a fresh valid
    entry, so failing it on unparseable JSON leaves hand-deleting the file as the only
    route back. Falling through to `{}` is no better — the caller's save would write that
    empty view over other servers' entries, which may still be recoverable by hand. So
    the bad file is moved aside and kept, and `{}` is returned. Only the login paths do
    this; `_file_load` keeps raising for `_pre_flight_refresh` and the SDK's mid-flow
    reads, which run with nobody at the keyboard.

    Raises LoginWontHelp when the file cannot be moved aside.
    """
    try:
        return storage._load()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        # Both mean bytes on disk that are not a store: `UnicodeDecodeError` from
        # `read_text`, `json.JSONDecodeError` from `json.loads` and from
        # `_require_store` for a file that parses into something other than an object.
        # Narrower than OSError on purpose — an unreadable *path* (permissions, a
        # directory in the way) is not a corrupt store and must propagate.
        # Nanoseconds, not seconds: two corrupt-store logins in the same second would
        # otherwise `os.replace` one quarantine over the other.
        quarantine = storage._path.with_name(f"{storage._path.name}.corrupt.{time.time_ns()}")
        try:
            os.replace(storage._path, quarantine)
        except OSError as move_failed:
            # Continuing would save `{}` over the bytes the quarantine exists to
            # preserve. Stop instead: the file is still there and the message says what
            # to do with it. `LoginWontHelp` rather than a subclass — no token was
            # cached and the token endpoint was never contacted — and `cli.py` and the
            # generated runner already catch the base, so this prints as a message
            # rather than a traceback.
            raise LoginWontHelp(
                f"{storage._path} is not a readable credential store ({exc}) and could not be moved aside "
                f"({move_failed}). Move or delete it by hand, then run login again."
            ) from exc
        print(
            f"[mcpgen] {storage._path} is not a readable credential store ({exc}); moved to {quarantine}. "
            f"Other servers' entries are in that file if you need them.",
            file=sys.stderr,
            flush=True,
        )
        return {}


def _login_server_url(server_name: str, url: str | None, config_path: str | Path | None) -> str:
    """The URL `login()` and `check_login()` authenticate against: *url*, else the configured one."""
    _servers = servers(config_path=config_path)
    server_url = url or _servers.get(server_name)
    if server_url is None:
        raise ValueError(f"Unknown server {server_name!r}. Pass --url or add it to config. Known: {list(_servers)}")
    return server_url


def _every_leaf_is(exc: BaseException, kind: type[BaseException]) -> bool:
    if isinstance(exc, BaseExceptionGroup):
        return all(_every_leaf_is(inner, kind) for inner in exc.exceptions)
    return isinstance(exc, kind)


async def check_login(
    server_name: str,
    creds_path: Path = DEFAULT_CREDS_PATH,
    *,
    url: str | None = None,
    client_name: str | None = None,
    config_path: str | Path | None = None,
    cred_backend: str | None = None,
) -> bool:
    """Whether the stored credential for *server_name* still opens a working session.

    `mcpgen login` runs this before `login()` unless `--force` is given, so a credential
    that still works costs no browser round. It opens the session every other command
    opens: `_pre_flight_refresh` first renews a token near or past expiry, then
    `list_tools` confirms the resource server accepts the token, since a token can look
    fresh on disk and still be revoked.

    Returns True, after printing a confirmation, when the session works. Returns False
    when a browser login is needed: no token is stored, the store cannot be parsed
    (`login()` moves it aside), or the credential is dead (`ReauthenticationRequired`,
    from the refresh or from a 401 inside the session).

    Raises
    ------
    ValueError
        *server_name* is not configured and no *url* was given.
    TokenRefreshUnavailable
        From `_pre_flight_refresh`: the renewal failed in a way a browser round cannot fix.
    LoginWontHelp
        The session failed any other way: a 502 from the origin, a transport error, an
        MCP error from `list_tools`. Nothing says the credential is at fault.
    """
    server_url = _login_server_url(server_name, url, config_path)
    storage = FileTokenStorage(server_name, creds_path, backend=resolve_cred_backend(cred_backend))
    try:
        before = _stored_tokens(storage)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return False
    if not before:
        return False

    try:
        async with _http_session(
            server_name, server_url, client_name=client_name, cred_backend=cred_backend, creds_path=creds_path
        ) as s:
            tools = await s.list_tools()
    except BaseException as exc:
        if _carries_interrupt(exc) or isinstance(exc, TokenRefreshUnavailable):
            raise
        # A 401 inside the session reaches the SDK's authorization branch, where
        # `_http_session`'s redirect handler raises this, wrapped in the transport's group.
        if _every_leaf_is(exc, ReauthenticationRequired):
            print(f"The stored credential for {server_name!r} no longer works; logging in again.")
            return False
        # `from None`, as in `login()`: `_describe` redacts, and the chain could carry a
        # token response the SDK quoted back.
        raise LoginWontHelp(
            f"The stored credential for {server_name!r} could not be checked: {_describe(exc)}."
        ) from None

    refreshed = "; token refreshed" if _stored_tokens(storage).get("access_token") != before.get("access_token") else ""
    print(f"Already logged in ({server_name}){refreshed}; {len(tools.tools)} tool(s) available")
    return True


async def login(
    server_name: str,
    creds_path: Path = DEFAULT_CREDS_PATH,
    *,
    url: str | None = None,
    client_name: str | None = None,
    config_path: str | Path | None = None,
    cred_backend: str | None = None,
    headless: bool | None = None,
    callback_timeout: float | None = None,
) -> None:
    """Full browser-based OAuth login for server_name. Caches tokens + token_endpoint.

    url/client_name: inline overrides (no config entry needed).
    config_path: read the server registry from this file instead of the default search.
    headless: True prints the authorization URL and reads the pasted callback URL
        from stdin instead of opening a browser; False forces the browser flow;
        None (default) auto-detects via _is_headless().
    callback_timeout: seconds to wait for the browser redirect; None (default) uses
        _CALLBACK_TIMEOUT, and any value <= 0 waits indefinitely. Ignored in
        headless mode, where the stdin read is never bounded.

    Raises PostLoginCheckFailed when the OAuth flow succeeded but the post-login
    session failed: the token is saved and re-running login will not help.

    Raises LoginWontHelp when the credential store cannot be parsed *and* cannot be
    moved aside. The fix is a human moving that file, so no browser round is attempted.
    """
    server_url = _login_server_url(server_name, url, config_path)
    storage = FileTokenStorage(server_name, creds_path, backend=resolve_cred_backend(cred_backend))

    # Stash the existing entry before clearing it. If the OAuth flow fails before it
    # produces a token (user cancel, network error, bad registration), the handler at the
    # bottom of this function restores it so the caller is not locked out of a
    # previously-working server. Once a token has been exchanged the stash is stale.
    #
    # Read, quarantine, pop and save are one cycle under the store lock, so two logins
    # finding the same corrupt file cannot each move it aside and race over the survivor.
    # The lock does not span the whole function: the window from here to the restore
    # covers the browser round, and holding it would stall every other mcpgen process for
    # as long as a human takes to click through a consent screen.
    with _store_locks(storage._lock_backend, storage._path):
        data = _load_store_for_login(storage)
        stashed = data.pop(server_name, None)
        storage._save(data)

    if headless is None:
        headless = _is_headless()
    timeout = _CALLBACK_TIMEOUT if callback_timeout is None else callback_timeout

    provider: OAuthClientProvider | None = None

    try:
        callback_future: asyncio.Future | None = None

        if headless:
            # No local server: the redirect URI is never actually fetched, the
            # user pastes it back. Port-less keeps the registered URI stable
            # across runs, which matters for servers that pin redirect_uris.
            callback_uri = "http://localhost/callback"

            async def redirect_handler(url: str) -> None:
                print(f"\nOpen this URL in your browser:\n\n{url}\n", file=sys.stderr, flush=True)

            async def callback_handler() -> tuple[str, str | None]:
                print(
                    "After authorizing, paste the full callback URL here (http://localhost.../callback?code=...):",
                    file=sys.stderr,
                    flush=True,
                )
                # run_in_executor: a bare sys.stdin.readline() would block the loop.
                loop = asyncio.get_running_loop()
                line = (await loop.run_in_executor(None, sys.stdin.readline)).strip()
                if not line:
                    raise ValueError("No URL pasted — login aborted.")
                code, state = _parse_callback_query(urlparse(line).query)
                if code is None:
                    raise ValueError(f"Pasted URL has no ?code= parameter: {line[:120]}")
                return code, state

        else:
            port, callback_future = await _local_callback_server()
            callback_uri = f"http://localhost:{port}/callback"

            async def redirect_handler(url: str) -> None:
                print(f"\nOpening browser: {url}\n")
                webbrowser.open(url)

            async def callback_handler() -> tuple[str, str | None]:
                print("Waiting for OAuth callback… (complete login in your browser)")
                assert callback_future is not None
                if timeout <= 0:  # opt-out: wait indefinitely
                    return await callback_future
                try:
                    # wait_for cancels the future on timeout; _serve_until_done
                    # awaits the same future under suppress(), so the background
                    # task exits cleanly instead of dangling.
                    return await asyncio.wait_for(callback_future, timeout)
                except asyncio.TimeoutError:
                    # Not the builtin: only 3.11+ aliases asyncio.TimeoutError to it.
                    raise TimeoutError(
                        f"No OAuth callback received within {timeout}s. The browser never "
                        "returned to mcpgen — some authorization servers just close the tab when you "
                        "cancel, without redirecting back. Retry, or use --headless to paste the "
                        "redirect URL manually."
                    ) from None

        provider = OAuthClientProvider(
            server_url=server_url,
            client_metadata=_client_metadata(server_name, callback_uri, client_name),
            storage=storage,
            redirect_handler=redirect_handler,
            callback_handler=callback_handler,
        )

        # Set before `_open_http` so the transport tasks it starts, where the SDK's auth flow
        # runs and logs, copy the value into their context.
        in_login = _IN_LOGIN.set(True)
        try:
            try:
                async with _open_http(server_url, auth=provider) as (read, write, _):
                    async with ClientSession(read, write) as s:
                        await s.initialize()

                        # Persist the token endpoint for later pre-flight refresh. Do this
                        # independently of any tool call — not every server exposes `whoami`.
                        _persist_token_endpoint(storage, server_name, provider)

                        # Confirm the authenticated session works with a server-agnostic
                        # call. `list_tools` is part of the MCP protocol — every server
                        # supports it, unlike any specific tool name.
                        tools = await s.list_tools()
                        print(f"Login OK ({server_name}); {len(tools.tools)} tool(s) available")
            except OAuthRegistrationError as e:
                # `from None`: `_explain_registration_error` redacts the text it returns,
                # and chaining the original would put the unredacted `client_secret` back
                # in front of anyone printing a traceback. This type is outside the
                # `LoginWontHelp` taxonomy, so a traceback is its normal rendering.
                raise _explain_registration_error(e) from None
        finally:
            _IN_LOGIN.reset(in_login)
            if callback_future is not None and not callback_future.done():
                callback_future.set_result((None, None))
            await asyncio.sleep(0)

    except BaseException as exc:
        # Did the flow get far enough to save a token? OAuthClientProvider writes it from
        # inside the auth handshake, before `initialize()` returns, so a failure raised out
        # of the session (a 502 from the origin, a transport error on the first call)
        # leaves a *usable* credential behind, and restoring the stash over it would throw
        # away the login the user just completed. Re-read storage rather than trust the
        # provider object: the SDK owns that write and this is the seam it wrote through.
        #
        # This read is unlocked and only picks a branch. The restore re-reads under the
        # lock, since another mcpgen process may have written during the browser round this
        # handler is unwinding; on the common path — a token was produced — that second
        # read never happens, keeping the keyring backend to one keychain round-trip.
        # Raising from this read would replace the failure the operator needs to see.
        try:
            data = storage._load()
        except Exception:  # noqa: BLE001 — never mask the original failure
            # Unreadable store: nothing can be said about what the flow produced, so fall
            # through to re-raising the original unclassified. `PostLoginCheckFailed` would
            # assert a token is cached, which is what could not be established, and the
            # resulting traceback puts the read error on screen alongside it.
            data, restorable = {}, False
        else:
            restorable = True
        produced = data.get(server_name) or {}
        if not produced.get("tokens"):
            # `restorable` is not redundant with the suppression below: the restore re-reads
            # under the lock and would likely succeed on a second try, and writing to a
            # store nobody could read is not something to do by accident.
            if stashed is not None and restorable:
                # The write fails for the same reasons the read does — a keyring backend
                # that has started refusing, a full disk, a permission change. Best effort:
                # the stash is a nicety, the original failure is the answer. The
                # suppression covers the lock too.
                with suppress(Exception):
                    storage._mutate(_restore_stash(server_name, stashed))
            raise

        # A token is only as good as the endpoint that can renew it: without one,
        # _pre_flight_refresh demands a new login the moment it expires. The normal
        # persistence sits after initialize(), which is what just failed, so do it here.
        # A storage error is carried into the message below rather than raised, and not
        # through warnings.warn — this is the one condition that silently reinstates the
        # re-prompt, and a UserWarning shows once per location and vanishes under
        # PYTHONWARNINGS=ignore. Which message applies depends on what is already on disk:
        # initialize() persists the endpoint too, so a list_tools() failure can arrive with
        # one cached, and `produced` was read after that write.
        unrenewable = ""
        try:
            _persist_token_endpoint(storage, server_name, provider)
        except Exception as save_exc:  # noqa: BLE001 — never mask the original failure
            if produced.get("token_endpoint"):
                unrenewable = (
                    f" The token endpoint could not be updated ({save_exc}); the previously "
                    f"cached one is still on disk, so a refresh works only if it has not moved."
                )
            else:
                unrenewable = (
                    f" The token endpoint could not be cached ({save_exc}), so the saved token "
                    f"cannot be refreshed and the next run will prompt for a new login."
                )

        # Keep the token, and tell the caller the failure came after authentication —
        # but never relabel an interrupt as a failed check.
        if _carries_interrupt(exc):
            raise
        # State only what is known. A token was issued; that does not prove the resource
        # server accepted it — a post-login 401, an MCP-level error from list_tools(), and
        # a 502 from the origin all land here, and none is fixed by another browser round.
        # `from None` because the SDK reports a token response that fails validation as
        # `OAuthTokenError(f"Invalid token response: {pydantic_error}")`, quoting the
        # rejected body: `_describe` redacts the message, and chaining would hand the same
        # credential back to anyone printing a traceback. `__context__` is still set, so
        # the original remains available programmatically.
        raise PostLoginCheckFailed(
            f"Login succeeded ({server_name}) and the token was saved, but the check that follows "
            f"it failed: {_describe(exc)}. Logging in again will not change this."
            f"{unrenewable}"
        ) from None

    print(f"Credentials saved to {creds_path}")


async def ensure_login(
    server_name: str,
    creds_path: Path = DEFAULT_CREDS_PATH,
    *,
    url: str | None = None,
    client_name: str | None = None,
    config_path: str | Path | None = None,
    cred_backend: str | None = None,
    headless: bool | None = None,
    callback_timeout: float | None = None,
    interactive: bool = True,
) -> None:
    """Ensure a usable token exists for server_name, refreshing or logging in.

    Silent when a valid (or refreshable) token is cached — runs the same
    pre-flight refresh as a normal call. Opens the browser via login() only when
    there is no token, or the refresh token itself is gone/expired. Idempotent:
    safe to call before every run.

    Cases:
    - Fresh token: no-op.
    - Near/past expiry, refresh_token present: silent out-of-band renewal.
    - Near/past expiry with nothing cached to refresh with (no refresh_token, no
      client_id, no token_endpoint): browser login.
    - Near/past expiry and the authorization server answers `invalid_grant`,
      `invalid_client`, or `unauthorized_client`: browser login. The last two fault
      the registration rather than the token, and login() drops the cached
      `client_info`, so the SDK registers anew.
    - Near/past expiry and the renewal failed any other way — unreachable server, a
      block page, a request the server faulted: no browser login,
      `TokenRefreshUnavailable` propagates. The refresh token is intact in all of
      those, so a browser round has nothing to replace.
    - No token at all: browser login.

    interactive=False never starts a login: each case above that would open one raises
    `ReauthenticationRequired` instead, so a background job can check or renew a
    credential and report the one clear error. The other cases behave as above.
    """
    storage = FileTokenStorage(server_name, creds_path, backend=resolve_cred_backend(cred_backend))
    try:
        await _pre_flight_refresh(server_name, storage)
    except ReauthenticationRequired:
        if not interactive:
            raise
        before, started = _stored_tokens(storage), time.time()
        await login(
            server_name,
            creds_path,
            url=url,
            client_name=client_name,
            config_path=config_path,
            cred_backend=cred_backend,
            headless=headless,
            callback_timeout=callback_timeout,
        )
        # Only reached when login() returned: a cancelled consent screen, a callback
        # timeout and an unpasted URL propagate from the call above, and none of those
        # says the store is at fault or should cost the caller its retry.
        _verify_login_took(storage, before, started)
        return
    if await storage.get_tokens() is None:  # first-time: no token cached at all
        if not interactive:
            raise ReauthenticationRequired(f"No token cached for '{server_name}'. Run: mcpgen login {server_name}")
        before, started = _stored_tokens(storage), time.time()
        await login(
            server_name,
            creds_path,
            url=url,
            client_name=client_name,
            config_path=config_path,
            cred_backend=cred_backend,
            headless=headless,
            callback_timeout=callback_timeout,
        )
        _verify_login_took(storage, before, started)


async def ensure_login_all(
    server_names: list[str],
    creds_path: Path = DEFAULT_CREDS_PATH,
    *,
    config_path: str | Path | None = None,
    cred_backend: str | None = None,
    headless: bool | None = None,
    callback_timeout: float | None = None,
    interactive: bool = True,
) -> None:
    """Run ensure_login() for each server, one at a time.

    Sequential on purpose: a parallel version would open several browser tabs at
    once and race for stdin in headless mode. Servers with a valid cached token
    are silent, so the common case costs nothing.
    """
    for name in server_names:
        await ensure_login(
            name,
            creds_path,
            config_path=config_path,
            cred_backend=cred_backend,
            headless=headless,
            callback_timeout=callback_timeout,
            interactive=interactive,
        )
