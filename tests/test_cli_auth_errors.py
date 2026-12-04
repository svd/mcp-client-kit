"""Tests for the top-level auth-error handler in `cli.main` — network-free.

Only `mcpgen login` caught the auth taxonomy. Every other command that reaches a server
— `list`, `codegen`, `probe`, `call` — let `ReauthenticationRequired` and
`LoginWontHelp` reach the interpreter, which prints a traceback for what is a routine
operational condition. That is bad CLI behaviour on its own, and it is the path that
carried the token response into CI logs before the raise sites stopped chaining the
pydantic error.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from mcpgen import _bridge, cli


@pytest.mark.parametrize("command", ["list", "codegen", "probe", "call"])
@pytest.mark.parametrize(
    "exc",
    [
        _bridge.ReauthenticationRequired("credential is dead. Run: mcpgen login acme"),
        _bridge.TokenRefreshUnavailable("endpoint down; retry later."),
        _bridge.PostLoginCheckFailed("token cached but the check after it failed"),
        _bridge.LoginWontHelp("store could not be moved aside"),
    ],
    ids=["reauth", "refresh-unavailable", "post-login", "wont-help"],
)
def test_main_reports_auth_failures_as_a_message(capsys, tmp_path, command, exc):
    """The message, exit 1, and no traceback — on every command, not just `login`.

    Catching the two roots covers both subclasses and any command added later, which is
    the failure mode of widening each `_cmd_*` except tuple by hand.
    """
    argv = {
        "list": ["list", "acme"],
        "codegen": ["codegen", "acme"],
        "probe": ["probe", "acme", "some_tool"],
        "call": ["call", "acme", "some_tool", "--out", str(tmp_path / "raw.json")],
    }[command]

    with (
        patch("mcpgen.cli._list_tools", side_effect=exc),
        patch("mcpgen.cli._probe", side_effect=exc),
        patch("mcpgen.cli._call", side_effect=exc),
    ):
        assert cli.main(argv) == 1

    err = capsys.readouterr().err
    assert str(exc) in err
    assert "Traceback" not in err


def test_main_still_tracebacks_on_a_real_bug(tmp_path):
    """The catch stays narrow on purpose.

    A KeyError or AttributeError from a genuine defect must reach the interpreter so it
    is reported as a bug rather than printed as if it were an operational condition.
    """
    with patch("mcpgen.cli._list_tools", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError, match="boom"):
            cli.main(["list", "acme"])


def test_check_keeps_its_own_exit_code_for_an_auth_failure(tmp_path):
    """`check` is deliberately outside this handler, and that has to stay true.

    Its exit codes are a documented contract: 1 means the tool inventory drifted, 2 means
    it could not be determined — a missing manifest, or a transport/auth/config failure.
    `_cmd_check` catches broadly and returns 2 before `main()` sees anything, so an expired
    credential must not come back as 1 and be read as drift.
    """
    manifest = tmp_path / "acme.mcpgen.json"
    manifest.write_text('{"tools": []}')
    exc = _bridge.ReauthenticationRequired("credential is dead")

    with patch("mcpgen.cli._list_tools", side_effect=exc):
        assert cli.main(["check", "acme", "--manifest", str(manifest)]) == 2


def _failing_authorization_server(request):
    """An MCP server behind OAuth whose authorization step the user never gets past."""
    import httpx

    path = request.url.path
    if path == "/mcp":
        return httpx.Response(
            401,
            headers={
                "WWW-Authenticate": 'Bearer resource_metadata="https://mcp.test/.well-known/oauth-protected-resource/mcp"'
            },
        )
    if path.startswith("/.well-known/oauth-protected-resource"):
        return httpx.Response(
            200, json={"resource": "https://mcp.test/mcp", "authorization_servers": ["https://as.test"]}
        )
    if path == "/.well-known/oauth-authorization-server":
        return httpx.Response(
            200,
            json={
                "issuer": "https://as.test",
                "authorization_endpoint": "https://as.test/authorize",
                "token_endpoint": "https://as.test/token",
                "registration_endpoint": "https://as.test/register",
                "response_types_supported": ["code"],
                "code_challenge_methods_supported": ["S256"],
            },
        )
    if path == "/register":
        return httpx.Response(201, json={"client_id": "cid", "redirect_uris": ["http://localhost/callback"]})
    return httpx.Response(404)


def test_login_reports_a_refused_authorization_as_a_message(tmp_path, monkeypatch, capsys, caplog):
    """An authorization server that redirects back with `?error=` ends `login` with one line.

    The error reaches `_cmd_login` wrapped in the transport's ExceptionGroup, and the SDK
    logs it with a traceback on the way out. Neither belongs on screen: the cause is the
    authorization server's answer, which the message names.
    """
    import io
    import logging

    import httpx

    real_factory = _bridge.create_mcp_http_client

    def factory(headers=None, auth=None, **kwargs):
        client = real_factory(headers=headers, auth=auth, **kwargs)
        client._transport = httpx.MockTransport(_failing_authorization_server)
        return client

    monkeypatch.setattr(_bridge, "create_mcp_http_client", factory)
    monkeypatch.setattr("sys.stdin", io.StringIO("http://localhost/callback?error=invalid_target\n"))
    caplog.set_level(logging.DEBUG)

    argv = ["login", "acme", "--url", "https://mcp.test/mcp", "--creds", str(tmp_path / "c.json"), "--headless"]
    assert cli.main(argv) == 1

    err = capsys.readouterr().err
    assert "[login] error:" in err
    assert "invalid_target" in err
    assert "Traceback" not in err
    assert not [r for r in caplog.records if r.exc_info]


def test_login_to_an_unknown_server_lists_every_configured_one(tmp_path, capsys):
    """One line naming every configured server, exit 1, no traceback.

    The list is the point of the message, so it is printed whole: a config with dozens of
    servers runs well past the cap `_describe` puts on a line.
    """
    names = [f"server_{i:02d}" for i in range(60)]
    config = tmp_path / "servers.json"
    config.write_text(json.dumps({"mcpServers": {n: {"url": f"https://{n}.example/mcp"} for n in names}}))

    assert cli.main(["login", "typo", "--config", str(config), "--creds", str(tmp_path / "c.json")]) == 1

    err = capsys.readouterr().err
    assert err.startswith("[login] error: Unknown server 'typo'")
    assert all(n in err for n in names)
    assert "Traceback" not in err
