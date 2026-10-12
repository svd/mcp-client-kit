# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

Eval framework for the `generate-mcp-wrappers` skill from `mcp-client-kit`. Runs reproducible evals of that skill against real MCP servers, collecting generated wrappers, shape specs, session analyses, and verification results.

## Setup

```bash
uv venv && uv sync
```

`mcp-client-kit` is a normal dependency resolved through `[tool.uv.sources]`. It currently
points at the local dev checkout `../mcp-client-kit` (editable), so the engine follows
whatever branch is checked out there.

## Commands

```bash
# Run tests
uv run pytest

# Verify a single server's generated artifacts
uv run eval-kit verify <server>

# Regenerate doc/EVAL_REPORT.md
uv run eval-kit report
uv run eval-kit report --with-narrative

# Regenerate .mcp.eval.json from servers.toml
uv run eval-kit gen-config

# Print servers from servers.toml as JSON (exit 1 on an unknown name)
uv run eval-kit manifest time memory     # or: all

# Check the committed eval artifacts against the invariants below
uv run eval-kit check-artifacts

# Exit 1 if the harness does not support an engine version (default: the installed one)
uv run eval-kit supports-engine 0.9.0
# Exit 1 if a new run may not use it (RUN_ENGINE_FLOOR; /run-eval gates on this)
uv run eval-kit supports-engine --run

# Print the resolved data paths as JSON
uv run eval-kit paths
```

## Running evals

Evals are driven by a named workflow — use slash commands inside Claude Code, not free text:

```
/run-eval time               # single server
/run-eval time memory        # space-separated
/run-eval all                # every server in servers.toml
/run-eval --data-root <dir> all   # read and write the data under <dir> (see Data root)
```

After a multi-server run:

```
/triaging-eval-outputs
```

To move the eval to a different `mcp-client-kit` release, run this first — it pins the
engine, checks out the matching skill worktree, and gates the run until both agree:

```
/rerun-eval-at-version 0.7.0     # or: latest
```

## Architecture

```
servers/servers.toml          # live server manifest (user-maintained)
.mcp.eval.json                # generated MCP config (eval-kit gen-config)
eval_harness/
  manifest.py                 # ServerSpec dataclass + servers.toml loader
  verify.py                   # 5-check verifier (ast, signatures, idempotency, pii, roundtrip)
  report.py                   # aggregate EVAL_REPORT.md generator
  versions.py                 # engine + skill version detection
  gen_config.py               # .mcp.eval.json generator
  check_artifacts.py          # committed-artifact integrity gate (CI)
  cli.py                      # eval-kit CLI entry point
.claude/workflows/run-eval.js # /run-eval workflow (per-server pipeline: generate → verify → analyze → synthesize)
.claude/skills/               # /triaging-eval-outputs, /rerun-eval-at-version skills
agents/server-eval-agent.md   # prompt template used by the per-server agent inside run-eval.js
```

**Per-server pipeline** (run-eval.js): generate wrapper → eval-kit verify + runner → session-analyzer → narrative synthesis → eval-kit report. Verify runs before analyze so the analyzer reads `result.json` and `run.py` as ground truth instead of predicting them.

**verify.py checks** (in order): `ast` (syntax), `signatures` (each entry against its own function's return annotation: a TypedDict with the entry's fields, `list[...]` when the entry says so — a codegen `_N` collision rename is accepted — `Any` when untyped, one `@overload` per typed variant; an entry with no generated function fails), `idempotency` (render_module() deterministic; renders from the real `<server>.mcpgen.json` schemas — tools plus its `resources`/`resource_templates` sections — when present, stubs otherwise; `result.json` records which), `pii` (no PII in shapes.json probed_args, nor in resource entry keys, which `merge` never scrubs), `roundtrip` (live call returns typed dict; a shaped read-only tool first, else a shaped resource read through its `read_*` accessor, found by its `Resource:` / `Resource template:` docstring line).

