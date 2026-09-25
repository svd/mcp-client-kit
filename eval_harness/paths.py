"""Where the eval data lives, relative to one data root.

The harness (this package, the workflow, the agent template) is separate from the
data it reads and writes: the server manifest, the per-server eval folders, the
report. All of that sits under a *data root* with a fixed layout, so switching the
root switches every path at once. The default root is the repository itself (`.`),
and a root may equally be a separate git repository, which keeps an eval corpus
out of this repo's history entirely.

Precedence: an explicit ``data_root`` argument, then ``$EVAL_DATA_ROOT``, then ``.``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ENV_VAR = "EVAL_DATA_ROOT"

# The layout under a data root. run-eval.js mirrors these names;
# tests/test_workflow_contract.py keeps the two from drifting.
BASE_DIR = "eval"
MANIFEST = "servers/servers.toml"
REPORT = "doc/EVAL_REPORT.md"
MCP_CONFIG = ".mcp.eval.json"
FIXES_DIR = "doc"


@dataclass(frozen=True)
class DataPaths:
    """Every data path the harness uses, derived from one root."""

    root: Path

    @property
    def base_dir(self) -> Path:
        return self.root / BASE_DIR

    @property
    def manifest(self) -> Path:
        return self.root / MANIFEST

    @property
    def report(self) -> Path:
        return self.root / REPORT

    @property
    def mcp_config(self) -> Path:
        return self.root / MCP_CONFIG

    @property
    def fixes_dir(self) -> Path:
        return self.root / FIXES_DIR

    def as_dict(self) -> dict[str, str]:
        """Absolute paths, for `eval-kit paths --json`."""
        return {
            name: str(getattr(self, name).resolve())
            for name in ("root", "base_dir", "manifest", "report", "mcp_config", "fixes_dir")
        }


def resolve(data_root: str | Path | None = None) -> DataPaths:
    """Pick the data root and check that it exists.

    Raises FileNotFoundError when the chosen root is not a directory, so a typo
    fails before anything is written into a fresh, wrongly-placed tree.
    """
    chosen = data_root if data_root is not None else os.environ.get(ENV_VAR) or "."
    root = Path(chosen)
    if not root.is_dir():
        raise FileNotFoundError(f"data root {str(root)!r} is not a directory")
    return DataPaths(root)
