"""Suite-wide fixtures."""

from __future__ import annotations

import pytest

from mcpgen import _bridge


@pytest.fixture(autouse=True)
def _no_user_dropins(tmp_path_factory, monkeypatch):
    """Point the servers.d drop-in directory at an empty path, so a developer's own
    ~/.mcpgen/servers.d never leaks into a test's server registry."""
    monkeypatch.setattr(_bridge, "_SERVERS_DROPIN_DIR", tmp_path_factory.mktemp("servers.d") / "absent")