**Resource entries** (mcp-client-kit ≥ 0.11.0): shapes.json holds entries keyed by a static URI or a template string, tagged `kind: "resource" | "resource_template"`, beside the tool entries. `verify.py` tells them apart the way codegen does (`kind`, else a `:` in the key). They count only toward **Mode R** (typed resource accessor), never A–D. `<server>.verify.json` keys a template's real variable values by the template string, with raw variable names; roundtrip maps them to the accessor's parameters. Resource-specific roundtrip skips: `resource accessor for '<key>' not found in generated module`, `resource_args_unmappable`. `merge` scrubs `probed_args` but never a key, so a static URI is committed verbatim: `pii` flags a personal id in it, and `check-artifacts` rejects a home path in any committed eval file. Roundtrip skip reasons are self-describing, and `report.py` renders a true N/A differently from a coverage gap. N/A: `no_shaped_tool_by_design` (every tool returns prose — expected), `only_mutating_shaped_tools`, `oauth_not_supported_in_verifier`, `missing_cred_<VAR>`, `probed_args_contain_placeholders`, `probe_env_blocked`. Gaps: `shapes_json_empty`, `probe_unobserved`, and `probe_inconclusive` (results from before causes were recorded; its marker carries no cause, so the report names none).

**Unobserved shapes:** an entry whose shape no probe observed carries `_probe_status` (an eval-kit key mcpgen never reads) with the skill's `## unprobed` cause verbatim — `PROBE_CAUSES` in `verify.py` — plus an optional `_probe_detail`. Any truthy value marks the entry unobserved: `signatures` never validates it and `roundtrip` never replays it. `id-gated`, `entitlement-gated` and `empty store` are N/A (the environment blocked observation): the entry is left out, `signatures` checks the rest and its pass detail (`probe_env_blocked: …`) names what it left out, and roundtrip reports `probe_env_blocked` only when no healthy candidate survives. `tool error`, `timeout`, `inconclusive` and any unrecognized value are gaps: `signatures` skips as `probe_unobserved: …`, and roundtrip reports it when no healthy candidate survives. A gap cause outranks an N/A one. Details list causes in vocabulary order, keys sorted. A deprecation notice is an observation (`_observed_shape: "str"`), not unobserved.

## Data root

The harness (`eval_harness/`, `agents/`, `.claude/`) is separate from the data it reads and
writes. `servers/servers.toml`, `eval/<server>/`, `doc/EVAL_REPORT.md`, `doc/FIXES-*` and
`.mcp.eval.json` all sit under one **data root** with that fixed layout
(`eval_harness/paths.py`). The root is `--data-root <dir>` (on `eval-kit` and `/run-eval`),
else `$EVAL_DATA_ROOT`, else the repo itself. Every path in this file is relative to the
data root unless it names harness source.

A data root can be a separate git repository nested here (hidden by the `eval*/` ignore rule).
That keeps an eval corpus that must not be published out of this repo's history entirely:
it is committed and pushed from its own repo, and `check-artifacts` runs against it with
`--data-root`. Such a corpus has its own history, so its `result.json` files are judged by
whatever harness commit ran them.

## Server manifest

`servers/servers.toml` defines which servers to eval. Fields: `name`, `transport` (`stdio`/`http`/`sse`), `launch` (command or URL), `auth` (`none`/`oauth`/`bearer:ENV_VAR`), `expected_modes`, `notes`, `env`, `seed`, `client_name` (OAuth client name for Dynamic Client Registration; emitted as `clientName` in `.mcp.eval.json`).
`seed` is a list of shell commands run before probing, for servers whose read tools
return nothing until the store is written to (the eval subagent skips all mutating tools). See `servers/servers.example.toml` for all 15 documented examples.

## Output layout

Each eval run writes to `eval/<server>/`:

