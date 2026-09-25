"""Tests for eval_harness.paths and the CLI's --data-root wiring."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from eval_harness import paths
from eval_harness.cli import main
from tests.test_check_artifacts import RESULT

MANIFEST = """\
[[server]]
name = "time"
transport = "stdio"
launch = "uvx mcp-server-time"
auth = "none"
"""

# ---------------------------------------------------------------------------
# resolve()
# ---------------------------------------------------------------------------


def test_default_root_is_the_current_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(paths.ENV_VAR, raising=False)
    data = paths.resolve()
    assert data.root == Path(".")
    # The default layout is exactly the historical one, path for path.
    assert str(data.base_dir) == "eval"
    assert str(data.manifest) == "servers/servers.toml"
    assert str(data.report) == "doc/EVAL_REPORT.md"
    assert str(data.mcp_config) == ".mcp.eval.json"
    assert str(data.fixes_dir) == "doc"


def test_env_var_overrides_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(paths.ENV_VAR, str(tmp_path))
    assert paths.resolve().root == tmp_path


def test_explicit_root_overrides_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    explicit = tmp_path / "explicit"
    explicit.mkdir()
    monkeypatch.setenv(paths.ENV_VAR, str(tmp_path))
    assert paths.resolve(explicit).root == explicit


def test_empty_env_var_falls_back_to_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(paths.ENV_VAR, "")
    assert paths.resolve().root == Path(".")


def test_missing_root_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="not a directory"):
        paths.resolve(tmp_path / "typo")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _run(argv: list[str]) -> int:
    with pytest.raises(SystemExit) as exc:
        main(argv)
    return exc.value.code


@pytest.fixture
def data_root(tmp_path: Path) -> Path:
    """A data root nested in a harness dir, as its own git repo."""
    root = tmp_path / "harness" / "private-data"
    server_dir = root / "eval" / "time"
    server_dir.mkdir(parents=True)
    (server_dir / "time.py").write_text("# wrapper\n")
    (server_dir / "time.shapes.json").write_text("{}\n")
    (server_dir / "run.py").write_text("# runner\n")
    (server_dir / "session-overview.md").write_text("# time\n")
    (server_dir / "result.json").write_text(json.dumps(RESULT, indent=2))
    (root / "servers").mkdir()
    (root / "servers" / "servers.toml").write_text(MANIFEST)
    return root


def test_paths_subcommand_prints_absolute_layout(
    data_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(["--data-root", str(data_root), "paths"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["root"] == str(data_root.resolve())
    assert printed["base_dir"] == str((data_root / "eval").resolve())
    assert printed["manifest"] == str((data_root / "servers" / "servers.toml").resolve())


def test_missing_data_root_exits_nonzero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(["--data-root", str(tmp_path / "typo"), "paths"]) == 1
    assert "not a directory" in capsys.readouterr().err


def test_supports_engine_ignores_a_bad_data_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """supports-engine reads no data, so a stale $EVAL_DATA_ROOT must not break it."""
    monkeypatch.setenv(paths.ENV_VAR, "/nonexistent/data/root")
    assert _run(["supports-engine", "99.0.0"]) == 0


def test_data_root_redirects_every_data_command(
    data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run from the harness dir: gen-config, report and check-artifacts all stay in the root."""
    harness = data_root.parent
    monkeypatch.chdir(harness)
    monkeypatch.delenv(paths.ENV_VAR, raising=False)
    flag = ["--data-root", "private-data"]

    assert _run([*flag, "gen-config"]) == 0
    assert "time" in json.loads((data_root / ".mcp.eval.json").read_text())["mcpServers"]

    assert _run([*flag, "report"]) == 0
    assert (data_root / "doc" / "EVAL_REPORT.md").is_file()

    subprocess.run(["git", "init", "-q"], cwd=data_root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=data_root, check=True)
    assert _run([*flag, "check-artifacts"]) == 0

    # Nothing leaked into the harness dir.
    assert sorted(p.name for p in harness.iterdir()) == ["private-data"]


def test_explicit_flag_beats_data_root(data_root: Path, tmp_path: Path) -> None:
    out = tmp_path / "elsewhere.json"
    assert _run(["--data-root", str(data_root), "gen-config", "--out", str(out)]) == 0
    assert out.is_file()
    assert not (data_root / ".mcp.eval.json").exists()
