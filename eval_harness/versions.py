"""Runtime version detection for eval runs.

An eval result is only comparable against another run if you know which
generator produced it. Two independent things move:

  * the **engine** — the ``mcp-client-kit`` distribution installed in this venv,
    which provides the ``mcpgen`` CLI;
  * the **skill** — the ``generate-mcp-wrappers`` SKILL.md, loaded from the
    ``mcp-client-kit`` plugin marketplace directory, whose version is the git
    ref of that checkout.

A third thing judges them: the **harness** — this package, the workflow and the
agent template. Its commit is recorded too, since a data root may be a separate
repository whose history does not pin which harness produced its results.

Every value is best-effort: detection failures return ``None`` rather than
raising, so a missing plugin never fails a verify run.
"""

from __future__ import annotations

import importlib.metadata as metadata
import json
import os
import subprocess
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion, Version

ENGINE_DISTRIBUTION = "mcp-client-kit"
MARKETPLACE_NAME = "mcp-client-kit"
SKILL_REF_ENV = "EVAL_SKILL_REF"

DEFAULT_MARKETPLACES_PATH = Path.home() / ".claude" / "plugins" / "known_marketplaces.json"

# Oldest engine whose output this harness is known to judge correctly: the engine
# that produced the oldest sample under tests/fixtures/engines/. The harness at HEAD
# judges every engine from here up — /rerun-eval-at-version pins the engine, never the
# harness — so lowering this needs a sample from that engine first, and raising it
# retires the samples below it.
SUPPORTED_ENGINE_FLOOR = "0.9.0.dev1"

# Oldest engine a NEW run may use. Separate from the judging floor above: the committed
# corpus keeps older runs that HEAD must still judge, but agents/server-eval-agent.md is
# written against this engine's behaviour — `probe` exits 1 and writes no part file for a
# result flagged `isError` or for a call that outlives `--timeout` — so an older engine
# would record an error body as a shape. Raise it when the agent prompt relies on newer
# engine behaviour; it never drops below SUPPORTED_ENGINE_FLOOR.
RUN_ENGINE_FLOOR = "0.11.0.dev2"

HARNESS_ROOT = Path(__file__).resolve().parent.parent

# Harness sources: a change under any of these can change a verdict. The committed
# eval artifacts live in the same repo and are routinely modified between runs, so
# they must not mark the harness dirty.
HARNESS_PATHS = ("eval_harness", "agents", ".claude", "pyproject.toml", "uv.lock")


def engine_version() -> str | None:
    """Version of the installed mcp-client-kit distribution, or None if absent."""
    try:
        return metadata.version(ENGINE_DISTRIBUTION)
    except metadata.PackageNotFoundError:
        return None


def engine_supported(version: str) -> bool:
    """Whether the harness supports output from engine *version*.

    PEP 440 ordering against SUPPORTED_ENGINE_FLOOR, so a pre-release of a later
    version clears it. A version that does not parse is not supported: the harness
    cannot place it relative to any sample it was tested against.
    """
    try:
        return Version(version) >= Version(SUPPORTED_ENGINE_FLOOR)
    except InvalidVersion:
        return False


def engine_runnable(version: str) -> bool:
    """Whether a new eval run may use engine *version*: at or above RUN_ENGINE_FLOOR."""
    try:
        return Version(version) >= Version(RUN_ENGINE_FLOOR)
    except InvalidVersion:
        return False


def plugin_dir(marketplaces_path: Path | None = None) -> Path | None:
    """Directory the mcp-client-kit plugin marketplace is served from.

    Reads Claude Code's ``known_marketplaces.json``, preferring ``installLocation``
    and falling back to ``source.path`` for directory-sourced marketplaces.
    Returns None if the file is unreadable, the entry is absent, or the recorded
    path no longer exists.
    """
    path = marketplaces_path or DEFAULT_MARKETPLACES_PATH
    try:
        data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

    entry = data.get(MARKETPLACE_NAME)
    if not isinstance(entry, dict):
        return None

    location = entry.get("installLocation")
    if not location:
        source = entry.get("source")
        if isinstance(source, dict):
            location = source.get("path")
    if not location:
        return None

    candidate = Path(location)
    return candidate if candidate.is_dir() else None


def _git_describe(repo: Path) -> str | None:
    """``git describe`` against engine release tags in repo, or None if that fails.

    ``--match 'v[0-9]*'`` keeps the answer on the engine's own tags. A release
    tags the same commit ``v<X>`` and ``plugin-v<Y>``, and plain ``--tags`` may
    name either (``v0.10.0`` describes as ``plugin-v0.5.0``), which would fail
    every ``skill_ref == v<X>`` gate in /rerun-eval-at-version.
    """
    try:
        proc = subprocess.run(
            ["git", "describe", "--tags", "--match", "v[0-9]*", "--always", "--dirty"],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def skill_ref(marketplaces_path: Path | None = None) -> str | None:
    """Git ref of the checkout the generate-mcp-wrappers skill is loaded from.

    ``EVAL_SKILL_REF`` overrides detection — useful when the skill is served
    from somewhere that is not a git checkout.
    """
    override = os.environ.get(SKILL_REF_ENV)
    if override:
        return override

    directory = plugin_dir(marketplaces_path)
    if directory is None:
        return None
    return _git_describe(directory)


def contract_home(directory: Path) -> str:
    """Render a path with the home directory collapsed to ``~``.

    result.json is git-tracked, so an absolute path would commit the operator's
    username into the repo. ``~`` keeps the value readable and machine-neutral
    while still identifying which checkout produced the run.
    """
    try:
        return str(Path("~") / directory.relative_to(Path.home()))
    except ValueError:
        return str(directory)


def harness_ref(repo: Path | None = None) -> str | None:
    """Short commit of the harness checkout, suffixed ``-dirty`` when its sources changed.

    Only :data:`HARNESS_PATHS` count toward dirty, and untracked files never do.
    None when the harness is not a git checkout.
    """
    repo = repo or HARNESS_ROOT
    try:
        head = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if head.returncode != 0 or not head.stdout.strip():
            return None
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=no", "--", *HARNESS_PATHS],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    ref = head.stdout.strip()
    return f"{ref}-dirty" if status.returncode == 0 and status.stdout.strip() else ref


def runtime_versions(marketplaces_path: Path | None = None) -> dict[str, str | None]:
    """Engine, skill and harness versions for this run.

    All four keys are always present (None when undetectable) so consumers can
    read them without guarding. Deliberately carries no timestamp: result.json is
    git-tracked, and a clock value would churn every diff. ``skill_path`` is
    home-contracted for the same reason -- see :func:`contract_home`.
    """
    directory = plugin_dir(marketplaces_path)
    return {
        "engine": engine_version(),
        "skill_ref": skill_ref(marketplaces_path),
        "skill_path": contract_home(directory) if directory is not None else None,
        "harness_ref": harness_ref(),
    }
