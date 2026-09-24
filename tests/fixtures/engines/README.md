# Engine-format samples

One folder per engine version whose output the harness must still judge, one server per
subfolder: `<engine>/<server>/{<server>.py, <server>.shapes.json, <server>.mcpgen.json,
expected.json}`. `tests/test_engine_formats.py` runs the offline checks (ast, signatures,
idempotency, pii) and `modes_hit` over every sample and compares them with `expected.json`.

The oldest folder name is `SUPPORTED_ENGINE_FLOOR` in `eval_harness/versions.py`; a test
keeps the two equal. `eval-kit supports-engine <X>` and `/rerun-eval-at-version` refuse
engines below it.

## Samples

| Engine | Server | Format it pins | Provenance |
|---|---|---|---|
| 0.9.0.dev1 | memory | tools only, Mode B | committed `eval/memory` (commit 616a777); manifest from that run's local `memory.mcpgen.json` |
| 0.9.0.dev1 | aws-knowledge | tools only, Modes A–D incl. discriminator overloads | committed `eval/aws-knowledge`; manifest from that run's local `aws-knowledge.mcpgen.json` |
| 0.11.0.dev1 | memory | typed static resource (`memory://knowledge-graph`, Mode R), manifest `resources` section | committed memory tool shapes + live `mcpgen probe --resource`, `merge`, `codegen` |
| 0.11.0.dev1 | everything | 7 untyped statics, 2 templates (one blob), `_expand_uri` | committed everything tool shapes + live `probe --resource` of both templates, `merge`, `codegen` |

For the 0.9.0.dev1 samples, `expected.json` is the committed `result.json` minus
roundtrip: the verdict the harness gave when that run was recorded. For the 0.11.0.dev1
samples it is the output of the harness that first supported the format, reviewed by hand.
The memory resource was typed as the skill's step 4 would, with `list[dict]` checked
element by element against the raw `mcpgen read` payload.

## Rules

- **Samples are real engine output.** Never hand-edit a `.py`, `.shapes.json`, or
  `.mcpgen.json` here; regenerate it with that engine instead. A hand-written sample
  tests the harness against a format no engine produces.
- **Adopting a new engine format** adds a folder for that engine, and all the older
  folders must still pass unchanged. A change to an older `expected.json` is a change in
  what the harness reports for runs already committed: justify it in the commit.
- **Raising the floor** deletes the folders below the new floor in the same commit.
- **No PII.** Shapes are scrubbed as committed eval artifacts are; check manifests for
  home paths and ids before adding them. `*.verify.json` and raw payloads stay out.
