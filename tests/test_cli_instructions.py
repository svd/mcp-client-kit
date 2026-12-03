"""Tests for `mcpgen instructions` — network-free; _server_info / _bridge.session are patched."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
from mcp import types as mcp_types
from mcp.shared.exceptions import McpError

from mcpgen import _bridge
from mcpgen.cli import _server_info, main

INSTRUCTIONS = 'RM = resource manager.\nExpand trackLevel \'A3+\' into ["A3", "A4", "A5"].'


def _init_result(instructions: str | None = INSTRUCTIONS) -> mcp_types.InitializeResult:
    return mcp_types.InitializeResult(
        protocolVersion="2025-06-18",
        capabilities=mcp_types.ServerCapabilities(),
        serverInfo=mcp_types.Implementation(name="onehub_core", version="1.4.0"),
        instructions=instructions,
    )


def _run(argv: list[str], result: mcp_types.InitializeResult | None = None, **mock_kw) -> int:
    mock = AsyncMock(return_value=result if result is not None else _init_result(), **mock_kw)
    with patch("mcpgen.cli._server_info", mock):
        return main(argv)


def test_prints_instructions_as_plain_text(capsys):
    rc = _run(["instructions", "acme"])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == INSTRUCTIONS + "\n"
    assert captured.err == ""


def test_keeps_a_trailing_newline_the_server_sent(capsys):
    rc = _run(["instructions", "acme"], _init_result("one line\n"))
    assert rc == 0
    assert capsys.readouterr().out == "one line\n"


def test_no_instructions_prints_nothing_and_notes_it_on_stderr(capsys):
    rc = _run(["instructions", "acme"], _init_result(None))
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "[instructions] acme sends no instructions" in captured.err


def test_empty_instructions_count_as_none(capsys):
    rc = _run(["instructions", "acme"], _init_result(""))
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "sends no instructions" in captured.err


def test_json_prints_the_initialize_fields(capsys):
    rc = _run(["instructions", "acme", "--json"])
    assert rc == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "server": "acme",
        "name": "onehub_core",
        "version": "1.4.0",
        "protocolVersion": "2025-06-18",
        "instructions": INSTRUCTIONS,
    }
    assert captured.err == ""


def test_json_without_instructions_has_null(capsys):
    rc = _run(["instructions", "acme", "--json"], _init_result(None))
    assert rc == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["instructions"] is None
    assert "sends no instructions" in captured.err


def test_forwards_connection_args(tmp_path):
    mock = AsyncMock(return_value=_init_result())
    creds = tmp_path / "creds.json"
    config = tmp_path / "servers.json"
    with patch("mcpgen.cli._server_info", mock):
        rc = main(
            [
                "instructions",
                "acme",
                "--url",
                "https://example.test/mcp",
                "--client-name",
                "kit",
                "--config",
                str(config),
                "--creds",
                str(creds),
                "--cred-backend",
                "file",
                "--stdio",
                "python server.py",
                "--env",
                "FOO=bar",
            ]
        )
    assert rc == 0
    args, kwargs = mock.call_args
    assert args == ("acme",)
    assert kwargs["url"] == "https://example.test/mcp"
    assert kwargs["client_name"] == "kit"
    assert kwargs["config_path"] == str(config)
    assert kwargs["creds_path"] == creds
    assert kwargs["cred_backend"] == "file"
    assert kwargs["cmd"] == "python server.py"
    assert kwargs["env"] == {"FOO": "bar"}


def test_mcp_error_exits_one(capsys):
    err = McpError(mcp_types.ErrorData(code=-32603, message="boom"))
    rc = _run(["instructions", "acme"], side_effect=err)
    assert rc == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "[instructions] error:" in captured.err
    assert "boom" in captured.err


def test_unknown_server_exits_one(capsys):
    rc = _run(["instructions", "acme"], side_effect=ValueError("server 'acme' not found in config and is not a URL"))
    assert rc == 1
    err = capsys.readouterr().err
    assert err.startswith("[instructions] error:")
    assert "server 'acme' not found" in err


def test_auth_failure_tells_to_log_in(capsys):
    exc = _bridge.ReauthenticationRequired("No refresh_token for 'acme'. Run: mcpgen login acme")
    rc = _run(["instructions", "acme"], side_effect=exc)
    assert rc == 1
    assert "Run: mcpgen login acme" in capsys.readouterr().err


def test_server_info_returns_the_sessions_initialize_result():
    result = _init_result()
    session = MagicMock()
    _bridge._INITIALIZE_RESULTS[session] = result

    @asynccontextmanager
    async def fake_session(server, **kwargs):
        yield session

    with patch("mcpgen._bridge.session", fake_session):
        assert anyio.run(lambda: _server_info("acme")) is result


def test_initialize_result_is_none_for_an_unknown_session():
    assert _bridge.initialize_result(MagicMock()) is None
