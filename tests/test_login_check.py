"""`mcpgen login` checks the stored credential before it opens a browser — network-free.

`check_login` decides; `_cmd_login` runs the browser login only when it says one is
needed, or when `--force` skips the check.
"""

from __future__ import annotations

import asyncio
import sys
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from mcpgen import _bridge, cli

if sys.version_info < (3, 11):  # pragma: no cover - version-gated
    from exceptiongroup import BaseExceptionGroup, ExceptionGroup

URL = "https://mcp.test/mcp"


def _seed(path, tokens: dict | None, **entry) -> None:
    data = {"acme": {**entry, **({"tokens": tokens} if tokens is not None else {})}}
    _bridge.FileTokenStorage("acme", path)._save(data)


def _fresh(access_token: str = "tok") -> dict:
    return {"access_token": access_token, "token_type": "Bearer", "expires_at": int(time.time()) + 3600}


def _working_session(tools: int = 3, on_open=None):
    """A stand-in for `_http_session` whose `list_tools` answers with *tools* tools."""

    @asynccontextmanager
    async def fake(server_name, server_url, **kwargs):
        if on_open is not None:
            on_open(kwargs["creds_path"])
        yield SimpleNamespace(list_tools=AsyncMock(return_value=SimpleNamespace(tools=[object()] * tools)))

    return fake


def _failing_session(exc: BaseException):
    @asynccontextmanager
    async def fake(server_name, server_url, **kwargs):
        raise exc
        yield  # pragma: no cover

    return fake


def _check(creds) -> bool:
    return asyncio.run(_bridge.check_login("acme", creds, url=URL, cred_backend="file"))


# ── check_login ──────────────────────────────────────────────────────────────


def test_no_stored_token_needs_a_login_without_opening_a_session(tmp_path):
    with patch.object(_bridge, "_http_session", _failing_session(AssertionError("no session expected"))):
        assert _check(tmp_path / "c.json") is False


def test_an_unparseable_store_needs_a_login(tmp_path):
    creds = tmp_path / "c.json"
    creds.write_text("{not json")
    assert _check(creds) is False


def test_a_working_credential_needs_no_login(tmp_path, capsys):
    creds = tmp_path / "c.json"
    _seed(creds, _fresh())
    with patch.object(_bridge, "_http_session", _working_session(tools=3)):
        assert _check(creds) is True
    out = capsys.readouterr().out
    assert "Already logged in (acme); 3 tool(s) available" in out
    assert "refreshed" not in out


def test_a_credential_renewed_on_the_way_in_says_so(tmp_path, capsys):
    """The session's pre-flight refresh replaced the access token: still no login."""
    creds = tmp_path / "c.json"
    _seed(creds, {**_fresh("old"), "expires_at": int(time.time()) - 10, "refresh_token": "rt"})

    def renew(path):
        _seed(path, {**_fresh("new"), "refresh_token": "rt"})

    with patch.object(_bridge, "_http_session", _working_session(on_open=renew)):
        assert _check(creds) is True
    assert "Already logged in (acme); token refreshed;" in capsys.readouterr().out


def test_a_dead_refresh_token_needs_a_login(tmp_path, capsys):
    """`_pre_flight_refresh` names the credential dead before the session opens."""
    creds = tmp_path / "c.json"
    _seed(creds, {**_fresh(), "expires_at": int(time.time()) - 10, "refresh_token": "rt"})
    dead = AsyncMock(side_effect=_bridge.ReauthenticationRequired("invalid_grant. Run: mcpgen login acme"))
    with patch.object(_bridge, "_pre_flight_refresh", dead):
        assert _check(creds) is False
    assert "no longer works" in capsys.readouterr().out


def test_a_renewal_a_browser_cannot_fix_propagates(tmp_path):
    creds = tmp_path / "c.json"
    _seed(creds, {**_fresh(), "expires_at": int(time.time()) - 10, "refresh_token": "rt"})
    down = AsyncMock(side_effect=_bridge.TokenRefreshUnavailable("token endpoint answered 503; retry later."))
    with patch.object(_bridge, "_pre_flight_refresh", down):
        with pytest.raises(_bridge.TokenRefreshUnavailable, match="503"):
            _check(creds)