| File | Description |
|------|-------------|
| `<server>.py` | Generated wrapper module |
| `<server>.shapes.json` | Shape-spec sidecar (PII-scrubbed) |
| `run.py` | Transport-aware sample runner |
| `session-overview.md` | Merged narrative of how the skill executed |
| `result.json` | Verifier output |
| `session-analyzer.md` | Raw session-analyzer output (local only) |
| `<server>.verify.json` | Unscrubbed probe args for roundtrip (local only) |

`eval*/` is gitignored, so tracked server folders are force-added a subdirectory at a
time after review. Five files per folder are committed: `<server>.py`,
`<server>.shapes.json`, `run.py`, `session-overview.md`, `result.json`. The rest stay
local — `session-analyzer.md` is superseded by `session-overview.md`, and
`<server>.verify.json` holds unscrubbed, machine-specific probe args. `doc/EVAL_REPORT.md`
is the committed aggregate output.

## Key invariants

- **One harness judges every supported engine.** `/rerun-eval-at-version` pins the engine and the skill, never the harness, and the committed corpus mixes engine versions, so HEAD must read every format from `SUPPORTED_ENGINE_FLOOR` (`eval_harness/versions.py`) up. Detect a new engine format from the data — a key, a `kind`, a manifest section — never from the engine version string, and keep the path for data without it byte-identical. Each supported format has a real-output sample under `tests/fixtures/engines/<engine>/` (rules in its README): adopting a new format adds one and leaves the older samples passing unchanged; raising the floor deletes the samples below it. Starting a **new** run has its own, higher floor, `RUN_ENGINE_FLOOR` (0.11.0.dev2): `agents/server-eval-agent.md` relies on `probe` rejecting `isError` results and on `--timeout`. `/run-eval` and `/rerun-eval-at-version` gate on `eval-kit supports-engine --run`.
- `mcp-client-kit` in pyproject.toml is the version under test, in one of two modes: local dev (`[tool.uv.sources]` editable path to `../mcp-client-kit` — current) or a pinned release (`==<X>` plus a plugin worktree at tag `v<X>`). Switch to a release through `/rerun-eval-at-version`, never by hand, so the plugin moves with the engine.
- The plugin marketplace directory and the installed engine must point at the same checkout. A dev engine against a release skill (or the reverse) produces results attributable to neither.
- Every `result.json` carries a `versions` stamp (`engine`, `skill_ref`, `skill_path`) from `eval_harness/versions.py`; `report.py` renders it in the report header and flags mixed runs. Newer stamps add `harness_ref` (short harness commit, `-dirty` only when harness sources changed — eval artifacts never count). It is optional: `check-artifacts` does not require it, and results without it render exactly as before. `skill_path` is home-contracted to `~/...` — `result.json` is committed and must not carry a username.
- `${VAR}` placeholders in `.mcp.eval.json` stay literal (not expanded at gen time).
- `*.probe-raw.json` files may contain PII — gitignored, never commit.
- `*.verify.json` holds the unscrubbed twin of `shapes.json` `probed_args`, with real local paths. Gitignored; `verify.py` reads it opportunistically so roundtrip uses args the server accepts instead of placeholders. Absent (a fresh clone), roundtrip degrades to a `probed_args_contain_placeholders` skip — expected, not a regression. Entries holding server-side ephemeral ids (job ids, crawl ids) go stale on their own schedule; once they do, roundtrip falls through to a different candidate tool. A roundtrip that exercises a different tool between runs is expected, not a regression.
- Each committed `eval/<server>/` folder is the faithful record of exactly one skill run. Hand edits made after the run to `<server>.shapes.json`, `<server>.py`, `run.py`, or `result.json` are reverted before commit — a hand-resolved shape measures the human, not the skill, and `report.py` aggregates it as skill output. Findings from post-hoc probing go into the dated `doc/FIXES-<owner>-<YYYY-MM-DD>.md` reports (and real ids into the gitignored `<server>.verify.json`), never back into the committed artifacts. To improve a server's artifacts, rerun the eval.
- `run.py` is generated by `mcp-client-kit:generate-mcp-runner`, not by eval-kit itself.
