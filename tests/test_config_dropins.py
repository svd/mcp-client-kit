"""servers.d drop-ins: extra server files read after the main config."""

from __future__ import annotations

import json

import pytest

from mcpgen import _bridge


@pytest.fixture
def layout(tmp_path, monkeypatch):
    """A main config at $MCPGEN_SERVERS, an empty drop-in dir, and a fresh cache."""
    main = tmp_path / "servers.json"
    dropins = tmp_path / "servers.d"
    dropins.mkdir()
    monkeypatch.setenv(_bridge._SERVERS_CONFIG_ENV, str(main))
    monkeypatch.setattr(_bridge, "_SERVERS_SEARCH", [])
    monkeypatch.setattr(_bridge, "_SERVERS_DROPIN_DIR", dropins)
    monkeypatch.setattr(_bridge, "_servers_cache", None)
    return main, dropins


def _write(path, raw) -> None:
    path.write_text(json.dumps(raw))


def test_dropin_servers_join_the_main_config(layout):
    main, dropins = layout
    _write(main, {"mcpServers": {"mine": {"url": "https://mine.example/mcp"}}})
    _write(
        dropins / "catalog.json",
        {"mcpServers": {"hub": {"type": "http", "url": "https://hub.example/mcp", "clientName": "Hub App"}}},
    )
    assert _bridge.servers(refresh=True) == {"mine": "https://mine.example/mcp", "hub": "https://hub.example/mcp"}
    assert _bridge._client_names_cache == {"hub": "Hub App"}
    assert _bridge._types_cache == {"hub": "http"}


def test_dropins_load_without_a_main_config(layout):
    _, dropins = layout
    _write(dropins / "a.json", {"hub": "https://hub.example/mcp"})
    assert _bridge.servers(refresh=True) == {"hub": "https://hub.example/mcp"}


def test_main_config_wins_a_name_clash_and_the_clash_is_reported(layout, capsys):
    main, dropins = layout
    _write(main, {"hub": "https://mine.example/mcp"})
    _write(dropins / "catalog.json", {"mcpServers": {"hub": {"url": "https://hub.example/mcp"}}})
    assert _bridge.servers(refresh=True) == {"hub": "https://mine.example/mcp"}
    err = capsys.readouterr().err
    assert "'hub'" in err
    assert "catalog.json" in err
    assert str(main) in err


def test_an_earlier_dropin_wins_over_a_later_one(layout, capsys):
    _, dropins = layout
    _write(dropins / "a.json", {"hub": "https://a.example/mcp"})
    _write(dropins / "b.json", {"hub": "https://b.example/mcp"})
    assert _bridge.servers(refresh=True) == {"hub": "https://a.example/mcp"}
    err = capsys.readouterr().err
    assert "b.json" in err
    assert "a.json" in err


def test_a_dropin_entry_carries_stdio_headers_and_oauth_client(layout, monkeypatch):
    _, dropins = layout
    monkeypatch.setenv("HUB_TOKEN", "t0k")
    _write(
        dropins / "x.json",
        {
            "mcpServers": {
                "local": {"command": "python", "args": ["s.py"]},
                "pat": {"url": "https://pat.example/mcp", "headers": {"Authorization": "Bearer ${HUB_TOKEN}"}},
                "static": {"url": "https://s.example/mcp", "oauthClient": {"clientId": "cid"}},
            }
        },
    )
    _bridge.servers(refresh=True)
    assert _bridge._stdio_cache["local"]["command"] == "python"
    assert _bridge._headers_cache["pat"] == {"Authorization": "Bearer t0k"}
    assert _bridge._static_clients_cache["static"]["client_id"] == "cid"


def test_an_unreadable_dropin_is_skipped_with_a_note(layout, capsys):
    main, dropins = layout
    _write(main, {"mine": "https://mine.example/mcp"})
    (dropins / "broken.json").write_text("{not json")
    _write(dropins / "list.json", ["not", "a", "mapping"])
    _write(dropins / "ok.json", {"hub": "https://hub.example/mcp"})
    assert _bridge.servers(refresh=True) == {"mine": "https://mine.example/mcp", "hub": "https://hub.example/mcp"}
    err = capsys.readouterr().err
    assert "broken.json" in err
    assert "list.json" in err


def test_only_json_files_are_read(layout):
    _, dropins = layout
    _write(dropins / "hub.json.bak", {"old": "https://old.example/mcp"})
    (dropins / "README").write_text("notes")
    _write(dropins / "hub.json", {"hub": "https://hub.example/mcp"})
    assert _bridge.servers(refresh=True) == {"hub": "https://hub.example/mcp"}


def test_an_explicit_config_path_ignores_dropins(layout, tmp_path):
    _, dropins = layout
    _write(dropins / "hub.json", {"hub": "https://hub.example/mcp"})
    explicit = tmp_path / "explicit.json"
    _write(explicit, {"only": "https://only.example/mcp"})
    assert _bridge.servers(config_path=explicit) == {"only": "https://only.example/mcp"}


def test_a_missing_dropin_dir_changes_nothing(layout, monkeypatch, tmp_path):
    main, _ = layout
    monkeypatch.setattr(_bridge, "_SERVERS_DROPIN_DIR", tmp_path / "nowhere")
    _write(main, {"mine": "https://mine.example/mcp"})
    assert _bridge.servers(refresh=True) == {"mine": "https://mine.example/mcp"}