def test_a_revoked_token_that_looks_fresh_needs_a_login(tmp_path, monkeypatch):
    """The resource server answers 401 to a token whose expiry is an hour away.

    Drives the SDK's own auth flow: the 401 reaches its authorization branch, where
    `_http_session`'s redirect handler raises `ReauthenticationRequired` inside the
    transport's ExceptionGroup.
    """

    def server(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/mcp":
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Bearer resource_metadata="https://mcp.test/.well-known/oauth-protected-resource/mcp"'
                },
            )
        if path.startswith("/.well-known/oauth-protected-resource"):
            return httpx.Response(200, json={"resource": URL, "authorization_servers": ["https://as.test"]})
        if path == "/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://as.test",
                    "authorization_endpoint": "https://as.test/authorize",
                    "token_endpoint": "https://as.test/token",
                    "response_types_supported": ["code"],
                },
            )
        return httpx.Response(404)

    real_factory = _bridge.create_mcp_http_client

    def factory(headers=None, auth=None, **kwargs):
        client = real_factory(headers=headers, auth=auth, **kwargs)
        client._transport = httpx.MockTransport(server)
        return client

    monkeypatch.setattr(_bridge, "create_mcp_http_client", factory)
    creds = tmp_path / "c.json"
    _seed(creds, _fresh("revoked"), client_info={"client_id": "cid", "redirect_uris": ["http://localhost:1/callback"]})

    assert asyncio.run(asyncio.wait_for(_bridge.check_login("acme", creds, url=URL, cred_backend="file"), 10)) is False


def test_a_session_that_fails_otherwise_is_not_a_reason_to_log_in(tmp_path):
    """A 502 from the origin says nothing against the credential."""
    creds = tmp_path / "c.json"
    _seed(creds, _fresh())
    request = httpx.Request("POST", URL)
    bad_gateway = httpx.HTTPStatusError(
        "502 Bad Gateway", request=request, response=httpx.Response(502, request=request)
    )
    with patch.object(_bridge, "_http_session", _failing_session(ExceptionGroup("tg", [bad_gateway]))):
        with pytest.raises(_bridge.LoginWontHelp, match="could not be checked: HTTPStatusError: 502 Bad Gateway"):
            _check(creds)


def test_an_interrupt_is_not_relabelled(tmp_path):
    creds = tmp_path / "c.json"
    _seed(creds, _fresh())
    with patch.object(_bridge, "_http_session", _failing_session(BaseExceptionGroup("tg", [KeyboardInterrupt()]))):
        with pytest.raises(BaseExceptionGroup):
            _check(creds)


# ── mcpgen login ─────────────────────────────────────────────────────────────


def _main(*argv: str, check, login=None) -> tuple[int, AsyncMock, AsyncMock]:
    check_mock = check if isinstance(check, AsyncMock) else AsyncMock(return_value=check)
    login_mock = login or AsyncMock()
    with patch.object(_bridge, "check_login", check_mock), patch.object(_bridge, "login", login_mock):
        code = cli.main(["login", "acme", *argv])
    return code, check_mock, login_mock


def test_cli_login_stops_when_the_stored_credential_works():
    code, check, login = _main(check=True)
    assert code == 0
    check.assert_awaited_once()
    login.assert_not_called()


def test_cli_login_logs_in_when_the_check_says_so():
    code, check, login = _main("--headless", check=False)
    assert code == 0
    login.assert_awaited_once()
    assert login.await_args.kwargs["headless"] is True


def test_cli_login_force_skips_the_check():
    code, check, login = _main("--force", check=True)
    assert code == 0
    check.assert_not_called()
    login.assert_awaited_once()


def test_cli_login_check_failure_points_at_force(capsys):
    down = AsyncMock(side_effect=_bridge.TokenRefreshUnavailable("token endpoint answered 503; retry later."))
    code, _, login = _main(check=down)
    assert code == 1
    login.assert_not_called()
    err = capsys.readouterr().err
    assert "503" in err
    assert "--force" in err
    assert "Traceback" not in err


def test_cli_login_failure_after_the_check_does_not_point_at_force(capsys):
    """Once the browser login ran, `--force` would only run it again."""
    failed = AsyncMock(side_effect=_bridge.PostLoginCheckFailed("token saved, but the origin answered 502"))
    code, _, _ = _main(check=False, login=failed)
    assert code == 1
    err = capsys.readouterr().err
    assert "502" in err
    assert "--force" not in err
