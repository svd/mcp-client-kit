# mcp-client-kit usage

> **Availability:** this doc describes the published flow (PyPI + marketplace). Not yet
> live — for now use [RUNNING_LOCALLY.md](RUNNING_LOCALLY.md).

---

## Prerequisites

- [uv](https://docs.astral.sh/uv/) — Claude Code users typically have it; otherwise
  `curl -LsSf https://astral.sh/uv/install.sh | sh`

---

## Path A — Plugin / skill (recommended)

The plugin bundles the `generate-mcp-wrappers` skill, which drives the engine for you.

The skill requires the `mcpgen` CLI on `PATH` and checks for it before running. Install
it separately (`uv tool install mcp-client-kit`, or `uv add mcp-client-kit` in a project);
the plugin does not bundle it. You can also invoke the CLI ad hoc without installing via
`uvx --from mcp-client-kit mcpgen …`, but the skill itself needs `mcpgen` resolvable on
`PATH`.

**Install the plugin:**

```
/plugin marketplace add svd/mcp-client-kit
```

Or via the `svd-agent-skills` aggregator if it's listed there.

**Invoke the skill** in any Claude Code session:

```
/mcp-client-kit:generate-mcp-wrappers
```

The skill:
1. Generates mechanical stubs (`mcpgen codegen`) for the target server — typed inputs,
   `Any` returns.
2. Probes chosen tools live (`mcpgen probe`) to capture actual response shapes.
3. Edits the shape-spec — the judgment pass over what the probes observed.
4. Regenerates wrappers, now with real return types.

Return types are never inferred from a tool's `inputSchema`; they come from steps 2–3.

Before the skill can reach your server, complete [§ Configure a server](#configure-a-server)
and [§ Authenticate](#authenticate).

For the full 7-step procedure see [§ The skill procedure](#the-skill-procedure).

---

## Path B — CLI only

Use `mcpgen` directly to generate wrappers or probe tools without the skill layer.

> The PyPI package is **`mcp-client-kit`**; the command it installs is **`mcpgen`**.

### One-off (no install)

```bash
uvx --from mcp-client-kit mcpgen codegen <server> --out <server>.py
uvx --from mcp-client-kit mcpgen probe <server> <tool> --args '{}' --emit-shape <server>.shapes.json
uvx --from mcp-client-kit mcpgen login <server>
```

### Persistent (on PATH)

```bash
uv tool install mcp-client-kit   # installs the mcpgen command on PATH
mcpgen codegen <server> --out <server>.py
```

### Project dependency

```bash
uv add mcp-client-kit            # or: pip install mcp-client-kit
```

### Command reference

| Command | Purpose | Key flags |
|---------|---------|-----------|
| `codegen <server>` | Emit wrappers (typed inputs; typed returns once `--shapes` is supplied), resource accessors, and an inventory manifest | `--out`, `--shapes <path>`, `--probe <tool>` / `--probe-args` / `--timeout <seconds>`, `--embed-schema`, `--manifest <path>`, `--no-manifest`, `--resources {all,templates,none}` |
| `check <server>` | Compare the live tool and resource inventory against a stored manifest | `--manifest <path>`, `--json`, `--update`, `--resources {all,templates,none}`, `--stdio` |
| `list <server>` | Tools as JSON `[{name, description}]` (add `--schema` for `inputSchema` per tool); discriminator advisory and resource-count hint on stderr. `--resources` prints `{"resources": [...], "resourceTemplates": [...]}` instead | `--schema`, `--resources` |
| `instructions <server>` | The instructions text the server sends in its initialize result, plain text on stdout | `--json`, `--stdio` |
| `probe <server> <tool>` | Live call(s) → shape skeleton; with `--resource`, reads a resource URI or template instead | `--args` (repeatable), `--emit-shape <path>` (writes `.parts/`), `--save-raw <path>`, `--resource`, `--timeout <seconds>` |
| `call <server> <tool>` | One live call, raw payload to disk — bootstrap ids / inspect output | `--out <path>` (required), `--args <json>`, `--timeout <seconds>` |
| `read <server> <uri>` | Read one resource, contents to disk — the resource twin of `call` | `--out <path>` (required), `--args <json>` (template variables) |
| `merge <server>` | Consolidate `.parts/` → `<server>.shapes.json`; emit gitignored `verify.json` | `--out <path>`, `--keep-parts`, `--no-scrub`, `--manifest <path>` |
| `login <server>` | Browser OAuth login, unless the stored credential still works | `--force`, `--headless` / `--no-headless`, `--callback-timeout <seconds>`, connection flags below |
| `migrate-creds` | Copy stored OAuth tokens between `file`/`keyring` backends | `--from`, `--to`, `--servers`, `--purge`, `--set-default`, `--creds <path>` |
| `discover` | List MCP servers configured in Claude Code | `--host <id>` (repeatable), `--json` |

Connection flags shared by `codegen`/`check`/`list`/`instructions`/`probe`/`call`/`read`/`login`: `--url`,
`--bearer`, `--config`, `--client-name`, `--cred-backend`, `--creds`, `--env`
(see [§ Authenticate](#authenticate)). `--stdio` is available on every command in that
list except `login`.

`discover` enumerates the MCP servers configured in **Claude Code**. Only Claude Code is
implemented today; `discovery.PROVIDERS` is the extension point where support for more
hosts gets added.

`--creds` is also accepted by the credential-management commands — `list-creds`,
`delete-creds`, `migrate-creds` — so a non-default store stays addressable from every
command that reads or writes it.

> **PII:** `call` and `read` write the raw, unscrubbed payload. Name the file
> `*.probe-raw.json` (gitignored) and never commit it.

**Tool-call timeout.** `probe` and `call` give each tool call `--timeout` seconds to answer
(default 60; `0` waits forever). A tool that waits for a human — an annotation, a
confirmation, a pick in the browser — never answers on its own. On expiry the command exits
`1` with `[probe] timeout: no answer within 60s (raise with --timeout)` (or `[call] timeout:
…`) and writes no part file or `--out` file. Only the `tools/call` request is bounded:
connecting, the `initialize` handshake and a `probe --resource` read are not. A timeout does
not cancel the tool on the server — no `notifications/cancelled` is sent — so a timed-out
call that mutates may still have taken effect: check before re-issuing it. `codegen --probe`
takes the same flag. In code, the same value is `call_timeout=` on `McpBridgeCaller`; its
default, `None`, leaves generated wrappers unbounded.

**A call error in code.** A JSON-RPC error from `tools/call` — an unknown tool, invalid
arguments, an expired `call_timeout` (code 408) — raises the SDK's `McpError` from a generated
wrapper, `McpBridgeCaller.call` and `call_tool_result`, one-shot or inside `connected()`, so
`except McpError` around a wrapper catches it. Auth and transport failures while the session
opens or closes still arrive as the transport raised them.

**Listing timeout.** `list`, `list --resources`, `codegen` and `check` give each page of
`tools/list`, `resources/list` and `resources/templates/list` 60 s to arrive. Past that the
command exits `1` with `[list] error: TimeoutError: MCP server sent no tools page within 60s`
(or `could not list resources: …` for a resource list). The bound is per page, so a long
listing that keeps answering runs to the end. It is not configurable.

**A tool that reports failure.** A tool can answer with a result flagged `isError` — MCP's way
of saying the tool ran and failed (a validation error, a missing entitlement), as opposed to a
JSON-RPC error. All three commands below print `[<command>] tool returned isError: <text>`,
where `<text>` is the first 300 characters of the result's text (text blocks and embedded
text resources), whitespace collapsed and credential-shaped members such as `access_token`
redacted, and exit `1`. `probe` records no shape for it and writes no part file, `--save-raw`
file or skeleton. With several `--args`, the first such variant ends the probe like any other
failure. `codegen --probe` writes no module or manifest. `call` still writes the error body to
`--out`, unredacted and formatted as a successful payload would be, as evidence; a result with
no content, or a body that the parse chain or JSON serialisation rejects, writes nothing and
prints `[call] note: body not written (<exception type>)`. Generated wrappers are unchanged:
`McpBridgeCaller.call` returns an `isError` result's parsed content like any other, and
`McpBridgeCaller.call_tool_result` returns the SDK's unparsed `CallToolResult`, `isError`
included.

**Server instructions.** A server can send instructions with its initialize result:
abbreviations, conventions, how to fill in arguments. An MCP client hands them to the model;
`instructions` prints them, so an agent calling a server through `mcpgen` can read them
before its first call. A server that sends no instructions prints nothing on stdout, a note
on stderr (`[instructions] <server> sends no instructions`) and exits `0`; a connection or
auth failure exits `1`, the same as `list`. `--json` prints `{server, name, version,
protocolVersion, instructions}`, with `instructions` `null` when the server sends none.

**Resources from the CLI.** `list --resources` prints each resource's `uri`, `name`,
`title`, `description`, `mimeType`, and `size`, and each template's `uriTemplate`, `name`,
`title`, `description`, and `mimeType`; other fields the server sends are dropped. Plain
`list` output is unchanged, but it also asks for the first page of each resource list
(bounded by a 10 s timeout) and, when the server has any, prints a stderr hint such as
`2 resource(s) and 1+ resource template(s) available` (`+` marks a list with more pages).

`read` writes one text content verbatim, one blob as raw bytes, and several contents as a
JSON array of the contents as the server sent them. A target containing `{` is a URI
template, expanded from `--args` (keyed by the template's variable names); `--args` on a
static URI, a missing required variable, or a server error exits `1` with a one-line
message.

`probe --resource` keys its part by the normalized URI, or by the template string for a
template target, and tags the entry with `kind`. Each `--args` is one read's template
variables. A blob's shape is `"bytes"`, and `--save-raw` base64-encodes it. See
[§ Reading resources](#reading-resources) for the accessors these entries type.

---

## Configure a server

Config resolves relative to your **current working directory**. Search order (first match wins):

1. `--config <path>` — explicit override
2. `$MCPGEN_SERVERS` env var — path to a JSON file
3. `~/.mcpgen/servers.json` — user-global fallback
4. `./.mcp.json` in cwd — Claude Code format

**Drop-in files.** After the main config (items 2–4), mcpgen reads every
`~/.mcpgen/servers.d/*.json`, in file-name order. Each file takes either format below and adds
the servers no earlier file names: the main config wins a name clash, then the drop-in whose
name sorts first, and every clash is reported on stderr with both files. A file that cannot be
read is skipped with a note. `--config <path>` reads that one file and no drop-ins. mcpgen
never writes into `servers.d`: a tool that ships a server catalog owns its own file there and
replaces it whole, leaving your main config untouched.

Copy the bundled template and edit:

```bash
cp <kit-root>/servers.example.json .mcp-servers.json
export MCPGEN_SERVERS=.mcp-servers.json
```

Both formats are accepted:

```jsonc
// Simple: name → URL
{ "myserver": "https://mcp.example.com/mcp/v1" }

// Claude Code format
{
  "mcpServers": {
    "myserver": {
      "type": "http",
      "url": "https://mcp.example.com/mcp/v1",
      "clientName": "my-app" 
    } 
  } 
}
```

### Supported transports

**stdio** and **Streamable HTTP** only.

SSE servers are surfaced by `mcpgen discover` but marked unsupported (`probeable: false`,
with an explanatory note). A config entry declaring `"type": "sse"` is refused up front
with an explicit error rather than failing obscurely part-way through a connection, so
`list` / `codegen` / `check` / `probe` / `call` all stop with a message naming SSE as the
cause.

Known limit: the refusal reads the declared `type` from your server config, so it only
fires for named config entries. A bare SSE URL passed as `<server>` or via `--url` carries
no declared type and will instead fail at the transport layer with the SDK's own error.
`--stdio` and `--url` assert a transport explicitly and skip the check by design; a
`--bearer` token does not, so a config-declared SSE entry is still refused with it.

---

## Authenticate

**OAuth (most servers):**

```bash
mcpgen login myserver   # opens browser; token stored at ~/.mcpgen/credentials.json
```

`login` checks the stored credential first, over the same session every other command opens.
A token near or past expiry is renewed through its refresh token, then `list_tools` confirms
the server accepts it. When that works, `login` prints `Already logged in (myserver); …` and
exits 0 without opening a browser. It starts the browser login when no token is stored or the
credential is dead (`ReauthenticationRequired`, below, including a `401` to a token that still
looks fresh). A check that fails any other way, such as `TokenRefreshUnavailable` or a `502`
from the server, ends with the error and exit 1. `--force` skips the check: it discards the
stored credential, registers the client again and logs in through the browser.

Re-run when you see `ReauthenticationRequired` — that is the one error a trip through the
browser fixes. mcpgen raises it when the credential is gone: either there is nothing
cached to refresh with (no refresh token, no client id, or credentials predating the
version that started caching the token endpoint), or the authorization server named it
dead — the refresh token (`invalid_grant`) or the client registration (`invalid_client`,
`unauthorized_client`, which a fresh login re-registers).

`TokenRefreshUnavailable` is everything else: the cached refresh token is untouched, so
the browser has nothing to replace. Its message says whether to retry or fix a
configuration.

The browser flow waits up to 300 seconds for the redirect. If you cancel on the consent
screen, many authorization servers just close the tab without redirecting back, so mcpgen
never hears anything — the wait then ends with `TimeoutError` instead of hanging. Your
existing credential is left untouched by an attempt that never got as far as a token.

Once the authorization server *has* issued a token, that token wins. If the login
completes and the check that follows it fails — a `502` from the origin, a `401` over
scope or audience, an MCP-level error on the first call — the new credential is kept
and `login` raises `PostLoginCheckFailed` instead of the raw error. Whatever the cause,
logging in again will not change it, so read the message before retrying.

Adjust the bound when the default doesn't fit — a hardware token or an approve-on-phone
step can outlast it, and a scripted login may want to fail sooner:

```bash
mcpgen login myserver --callback-timeout 900   # 15 minutes
mcpgen login myserver --callback-timeout 0     # wait forever (no bound)
```

Negative or non-numeric values are rejected outright. Headless logins ignore the flag —
the pasted-URL prompt is never bounded. In code, the same value is `callback_timeout=` on
`login()`, `ensure_login()`, and `ensure_login_all()`.

**No browser available (container, SSH, CI):**

```bash
mcpgen login myserver --headless
```

mcpgen prints the authorization URL instead of opening it, and waits:

```
Open this URL in your browser:

https://auth.example.com/authorize?response_type=code&client_id=…

After authorizing, paste the full callback URL here (http://localhost.../callback?code=...):
```

Authorize on any device, then copy the URL from the browser's address bar — the page
itself will fail to load, which is expected, nothing is listening on that address — and
paste it at the prompt.

Headless mode is auto-detected when neither `DISPLAY` nor `WAYLAND_DISPLAY` is set (macOS
and Windows are always treated as interactive). Set `MCPGEN_HEADLESS=1` or `0` to override
the detection; an explicit `--headless` / `--no-headless` overrides both.

**Login driven by your own web server (two steps, Python API):**

`login()` owns the whole round: it picks a `localhost` redirect URI and waits for the
browser in the same coroutine. When the redirect has to land on a server you run —
`https://<host>/_auth/callback`, possibly on a host the user's browser does not share, for
several users — split the round in two:

```python
from mcpgen import begin_login, complete_login

# Request 1: start the login and send the browser to the authorization server.
pending = await begin_login(
    "myserver",
    redirect_uri="https://staffing.example/_auth/callback",
    creds_path=user_creds_path,          # whose store the token goes to
)
return redirect(pending.authorization_url)

# Request 2 (any process): the authorization server redirected back here.
result = await complete_login("myserver", str(request.url), creds_path=user_creds_path, verify=True)
result.tools_count   # list_tools() ran over the new credential
```

`begin_login` runs discovery and client registration and nothing else: no browser, no
listener, no stdin. `redirect_uri` is an absolute `https` URL, or `http` on a loopback host
(`localhost`, `127.0.0.0/8`, `::1`), host, port and path included; any other scheme or host
raises `ValueError` before any request (RFC 6749 §3.1.2.1, RFC 8252 §7.3). What
the code exchange needs — the PKCE verifier, the client registration and the discovered
metadata — goes into the credential store, under the server entry's `pending_login` key.
The returned `PendingLogin` holds public values only: `server_name`, `redirect_uri`,
`authorization_url`, `state`, `expires_at` and the `expired` property. `ttl=` sets the
seconds until `expires_at` (default 300, positive and finite).

On the `keyring` backend, the two-step calls never fall back to the plaintext file: a write
the OS keychain refuses raises, and nothing is written anywhere. For `begin_login` that is
`RuntimeError`, with no pending login stored.

`complete_login` takes the server name and the callback URL, with the `creds_path` and
`cred_backend` given to `begin_login`. It checks `state`, exchanges the code and writes the
same credential entry `login()` writes (client registration, tokens, token endpoint), under
the same store lock, so every other mcpgen call reads it as usual. The two calls may run in
different processes; the store carries everything between them.

One pending login per server, used once. A second `begin_login` for the server replaces the
first, whose `state` then stops being accepted. `complete_login` removes the pending login
in the same locked write that matches the callback's `state`, before the exchange, so a
replayed callback, or a second concurrent one with the same `state`, raises
`LoginStateMismatch` and never reaches the token endpoint. That holds while the store lock
can be taken; where mcpgen runs without one (an NFS mount that refuses locks, the Windows
lock timeout), two concurrent callbacks can both get through. A callback with a different
or missing `state` leaves the pending login in place, so a stray or forged redirect cannot
cancel the real one. An expired pending login stays in the store until the next
`begin_login` for that server, a `complete_login` whose `state` matches it,
`cancel_login`, or `delete-creds`.

```python
async def cancel_login(server_name, *, creds_path=DEFAULT_CREDS_PATH, cred_backend=None) -> bool
```

`cancel_login` drops the server's pending login, for a user who abandons the round or an
operator clearing stale ones, and returns whether there was one; a callback for it then
raises `LoginStateMismatch`. The server's tokens and client registration stay as they
are. An entry that held only the pending login is removed, and a store left with no entry
is cleared, as `delete-creds` does. A pending login `complete_login` could not use is
removed too and counts as one. When the OS keychain refuses the write, `cancel_login`
raises `RuntimeError` and the pending login stays in the keyring. A store that does not
parse also raises `RuntimeError` and is left where it is; `complete_login` does the same
with `LoginNotCompleted`. Neither moves it aside the way `mcpgen login` does, because
neither writes a fresh entry in its place.

The previous credential for the server stays in place until `complete_login` has a token
in hand: `begin_login` leaves the entry's tokens alone, so the credential keeps working and
refreshing meanwhile. Several logins can be open at once: different users with their own
`creds_path`, or several servers for one user. When one callback URL serves several
servers, keep the `state` of each `PendingLogin` and route the callback by it;
`callback_state(url)` reads it from the redirect:

```python
from mcpgen import callback_state

server_for[pending.state] = "myserver"                  # at begin
...
server = server_for.pop(callback_state(str(request.url)))
result = await complete_login(server, str(request.url), creds_path=user_creds_path)
```

| Raised by `complete_login` | When | Pending login | Previous credential |
|---|---|---|---|
| `LoginStateMismatch` | no pending login for the server, or the callback's `state` is missing or another login's | kept | kept |
| `AuthorizationDenied` | the callback carries `error=` and no `state` | kept | kept |
| `LoginNotCompleted` | the store does not parse, or the OS keychain refused the write that takes the pending login | kept | kept |
| `PendingLoginExpired` | past `expires_at` (`ttl=` on `begin_login`, default 300 s) | removed | kept |
| `LoginStateMismatch` | the callback's RFC 9207 `iss` names an issuer other than the one the login started against | removed | kept |
| `AuthorizationDenied` | the callback carries `error=` with the matching `state` (`.error`, `.error_description`), e.g. `access_denied` | removed | kept |
| `LoginNotCompleted` | the callback carries neither a code nor an error | removed | kept |
| `CodeExchangeRejected` | the token endpoint refused the code (`.status_code`, `.error`, `.error_description`) | removed | kept |
| `LoginNotCompleted` | the OS keychain refused to save the new credential | removed | kept |
| `PostLoginCheckFailed` | `verify=True` and `list_tools()` failed after the token was saved | removed | replaced |

All but `PostLoginCheckFailed` share the base `LoginNotCompleted`. After a "removed" row,
another `begin_login` is the way forward; after a "kept" row, the real callback can still
complete the pending login. `AuthorizationDenied` is also a `ValueError`, the type `login()`
raises for a denied authorization. A removed pending login is used up: retrying the same
callback raises `LoginStateMismatch`.

A stored public-client registration whose `redirect_uris` contains the requested URI is
reused, so repeated logins through one callback do not register a new client each time.
That includes the registration a pending login holds, so a second `begin_login()` before
the first completes reuses the client the first registered. A different URI registers
anew, and so do an authorization server that has moved since the registration and a
registration past its `client_secret_expires_at`. Pass
`reuse_registration=False` to always register.

*Pre-registered client.* Some authorization servers refuse Dynamic Client Registration
for a redirect URI that is not a loopback address. Register a client with the server's
operator and pass it, or set it per server in config:

```python
from mcpgen import StaticClient

pending = await begin_login(
    "myserver",
    redirect_uri="https://staffing.example/_auth/callback",
    client=StaticClient(
        client_id="staffing-viewer",
        client_secret=os.environ["MYSERVER_CLIENT_SECRET"],   # omit for a public client
        redirect_uris=("https://staffing.example/_auth/callback",),
    ),
)
```

```jsonc
{
  "mcpServers": {
    "myserver": {
      "type": "http",
      "url": "https://mcp.example.com/mcp",
      "oauthClient": {
        "clientId": "staffing-viewer",
        "clientSecret": "${MYSERVER_CLIENT_SECRET}",
        "redirectUris": ["https://staffing.example/_auth/callback"]
      }
    }
  }
}
```

`begin_login` then skips registration. A `redirect_uri` outside the client's
`redirectUris` is refused before any request goes out; leave `redirectUris` empty to skip
that check. `redirectUris` must be a list of strings: any other value raises `ValueError`
when `begin_login` uses the block. The URI is sent in the spelling it was registered with, so
`https://staffing.example` and `https://staffing.example/` match each other and the
authorization server sees the registered string. Set `issuer` (config `"issuer"`) to the
client's authorization server and `begin_login` refuses a server whose discovered issuer
differs, rather than send the secret there. The `oauthClient` block is not applied when
`url=` overrides the configured URL. String values expand `${VAR}` from the environment;
a bare `$VAR` or `%VAR%` stays as written, so a secret may contain `$`. An unset `${VAR}`
in `clientId` or `clientSecret` raises `ValueError` naming the variable. The client authenticates to the token endpoint with `client_secret_post` when
it has a secret and as a public client (`none`) when it has none; `tokenEndpointAuthMethod`
sets either explicitly. `client_secret_basic` is refused, because token refresh sends the
secret in the request body. The secret is saved in the credential entry, as for any
registration, so refresh can use it. `repr()` of a `StaticClient` omits it. `login()` does
not read `oauthClient`; it always registers for its own `localhost` redirect.

*Secrets.* The PKCE `code_verifier` and, for a confidential client, its `client_secret`
stay in the credential store — the hardened file or the OS keychain, wherever the tokens
live — and `PendingLogin` carries neither, so the caller holds nothing secret between the
two requests. mcpgen never logs or quotes the callback URL, which carries the authorization
code; the authorization URL is safe to log.

**Checking a credential without ever logging in (background jobs):**

```python
from mcpgen import ReauthenticationRequired, ensure_login

try:
    await ensure_login("myserver", interactive=False)
except ReauthenticationRequired:
    ...  # tell the user to log in; nothing was opened
```

`interactive=False` runs the same check and silent refresh as a call does — a live token
passes, an expiring one is renewed against the authorization server — and raises
`ReauthenticationRequired` wherever `ensure_login` would otherwise open a login: no token
cached, nothing to refresh with, or a refresh token the server reports dead.
`TokenRefreshUnavailable` propagates as usual. `ensure_login_all` takes the same flag.
Unlike reading `list_creds()`, this asks the authorization server, so a dead refresh token
is caught once the access token is due for renewal.

When a call over a dead credential raises `ReauthenticationRequired` from inside the MCP
SDK's auth flow, the SDK's `mcp.client.auth.oauth2` logger would record it as "OAuth flow
error" with a traceback. mcpgen filters that one record out (it installs a filter on that
logger at import); every other record on it, including real OAuth flow errors, still
passes.

**PAT / Bearer token:**

```bash
export MYSERVER_TOKEN="pat_..."
mcpgen codegen myserver --bearer "$MYSERVER_TOKEN" --out myserver.py
```

Never pass a literal token on the command line; always read from an env var.

**Local stdio server (no auth):**

```bash
mcpgen codegen myserver --stdio "python path/to/server.py" --out myserver.py
```

**Credential storage backend:**

OAuth tokens are stored via one of three backends, selected (highest priority first)
by `--cred-backend`, then `$MCPGEN_CRED_BACKEND`, then `~/.mcpgen/config.json`
(`{"cred_backend": "..."}`), defaulting to `file`.

| Backend | Storage |
|---------|---------|
| `file` | `~/.mcpgen/credentials.json` (chmod 0600) — works everywhere **(default)** |
| `keyring` | OS native keystore (Keychain / Credential Locker / Secret Service); falls back to `file` with a warning if the keystore is unavailable |
| `auto` | Try `keyring`; if keystore is unavailable fall back to `file` silently — no warning |

```bash
mcpgen login myserver --cred-backend keyring
```

**Credential file location:** `--creds PATH` moves the `file` backend off
`~/.mcpgen/credentials.json` — useful to keep one project's tokens out of the shared
store, or to run two identities side by side. Pass the same path to every command
that touches those tokens; a login written to one file is invisible to a call reading
another:

```bash
mcpgen login myserver --creds ./.mcp-creds.json
mcpgen call myserver whoami --creds ./.mcp-creds.json --out out.json
mcpgen list-creds --creds ./.mcp-creds.json
```

The flag has no effect with `--bearer` or `--stdio`, which store no credentials. In
code the same value is `creds_path=` on `login()`, `ensure_login()`,
`ensure_login_all()`, `session()`, and `McpBridgeCaller(...)`; `mcpgen.DEFAULT_CREDS_PATH`
is exported as the default.

**Validate keyring storage** — confirm the token landed in the OS keystore, not the
fallback file (service `mcpgen`, username `credentials`):

```bash
python3 -c "import keyring; print(keyring.get_password('mcpgen', 'credentials'))"
```

If this prints JSON, the keyring backend succeeded.
If it prints `None` (or errors), the fallback file was used instead — check for a
`[mcpgen] keyring unusable` warning in the `mcpgen login` output.

> **macOS note:** `security find-generic-password -w` prints raw binary, not JSON —
> use the Python command above instead.

**Set keyring as the permanent default** — so every `mcpgen` invocation uses it
without `--cred-backend`:

```bash
# Option A: config file (persists across shells)
echo '{"cred_backend": "keyring"}' > ~/.mcpgen/config.json

# Option B: env var (add to your shell profile, e.g. ~/.zshrc)
export MCPGEN_CRED_BACKEND=keyring
```

Priority order (highest first): `--cred-backend` flag → `$MCPGEN_CRED_BACKEND` →
`~/.mcpgen/config.json` → default (`file`).

**Migrate credentials between backends** — use `migrate-creds` to move stored OAuth tokens
from one backend to the other. Both `--from` and `--to` are required and must differ.

```bash
# Move all tokens from file → keyring and set keyring as the new default
mcpgen migrate-creds --from file --to keyring --set-default

# Migrate only selected servers (comma-separated)
mcpgen migrate-creds --from file --to keyring --servers myserver,otherserver

# Move and remove from source after a verified copy
mcpgen migrate-creds --from keyring --to file --purge
```

Behaviour:
- Reads the source backend, writes into the target backend, then **re-reads the target to verify** every migrated key landed (raises `RuntimeError` if any are missing).
- On collision (server already exists in target), **source wins** — the target entry is overwritten.
- `--servers A,B,C` filters to those names; any name not found in the source raises an error immediately (before writing).
- `--purge` deletes only the migrated keys from the source after a successful verified write; non-migrated keys are untouched.
- `--set-default` writes `{"cred_backend": "<to>"}` into `~/.mcpgen/config.json`, so every subsequent `mcpgen` invocation uses the new backend without a flag or env var (equivalent to the manual config edit above, but in one step).
- Empty source (no tokens stored) is a no-op; exits cleanly with `migrated: 0`.

---

## The skill procedure

Seven steps from invocation to typed wrappers:

| Step | What it does |
|------|-------------|
| 1. Mechanical stubs | `mcpgen codegen <server> --out <server>.py` — all tools, returns `Any` |
| 2. Curate | Pick tools whose payloads you want typed (not all of them) |
| 3. Probe → skeleton | `mcpgen probe <server> <tool> --args '...' --emit-shape <server>.shapes.json` — writes a per-tool part under `<server>.shapes.json.parts/` (parallel-safe; many probes can run at once). Resources: `mcpgen probe <server> '<uri-or-template>' --resource [--args '...'] --emit-shape …` |
| 4. Merge | `mcpgen merge <server> --out <server>.shapes.json` — consolidate the `.parts/` into the committed shape-spec, preserving hand-edits for un-probed tools. Also emits a gitignored `<server>.verify.json` sidecar holding pre-scrub `probed_args` for roundtrip verification. Re-run after partial re-probes. |
| 5. Edit shape-spec | Set `unwrap`, `return_model`, `fields`, `input_overrides` — the judgment pass. For tools that return different shapes per input value, use `discriminator` + `variants` instead of a flat `return_model` — see [§ Polymorphic tools](#polymorphic-tools-discriminated-shaping). |
| 6. Regenerate | `mcpgen codegen <server> --out <server>.py --shapes <server>.shapes.json` |
| 7. Verify | `ast.parse` the module; confirm return types |

Optional step 8: generate a runnable smoke-test — see [§ Smoke-test runner](#smoke-test-runner).

Shape-spec keys (per tool): `unwrap` (envelope key path), `return_model` (TypedDict
name, or `null` for `Any`), `fields` (top-level scalar fields), `return_container`
(e.g. `"list"` when the unwrapped value is a list), `input_overrides` (fix schema-lie
types), `discriminator` + `variants` (polymorphic tools), and `source` (`"live"` vs
`"fixture"`). JSON/TS type tokens (`any`, `null`, `integer`) are normalized to Python
(`Any`, `None`, `int`) at load. A resource entry is keyed by its normalized URI or template
string, carries `"kind": "resource"` or `"resource_template"`, takes the same keys except
`discriminator` / `variants`, and keys `input_overrides` by the template's raw variable
names.

Multi-probe: repeat `--args` for each sample input; shapes are deep-merged (keys unioned,
type conflicts widened). Use when fields are nullable or a tool has multiple response shapes.

**Security:** `probe` records live call arguments verbatim in the shape parts. Before
committing, scrub `probed_args` in `<server>.shapes.json` — replace real ids/names/PII with
placeholders like `"<example-id>"`. Real values survive deletion via git history. The
`verify.json` sidecar keeps the unscrubbed args but is gitignored — never commit it.

Once generated, see [§ Using the generated wrappers](#using-the-generated-wrappers) to call them.

---

## Using the generated wrappers

Generated functions are `async`, take `caller` as the first positional argument, and
require all tool arguments as **keyword arguments**.

```python
async def get_me(caller: McpCaller) -> GitHubUser: ...
async def list_issues(caller: McpCaller, *, owner: str, repo: str) -> list[IssueSummary]: ...
```

Construct a `McpBridgeCaller` — the concrete caller that handles auth and transport —
and pass it when calling any generated function.

**Bearer / PAT example** (e.g. GitHub MCP at `https://api.githubcopilot.com/mcp/`):

```python
import asyncio
import os
from mcpgen import McpBridgeCaller
import github  # generated: mcpgen codegen github --out github.py --bearer "$GITHUB_TOKEN"

async def main():
    # caller carries auth/transport; the wrapper module stays backend-agnostic.
    caller = McpBridgeCaller(
        url="https://api.githubcopilot.com/mcp/",
        bearer=os.environ["GITHUB_TOKEN"],  # GitHub PAT
    )
    me = await github.get_me(caller)
    issues = await github.list_issues(caller, owner="octocat", repo="hello-world")
    print(me, issues)

asyncio.run(main())
```

**OAuth example** (automated login + automated token refresh):

```python
import asyncio
from mcpgen import McpBridgeCaller, ensure_login
import myserver  # generated: mcpgen codegen myserver --out myserver.py

SERVER = "myserver"
URL = "https://mcp.example.com/mcp/v1"

async def main():
    # Refresh-or-login: silent when a valid/refreshable token is cached;
    # opens the browser once only when login is actually required.
    await ensure_login(SERVER, url=URL)

    caller = McpBridgeCaller(url=URL)   # OAuth; no bearer token
    user = await myserver.whoami(caller)
    print(user)

asyncio.run(main())
```

How it works:

- **Token refresh is automatic** — every `.call()` runs a pre-flight refresh, so a
  near-expired access token is renewed silently from the stored refresh token with
  no browser interaction. `ensure_login` runs that same refresh before your first
  call and opens the browser only as a last resort.
- **`ensure_login` is idempotent** — safe to call before every run. When already
  authenticated it returns immediately. When the refresh token itself is expired (or
  absent), it falls back to a full browser login — the in-code equivalent of
  `mcpgen login <server>`. Credentials are persisted at
  `~/.mcpgen/credentials.json`.
- **A login that does not take is reported, not repeated.** After `login()` returns,
  `ensure_login` checks that the store actually holds a new, usable credential. If it
  holds nothing new — a backend that took the write without persisting it, or an entry
  another process cleared — or if the token cannot survive the 120s freshness margin every
  other read applies, it raises `LoginWontHelp` instead of letting the next call prompt
  again. A lifetime at or under that margin is always reported — the token is absent from
  the instant it is written, and accepting it risks renewing into another one just like it;
  a longer one that the post-login check merely spent is reported only when the entry has
  no refresh token, `client_id` and `token_endpoint` to renew with —
  otherwise the next call's pre-flight refresh handles it silently. Repeating an OAuth round
  that already succeeded cannot fix either. A login that *raises* is untouched, so the
  retry a cancelled consent screen or callback timeout invites still works, and a normal
  expiry later on still logs in normally. `mcpgen login` and a direct `login()` call do
  not run this check. On the `keyring` backend it also names the one split-store case
  worth telling apart: a keychain `login()`'s own instance could not use — a write its ACL
  denied, or a read that failed there and not here — makes it fall back to the file, so the
  new token lands somewhere keyring-backend reads never look. The message points at the file and at the two real fixes — repair the keychain
  item's access control, or read from the file with `--cred-backend file` /
  `MCPGEN_CRED_BACKEND=file`, which picks up the token already sitting there. Not
  `migrate-creds`: it merges source over target, so copying the keychain onto the file
  would overwrite the fresh token with the stale one.
- **Several servers at once** — `await ensure_login_all(["a", "b"])` runs the same
  refresh-or-login for each name in turn. Sequential on purpose: parallel logins would
  open several browser tabs at once and race for stdin in headless mode. Both functions
  accept `headless=True`/`False` to force the paste-the-URL or browser flow explicitly.
- **Lower-level alternative** — skip `ensure_login` and catch
  `ReauthenticationRequired` from the first failing `.call()`, then call
  `login(SERVER, url=URL)` and retry. Catch that type and no wider: `.call()` runs the
  pre-flight refresh, so it can also raise `TokenRefreshUnavailable`, where another login
  is not the fix. Let it propagate, or handle it as the next bullet describes.
  `ReauthenticationRequired`, `LoginWontHelp`, `PostLoginCheckFailed`,
  `TokenRefreshUnavailable` and `login` are all exported from `mcpgen`.
- **Batch callers** — catch `LoginWontHelp` separately from `ReauthenticationRequired`.
  It is the base class for every auth failure another browser round cannot fix, so one
  `except` covers them all: `PostLoginCheckFailed` (the token was issued and cached but
  the check after it failed) and `TokenRefreshUnavailable` (the cached grant was not
  renewed, and not because the credential died). Abort the batch there instead of
  re-prompting once per item. Catch a subclass only when the difference matters.

`McpBridgeCaller` kwargs mirror the CLI connection flags — `url=`, `bearer=` (PAT),
`cmd=` (stdio), `config_path=`, `client_name=`. One instance is reusable across
multiple calls and multiple servers (the `SERVER` constant is baked into each
generated module, not into the caller).

For typing your own caller (e.g. in tests), implement `McpCaller`:

```python
from mcpgen import McpCaller
from typing import Any

class FakeCaller:
    async def call(self, server: str, tool: str, arguments: dict) -> Any:
        return {"login": "octocat"}
```

### Reading resources

When the server exposes MCP resources, `codegen` emits one accessor per static resource and
per resource template, after the tool wrappers:

```python
async def read_risk_dictionary(caller: McpResourceReader) -> Any:
    """Risk categories and levels

    Resource: risk://dictionary
    MIME type: application/json
    """

async def read_dimension_by_unit_type(caller: McpResourceReader, *, unitType: str) -> list[Dimension]:
    """Dimensions for one unit type

    Resource template: dimension://by-unit-type/{unitType}
    MIME type: application/json
    """
```

- **Names come from the URI**, not the server's `name` field: `read_`, then the URI with
  template expressions dropped, every run of other characters collapsed to `_`, and
  leading/trailing `_` trimmed. A name already taken by a tool or an earlier accessor gets a
  `_2`, `_3`, … suffix. The docstring's `Resource:` / `Resource template:` line names the
  URI either way.
- **Template variables are keyword-only `str` arguments**, retyped by `input_overrides`.
  Variables in a `{?…}` or `{&…}` expression are optional (`str | None = None`) and omitted
  from the URI when `None`. The accessor expands the template itself (RFC 6570, levels 1–4),
  so `unitType="Delivery Unit"` reads `dimension://by-unit-type/Delivery%20Unit`.
- **Return values** are decoded the way tool results are. A text content declared as JSON
  (`application/json`, any `+json` type), as `text/plain`, or with no `mimeType` is parsed as
  JSON, else as a Python literal (`ast.literal_eval`), else returned as the `str`; text of any
  other declared type (`text/markdown`, `text/csv`, XML, YAML) is returned as the `str`; a blob content
  comes back as decoded `bytes`; several contents come back as a list in server order; no
  contents raise `ValueError`. Without a shape entry the accessor returns `Any`; a probed and
  shaped entry types it exactly as for a tool (`unwrap`, `return_model`, `return_container`).
- **A read error raises the SDK's `McpError`** — an unknown URI, for example — not an
  exception group.

`McpBridgeCaller` implements both Protocols, so one caller serves tools and resources, one-shot
or inside `connected()`:

```python
caller = McpBridgeCaller(config_path=CONFIG_PATH)
async with caller.connected():
    risks = await dc.read_risk_dictionary(caller)
    dims = await dc.read_dimension_by_unit_type(caller, unitType="PROJECT")
```

A custom caller that implements only `McpCaller` keeps working with every module that has no
resource accessors. For a module that has them, add `read_resource` to your fake caller:

```python
from typing import Any

class FakeCaller:
    async def call(self, server: str, tool: str, arguments: dict) -> Any:
        return {"login": "octocat"}

    async def read_resource(self, server: str, uri: str) -> Any:
        return {"levels": ["low", "high"]}
```

`codegen --resources` chooses what gets an accessor:

| Value | Accessors | Manifest tracks |
|---|---|---|
| `all` *(default)* | every static resource and template | both |
| `templates` | templates only; static resources are not even listed | templates |
| `none` | none — a tools-only module | neither |

A scope other than `all` is also recorded in the manifest, so `mcpgen check` lists the same
resources without a flag. `codegen` does not read it back: pass the same `--resources` when
you regenerate.

Above 50 static resources `codegen` warns: a server that lists its data as resources gets an
accessor per record, and `--resources templates` or `none` is usually what you want. A shapes
entry that matches no listed resource or template, or has an unknown `kind`, is not applied and
`codegen` warns. A failed resource listing exits `1` with a hint to retry with
`--resources none`.

---

## Reusing one connection for a series of calls

By default each wrapper call opens and closes its own MCP session. For a run that
makes several calls, wrap them in a connection block:

```python
from mcpgen import McpBridgeCaller
import demo

caller = McpBridgeCaller(cmd="python server.py")

async with caller.connected():
    greeting = await demo.greet(caller, name="Grace")
    total = await demo.add(caller, a=1, b=2)
```

Inside the block, all calls to one server share a single initialized session: one
`initialize()`, one stdio subprocess, one OAuth pre-flight refresh. Outside the
block, `call()` is unchanged — a session per invocation — so existing code keeps
working with no edits.

Details:

- **Per-server.** A block holds one session per distinct server name, opened on
  first use and closed on exit.
- **Concurrency.** Calls inside a block may run concurrently; `asyncio.gather()`
  over wrappers works. Only session creation is serialized, so two concurrent
  first-calls cannot start two subprocesses.
- **Cleanup.** Sessions close when the block exits, including when the body raises.
- **Not re-entrant.** Nesting `connected()` on the same caller raises `RuntimeError`.
- **Generated wrappers are unaffected.** They depend only on the `McpCaller` and
  `McpResourceReader` protocols and neither know nor care whether a block is active.
- **Resources share the session.** A resource accessor called inside the block reads
  over the same session as the tool calls around it.

---

## Smoke-test runner

A second skill, `generate-mcp-runner`, authors a standalone `<server>/run.py` that
imports the generated wrappers and exercises them — a quick way to confirm the
wrappers actually work end-to-end.

Invoke it after the wrapper skill (optional step 8) with a phrase like
`generate runner for <server>`. It consumes the wrapper module (`<server>.py`),
`<server>.shapes.json`, and the `verify.json` sidecar (for real pre-scrub args), then:

- calls each **read-only** tool once (one call per discriminator variant), in a
  sensible workflow order (identity → metadata → discovery → detail → search);
- calls each **resource accessor** once, template variables from `verify.json`, placing an
  accessor before any tool whose description says to read that resource first;
- **skips mutating tools** by default (opt in via an explicit instruction);
- picks args from `verify.json` → scrubbed `probed_args` → schema-minimal synthetic;
- selects a connection skeleton matching the transport + auth (stdio / http public /
  bearer / oauth);
- **never auto-runs** — it only emits and statically validates (`ast.parse` +
  `py_compile`); run it yourself when ready:
  ```bash
  uv run <server>/run.py
  ```

---

## Drift detection (`mcpgen check`)

A generated wrapper is a snapshot of a remote contract you do not control. `check` tells
you when that contract has moved.

### The manifest

Every `mcpgen codegen` run that writes a module also writes an **inventory manifest**
beside it, derived from the `--out` stem:

```bash
mcpgen codegen demo --stdio 'python server.py' --out gen/demo.py
# writes gen/demo.py  and  gen/demo.mcpgen.json
```

| Flag | Effect |
|------|--------|
| *(none)* | Write `<out-stem>.mcpgen.json` next to `--out` |
| `--manifest PATH` | Write it to `PATH` instead |
| `--no-manifest` | Do not write one |
| `--resources {all,templates,none}` | Which resource sections it tracks — the same scope that picks the accessors. `templates` and `none` are recorded as `resource_scope` |

Stdout mode (no `--out`) writes no manifest.

The file holds `format_version`, `server`, and `tools` (each tool's `description`,
`inputSchema`, and `annotations`), plus up to two resource sections: `resources`, keyed by
normalized URI, and `resource_templates`, keyed by template string, each entry holding
`name`, `description`, and `mimeType`. A section is written only when `codegen` collected
it: absent means untracked, and `{}` means tracked with nothing listed. A top-level
`resource_scope` (`"templates"` or `"none"`) records a `--resources` narrower than `all`; it
is absent for `all`. `format_version` is `1`; mcpgen versions before 0.11.0 ignore the extra
keys. There is **no timestamp and no generator version**, so the manifest is a pure function
of the inventory and the scope: regenerating against an unchanged server produces a
byte-identical file and never dirties a git diff.
Object keys are sorted and set-like schema arrays (`required`, `enum`) are normalized, so a
server that merely re-orders them does not read as a change. It contains no credentials —
commit it alongside the generated module.

### Checking

```bash
mcpgen check <server> [--manifest PATH] [--json] [--update] [--resources SCOPE] [--stdio CMD] <connection flags>
```

| Flag | Meaning |
|------|---------|
| `--manifest PATH` | Manifest to compare against (default: `<server>.mcpgen.json`) |
| `--json` | Emit a structured report on stdout instead of human text |
| `--update` | Accept the live inventory: rewrite the manifest and exit 0 |
| `--resources {all,templates,none}` | Resources to list and compare (default: the scope the stored manifest records, else what it tracks — see [§ Resources in the manifest](#resources-in-the-manifest)) |
| `--stdio CMD` | stdio transport, e.g. `'python server.py'` |

Plus the same connection flags as `codegen`: `--url`, `--bearer`, `--client-name`,
`--config`, `--creds`, `--cred-backend`, `--env`.

### Exit codes

| Exit | Meaning |
|------|---------|
| `0` | No drift. Description-only changes, resource `name` changes, and untracked live resources print as **advisories** and do not affect the exit code. |
| `1` | Drift: a tool was added, removed, or its `inputSchema` or `annotations` changed; or a resource or resource template was added, removed, or changed its `mimeType`. |
| `2` | Operational error: manifest missing (without `--update`) or unreadable, unknown `format_version`, transport failure, auth failure, bad config, a failed resource listing (except the untracked-manifest preview). |

`2` is never drift. A dead CI runner or an expired token can therefore never be misread as
a changed tool contract — the two failure modes stay distinguishable in a pipeline.

```yaml
- name: Check MCP tool drift
  run: mcpgen check demo --config .mcp.json --manifest gen/demo.mcpgen.json --json
```

Resource drift prints as `ADDED     demo resource demo://status`,
`REMOVED   demo resource template demo://records/{record_id}`, or
`CHANGED   demo resource demo://config: mimeType changed: …`. With `--json`, a `resources`
block (`compared`, `untracked`, `added`, `removed`, `changed`, `advisory`, and `error` on a
failed listing) appears only when resources were compared, are untracked, or failed to
list; otherwise the report has no `resources` key. A top-level `resource_scope` names the
scope `check` listed with when it is not `all`.

### Resources in the manifest

`check` compares the resource sections the stored manifest tracks, and lists the live
resources in the scope the manifest records or, failing that, the one its sections imply:

| Stored manifest | Default scope |
|---|---|
| `resource_scope: "none"` (from `codegen --resources none`) | `none` — no resource request is sent |
| `resource_scope: "templates"` (from `codegen --resources templates`) | `templates` — static resources are not listed |
| no `resource_scope`, only `resource_templates` | `templates` |
| no `resource_scope`, `resources` or both sections | `all` |
| no `resource_scope` and neither section (from before 0.11.0) | `all`, as a first-page preview — see below |

`--resources` overrides the default. With `--update`, an explicit `--resources` is recorded:
`templates` or `none` writes `resource_scope` and drops the sections outside it (`templates`
drops `resources`, `none` drops both), and `all` removes the key. Without the flag a recorded
scope is kept, and an inferred one is never written. A `resource_scope` other than `all`,
`templates` or `none` exits `2`, whatever the flags: fix or remove the key by hand, or
regenerate the manifest with `codegen`.

`codegen` never writes a section outside its scope. In a hand-edited manifest that does, such
as a `resources` section beside `resource_scope: "templates"`, the section is neither listed
nor compared, and `--update` without `--resources` keeps it as stored.

**Untracked manifests.** With no resource section, no recorded scope, no `--resources`, and
no `--update`, `check` reads only the first page of each resource list (10 s timeout), to
decide on one advisory: *live resources are not tracked by the stored manifest; re-run with
`--update` to track them, or with `--resources none --update` to stop listing them*. It exits
`0`. A failed or timed-out listing there is an advisory too, still exit `0`: with nothing
stored, nothing would be compared. Anywhere else — a tracked manifest, a recorded scope, an
explicit `--resources`, or `--update` — the listing is complete and strict, and a failure
exits `2`.

The same advisory names `--resources templates --update` instead when resource templates are
tracked and only static resources are not (after an explicit `--resources all`), since that
scope keeps the templates.

**`--resources none` manifests.** A manifest from `codegen --resources none` records
`"resource_scope": "none"`, so `check` sends no resource request and prints no advisory, and
`--update` keeps it tools-only. To start tracking resources, regenerate with `codegen` (whose
default is `all`) or run `check --resources all --update`, which writes both sections and
removes the key. A manifest from before 0.11.0 records no scope; `check --resources none
--update` records the opt-out for it.

### Accepting a change

`check` never rewrites the manifest on its own — not when it finds drift, not silently.
Ask for it:

```bash
mcpgen check demo --stdio 'python server.py' --manifest gen/demo.mcpgen.json --update
```

`--update` writes the live inventory and exits `0`. It also bootstraps a manifest for an
existing wrapper that predates one. On an operational error (exit `2`) it writes nothing.
It writes the resource sections it listed. A stored section the scope did not list is kept
as stored, unless an explicit `--resources` leaves it out: then it is dropped along with the
recorded scope change (see [§ Resources in the manifest](#resources-in-the-manifest)). The
closing line says what changed beyond the accepted drift: `now tracking resources and
resource templates`, `recorded resource_scope templates`, `removed resource_scope`, or
`stopped tracking resources`.
After an `--update`, regenerate the wrapper if the change affects tools you call or
resources you read.

### What `check` does not touch

- It **never calls a tool and never reads a resource** — `tools/list` and the resource
  lists only, no probing, no side effects on the server.
- It **never reads or writes** `<server>.shapes.json`. Your shape-spec and its hand-edits
  are untouched.

---

## Polymorphic tools (discriminated shaping)

Some tools return **different payload shapes** depending on an input argument
(e.g. `entityType=1` → `Person`, `entityType=2` → `Position`). A single flat
`return_model` would mistype every call but one. Use `discriminator` + `variants`
in the shape-spec instead:

```jsonc
{
  "get_entity": {
    "unwrap": ["data", "entity"],
    "discriminator": "entityType",          // input arg that selects the variant
    "input_overrides": { "entityType": "int" },
    "variants": {
      "1": { "return_model": "Person",   "fields": { "fullName": "str" } },
      "2": { "return_model": "Position", "fields": { "headline": "str" } }
    }
  }
}
```

Rules:
- Replace the flat `return_model`/`fields` with `discriminator` + `variants`.
- Variant keys are the discriminator **values as strings** (`"1"`, `"2"`, …).
- `unwrap` and `input_overrides` stay **top-level** — shared across all variants.

Codegen emits one `@overload` per variant (discriminator typed `Literal[<val>]`)
plus a union impl for all other cases:

```python
@overload
async def get_entity(caller: McpCaller, *, entityId: str, entityType: Literal[1]) -> Person: ...
@overload
async def get_entity(caller: McpCaller, *, entityId: str, entityType: Literal[2]) -> Position: ...
async def get_entity(caller: McpCaller, *, entityId: str, entityType: int) -> Person | Position:
    ...
```

**Call-site payoff** — a literal value lets the type checker narrow the return to
the exact variant; a runtime `int` widens to the union:

```python
me  = await mod.get_entity(caller, entityId="x", entityType=1)  # typed Person
pos = await mod.get_entity(caller, entityId="y", entityType=2)  # typed Position
```

Caveats: the discriminator is **always required** (even if the tool schema marks
it optional). An unmodeled discriminator value hits the `int` impl and returns the
union — it never raises.

### Enum params → `Literal[...]`

Any input param whose `inputSchema` pins its values is automatically typed as
`Literal[<v1>, <v2>, ...]` — no flag required. That covers an `enum` array, a lone `const`,
and an `anyOf`/`oneOf` whose branches are all `const`s, `enum`s or `{"type": "null"}` (the
form Zod and pydantic emit; a null branch adds `| None`). Values must be scalars (string,
int, bool): a float in an `enum` or `const` falls back to the declared type, while a float
or any open branch in a union leaves the param `Any`. Use `mcpgen list <server> --schema` to inspect the raw schemas before generating. Do
not widen these params to `str` in your calling code; if the server accepts values outside
the declared set, the appropriate fix is to update the shape-spec `input_overrides` for that
param rather than loosening the call site.

---

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| Skill not listed in `/help` | Plugin not installed — run `/plugin marketplace add …` |
| `ReauthenticationRequired` | Run `mcpgen login <server>` |
| `PostLoginCheckFailed` | The token was issued and saved, but the check after login failed. Read the cause in the message — logging in again changes nothing |
| `TokenRefreshUnavailable` | The cached grant was not renewed, and the authorization server did not name the credential as the reason — a 5xx, a transport error, a `408`/`429`, a `temporarily_unavailable`/`server_error` code, a WAF block page, a `200` that is not a token, or a code faulting the request (`invalid_request`, `unsupported_grant_type`, `invalid_scope`). The message says which, and whether to retry or fix a configuration. It also names `mcpgen login <server>` wherever the cause is ambiguous enough that a fresh registration could still be the fix |
| `LoginWontHelp` | The base class of the two above. Catch it in batch code to abort on the first failure a browser round cannot fix. Also raised directly, with no subclass, where neither subclass would be true: when the credential store cannot be parsed *and* cannot be moved aside (see the row below), and when a `login()` that returned left the store holding nothing new, or a credential that cannot outlive the freshness margin and cannot be renewed. Each of those messages names the store, or the lifetime and what is missing, and says why another browser round would change nothing |
| `[mcpgen] error: …` on any command | Every command, not just `login`, reports an auth failure as this one-line message and exit `1` — no traceback. The text is the exception's own message, so the rows above say what to do about it. A traceback from `mcpgen` is a bug worth reporting, never an expired credential |
| `credentials.json is not a readable credential store … moved to …` | `mcpgen login` quarantined an unparseable store (`file` backend only) and started clean. Log in again for each server you use; the `.corrupt.<epoch-ns>` file still holds the old entries if you want to salvage one by hand |
| `… is not a readable credential store … and could not be moved aside` | The corrupt store could not be quarantined — a permission problem or a file lock. Move or delete `credentials.json` by hand, then run `mcpgen login` again |
| Config not found | Check the search order above; paths resolve from your cwd |
| Bearer token rejected | Confirm the env var is exported in the current shell |
| `uses SSE transport, which this mcpgen version does not support` | Only stdio and Streamable HTTP are implemented — see [§ Supported transports](#supported-transports) |
| `mcpgen check` exits `1` | The server's tools changed. Review the report, then regenerate, or `--update` to accept |
| `mcpgen check` exits `2` | Not drift — a missing/unreadable manifest, or a transport/auth/config failure. Read the `[check] error:` line on stderr |
