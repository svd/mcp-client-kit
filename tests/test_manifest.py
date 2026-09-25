"""Tests for eval_harness.manifest — server spec loading."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from eval_harness.cli import main
from eval_harness.manifest import load_manifest


def _write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "servers.toml"
    path.write_text(body, encoding="utf-8")
    return path


def test_seed_defaults_to_empty_list(tmp_path: Path) -> None:
    """A server with no seed field loads with seed == []."""
    path = _write(
        tmp_path,
        '[[server]]\nname = "time"\ntransport = "stdio"\nlaunch = "uvx mcp-server-time"\n',
    )
    (spec,) = load_manifest(path)
    assert spec.seed == []


def test_seed_is_loaded_when_present(tmp_path: Path) -> None:
    """Seed commands are carried through verbatim, in order."""
    path = _write(
        tmp_path,
        "[[server]]\n"
        'name = "memory"\n'
        'transport = "stdio"\n'
        'launch = "npx -y @modelcontextprotocol/server-memory"\n'
        "seed = [\"mcpgen call memory create_entities --args '{}'\", "
        "\"mcpgen call memory create_relations --args '{}'\"]\n",
    )
    (spec,) = load_manifest(path)
    assert spec.seed == [
        "mcpgen call memory create_entities --args '{}'",
        "mcpgen call memory create_relations --args '{}'",
    ]


def test_client_name_defaults_to_none(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        '[[server]]\nname = "time"\ntransport = "stdio"\nlaunch = "uvx mcp-server-time"\n',
    )
    (spec,) = load_manifest(path)
    assert spec.client_name is None


def test_client_name_is_loaded_when_present(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "[[server]]\n"
        'name = "kb"\n'
        'transport = "http"\n'
        'launch = "https://example.com/mcp/kb"\n'
        'auth = "oauth"\n'
        'client_name = "Claude (kb)"\n',
    )
    (spec,) = load_manifest(path)
    assert spec.client_name == "Claude (kb)"


_THREE = (
    '[[server]]\nname = "time"\ntransport = "stdio"\nlaunch = "uvx mcp-server-time"\n\n'
    '[[server]]\nname = "kb"\ntransport = "http"\nlaunch = "https://example.com/mcp/kb"\n'
    'auth = "oauth"\n\n'
    '[[server]]\nname = "gh"\ntransport = "http"\nlaunch = "https://example.com/gh"\n'
    'auth = "bearer:GITHUB_PAT"\nseed = ["echo hi"]\n'
)


@pytest.mark.parametrize(
    ("auth", "notes"),
    [
        ("none", "No auth required."),
        ("oauth", "Run: mcpgen login kb"),
        ("bearer:GITHUB_PAT", "Set GITHUB_PAT=<token>"),
    ],
)
def test_auth_notes(tmp_path: Path, auth: str, notes: str) -> None:
    path = _write(
        tmp_path,
        f'[[server]]\nname = "kb"\ntransport = "http"\nlaunch = "https://x"\nauth = "{auth}"\n',
    )
    (spec,) = load_manifest(path)
    assert spec.auth_notes == notes


def _manifest(tmp_path: Path, argv: list[str]) -> int:
    path = _write(tmp_path, _THREE)
    with pytest.raises(SystemExit) as exc:
        main(["--data-root", str(tmp_path), "manifest", "--manifest", str(path), *argv])
    return exc.value.code


def test_manifest_command_lists_every_server_in_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _manifest(tmp_path, ["all"]) == 0
    servers = json.loads(capsys.readouterr().out)["servers"]
    assert [s["name"] for s in servers] == ["time", "kb", "gh"]
    assert servers[2] == {
        "name": "gh",
        "transport": "http",
        "launch": "https://example.com/gh",
        "auth": "bearer:GITHUB_PAT",
        "auth_notes": "Set GITHUB_PAT=<token>",
        "seed": ["echo hi"],
    }


def test_manifest_command_keeps_the_requested_servers_in_manifest_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _manifest(tmp_path, ["gh", "time"]) == 0
    servers = json.loads(capsys.readouterr().out)["servers"]
    assert [s["name"] for s in servers] == ["time", "gh"]


def test_manifest_command_rejects_an_unknown_server(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A typo must stop the run, not shrink it to the servers that matched."""
    assert _manifest(tmp_path, ["time", "nope", "typo"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "nope, typo" in captured.err
