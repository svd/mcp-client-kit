export const meta = {
  name: 'run-eval',
  description: 'Run generate-mcp-wrappers skill eval for one or more MCP servers',
  phases: [
    { title: 'Generate', detail: 'Run generate-mcp-wrappers skill per server' },
    { title: 'Verify', detail: 'Run 5-check contract, write result.json' },
    { title: 'Analyze', detail: 'Run session-analyzer on agent transcript' },
    { title: 'Synthesize', detail: 'Write per-server narrative + cross-server synthesis fragments' },
    { title: 'Report', detail: 'Aggregate all result.json → EVAL_REPORT.md' },
  ],
}

// ── Models per step ─────────────────────────────────────────────────────────
// Pinned so results never depend on the session model /run-eval is started from.
// `generate` runs the skill under test, so its model is an eval variable: change it
// deliberately, never incidentally. Mechanical steps (run a command, read a file) use
// haiku. analyze and narrative were A/B-judged on identical inputs (2026-09-25):
// sonnet analyzed transcripts at least as accurately as opus; opus narratives were
// more precise, and they are spliced into the committed report.
const MODELS = {
  generate:   'opus',
  mechanical: 'haiku',
  verify:     'sonnet',
  analyze:    'sonnet',
  narrative:  'opus',
  synthesize: 'opus',
}

// ── Phase 1: Load manifest and resolve server list ──────────────────────────

phase('Generate')

if (args === undefined || args === null) {
  throw new Error('args is required: pass a server name array (e.g. ["github"]) or "all"')
}

// args may arrive as JSON string if the caller serialized it,
// or as a bare server name / space-/comma-separated list from a slash command.
let tokens = args
if (typeof tokens === 'string') {
  try { tokens = JSON.parse(tokens) } catch(e) {}
  if (typeof tokens === 'string') {
    tokens = tokens.trim().split(/[\s,]+/).filter(Boolean)
  }
}
if (!Array.isArray(tokens)) {
  throw new Error('args must be a server name array (e.g. ["github", "time"]) or "all"')
}

// `--data-root <dir>` moves every data path (manifest, eval folders, report, MCP config)
// under <dir>, which may be a separate git repository. The layout under the root mirrors
// eval_harness/paths.py; tests/test_workflow_contract.py keeps the two in step.
let DATA_ROOT = '.'
const names = []
for (let i = 0; i < tokens.length; i++) {
  const token = String(tokens[i])
  if (token === '--data-root') DATA_ROOT = String(tokens[++i] ?? '')
  else if (token.startsWith('--data-root=')) DATA_ROOT = token.slice('--data-root='.length)
  else names.push(token)
}
DATA_ROOT = DATA_ROOT.replace(/\/+$/, '') || '.'
// The root is spliced into shell commands, so admit plain path characters only.
if (!/^[A-Za-z0-9._\/-]+$/.test(DATA_ROOT)) {
  throw new Error(`--data-root must be a plain path, got ${JSON.stringify(DATA_ROOT)}`)
}
const resolvedArgs = names.length === 1 && names[0] === 'all' ? 'all' : names

// The default root reproduces the historical strings exactly.
const dataPath = (rel) => (DATA_ROOT === '.' ? rel : `${DATA_ROOT}/${rel}`)
const EVAL_DIR   = dataPath('eval')
const MANIFEST   = dataPath('servers/servers.toml')
const REPORT     = dataPath('doc/EVAL_REPORT.md')
const MCP_CONFIG = dataPath('.mcp.eval.json')
const FIXES_DIR  = dataPath('doc')
// Raw probe payloads the skill writes to the CWD: `<server>.<tool>.probe-raw.json`.
const RAW_GLOB   = (name) => `${name}.*.probe-raw.json`
const EVAL_KIT   = DATA_ROOT === '.' ? 'uv run eval-kit' : `uv run eval-kit --data-root ${DATA_ROOT}`
if (DATA_ROOT !== '.') log(`Data root: ${DATA_ROOT}`)

log(`Generating ${MCP_CONFIG} from ${MANIFEST}…`)
const genConfig = await agent(
  'Run these three commands and report results:\n' +
  '1. `pwd` — capture the absolute working directory path\n' +
  `2. \`${EVAL_KIT} gen-config\`\n` +
  '3. `uuidgen` — a fresh unique id for this workflow run\n' +
  'Return the absolute path from pwd as project_root, whether gen-config succeeded, and the ' +
  'uuidgen output verbatim as run_nonce.',
  {
    label: 'gen-config',
    model: MODELS.mechanical,
    schema: {
      type: 'object',
      properties: {
        project_root:  { type: 'string' },
        gen_config_ok: { type: 'boolean' },
        run_nonce:     { type: 'string' },
      },
      required: ['project_root', 'gen_config_ok', 'run_nonce'],
    },
  }
)
if (!genConfig.gen_config_ok) {
  throw new Error(`${EVAL_KIT} gen-config failed — check ${MANIFEST}`)
}
const PROJECT_ROOT = genConfig.project_root
// Claude Code stores a project's sessions under ~/.claude/projects/<slug>, where the slug is
// the absolute project path with every non-alphanumeric character replaced by a dash. The
// analyze stage needs it to scope its transcript search to THIS project's workflow runs.
// Identifies THIS workflow run inside transcript files, so the analyze stage never
// confuses a concurrent /run-eval of the same server with its own. Workflow scripts
// cannot mint one themselves — Date.now()/Math.random() throw — so an agent does it.
const RUN_NONCE = String(genConfig.run_nonce ?? '').trim()
// Stale-run and concurrent-run protection now rest entirely on this id, and it is
// LLM-reported. A degenerate value ('', 'unknown', prose) would silently degrade the
// analyze stage to ambiguity for every server, so fail at minute 0 instead.
if (!/^[0-9a-fA-F-]{8,64}$/.test(RUN_NONCE)) {
  throw new Error(`gen-config returned a malformed run_nonce: ${JSON.stringify(genConfig.run_nonce)}`)
}

// `pwd` is agent-reported, so normalise trailing slashes and stray whitespace first:
// a slug ending in '-' matches no directory and would kill the whole analyze phase.
const PROJECT_SLUG = PROJECT_ROOT.trim().replace(/\/+$/, '').replace(/[^a-zA-Z0-9]/g, '-')

// Server names are spliced into shell commands below, so admit plain names only.
if (resolvedArgs !== 'all') {
  const bad = resolvedArgs.filter(name => !/^[A-Za-z0-9._-]+$/.test(name))
  if (bad.length > 0) throw new Error(`Not a server name: ${bad.map(n => JSON.stringify(n)).join(', ')}`)
}

// `eval-kit manifest` parses the TOML and rejects unknown names; the agent only relays its
// output. An agent asked to *read* the manifest once picked "a few representative servers"
// itself, and the requested ones it left out were dropped with nothing but a warning.
log('Loading servers manifest…')
const manifestAgent = await agent(
  'Run exactly this command and nothing else:\n\n' +
  `  ${EVAL_KIT} manifest ${resolvedArgs === 'all' ? 'all' : resolvedArgs.join(' ')}\n\n` +
  'Return its exit code as exit_code and its stderr as error. On exit 0, return the "servers" ' +
  'array from its JSON stdout verbatim: every entry, in order, every field unchanged. Do not ' +
  'select, drop, add or edit entries. On a non-zero exit, return servers: [].',
  {
    label: 'load-manifest',
    model: MODELS.mechanical,
    schema: {
      type: 'object',
      properties: {
        exit_code: { type: 'number' },
        error:     { type: 'string' },
        servers: {
          type: 'array',
          items: {
            type: 'object',
            properties: {
              name:       { type: 'string' },
              transport:  { type: 'string' },
              launch:     { type: 'string' },
              auth:       { type: 'string' },
              auth_notes: { type: 'string' },
              seed:       { type: 'array', items: { type: 'string' } },
            },
            required: ['name', 'transport', 'launch', 'auth', 'auth_notes', 'seed'],
          },
        },
      },
      required: ['exit_code', 'servers'],
    },
  }
)
if (manifestAgent.exit_code !== 0) {
  throw new Error(`${EVAL_KIT} manifest failed: ${manifestAgent.error || `exit ${manifestAgent.exit_code}`}`)
}

const servers = manifestAgent.servers
if (servers.length === 0) {
  throw new Error(`No matching servers found. Check args and ${MANIFEST}.`)
}
if (resolvedArgs !== 'all') {
  // The command already rejected unknown names, so any difference is a relay error.
  const got = servers.map(s => s.name)
  const lost = resolvedArgs.filter(name => !got.includes(name))
  const extra = got.filter(name => !resolvedArgs.includes(name))
  if (lost.length > 0 || extra.length > 0) {
    throw new Error(`load-manifest returned ${got.join(', ')} for ${resolvedArgs.join(', ')}`)
  }
}
log(`Evaluating ${servers.length} server(s): ${servers.map(s => s.name).join(', ')}`)

// ── Load agent prompt template ───────────────────────────────────────────────

log('Loading agent prompt template…')
const promptTemplate = await agent(
  'Read agents/server-eval-agent.md and return its full content verbatim. Do not summarize or modify it.',
  { label: 'load-template', model: MODELS.mechanical }
)

log('Template loaded. Starting pipeline…')

// ── Phase 2: pipeline — Generate → Verify → Analyze per server ──────────────
// Verify runs before Analyze so the analyzer reads result.json and run.py as
// ground truth instead of predicting what the verifier will say.

const results = await pipeline(
  servers,

  // Stage 1: Generate — run the generate-mcp-wrappers skill via server-eval-agent
  async (server) => {
    // Each eval/<server>/ must record exactly one skill run. Left in place, a previous
    // run's shapes.json / run.py get reused instead of regenerated (codegen picks up an
    // existing shapes.json; agents keep a run.py that "already looks right"), so the
    // folder silently mixes two runs. Archive it — never delete: it may hold the only
    // copy of uncommitted artifacts and the local-only verify.json.
    // Raw probe payloads left in the project root by a run that died before its sweep
    // (below) belong to that run, so they are archived with it.
    const archive = await agent(
      `Run exactly this in the project root, then report:
if [ -d ${EVAL_DIR}/${server.name} ] && [ -n "$(ls -A ${EVAL_DIR}/${server.name})" ]; then
  mkdir -p ${EVAL_DIR}/.prev/${RUN_NONCE} && mv ${EVAL_DIR}/${server.name} ${EVAL_DIR}/.prev/${RUN_NONCE}/${server.name} &&
  echo "ARCHIVED ${EVAL_DIR}/.prev/${RUN_NONCE}/${server.name}"
fi
if ls ${RAW_GLOB(server.name)} >/dev/null 2>&1; then
  mkdir -p ${EVAL_DIR}/.prev/${RUN_NONCE}/${server.name}-stale-raw && mv ${RAW_GLOB(server.name)} ${EVAL_DIR}/.prev/${RUN_NONCE}/${server.name}-stale-raw/
fi
mkdir -p ${EVAL_DIR}/${server.name} && ls -A ${EVAL_DIR}/${server.name} | wc -l
Return archived_to: the path printed after "ARCHIVED", or "" if no ARCHIVED line was printed. Return entries_left: the number printed last.`,
      {
        label: `archive:${server.name}`,
        phase: 'Generate',
        model: MODELS.mechanical,
        schema: {
          type: 'object',
          properties: {
            archived_to:  { type: 'string' },
            entries_left: { type: 'number' },
          },
          required: ['archived_to', 'entries_left'],
        },
      }
    )
    if (archive?.entries_left !== 0) {
      throw new Error(`${EVAL_DIR}/${server.name}/ is not empty after archiving (${JSON.stringify(archive)})`)
    }
    if (archive.archived_to) log(`[${server.name}] Previous artifacts archived to ${archive.archived_to}`)
    log(`[${server.name}] Starting generate stage…`)

    const prompt = promptTemplate
      .replace(/\{\{PROJECT_ROOT\}\}/g, PROJECT_ROOT)
      .replace(/\{\{SERVER_NAME\}\}/g, server.name)
      .replace(/\{\{EVAL_DIR\}\}/g, EVAL_DIR)
      .replace(/\{\{MANIFEST\}\}/g, MANIFEST)
      .replace(/\{\{MCP_CONFIG\}\}/g, MCP_CONFIG)
      .replace(/\{\{TRANSPORT\}\}/g, server.transport)
      .replace(/\{\{LAUNCH\}\}/g, server.launch)
      .replace(/\{\{AUTH\}\}/g, server.auth)
      .replace(/\{\{AUTH_NOTES\}\}/g, server.auth_notes)
      .replace(/\{\{RUN_NONCE\}\}/g, RUN_NONCE)
      .replace(/\{\{SEED\}\}/g,
        server.seed && server.seed.length > 0
          ? '\n  - `' + server.seed.join('`\n  - `') + '`'
          : 'none')

    const summary = await agent(prompt, {
      label: `generate:${server.name}`,
      phase: 'Generate',
      model: MODELS.generate,
      schema: {
        type: 'object',
        properties: {
          server:        { type: 'string' },
          tool_count:    { type: 'number' },
          shaped_tools:  { type: 'array', items: { type: 'string' } },
          resource_count:   { type: 'number' },
          shaped_resources: { type: 'array', items: { type: 'string' } },
          verdict_hint:  { type: 'string' },
          notes:         { type: 'string' },
        },
        required: ['server', 'tool_count', 'verdict_hint'],
      },
    })

    log(`[${server.name}] Generate done — ${summary.tool_count ?? '?'} tools, ${summary.resource_count ?? 0} resources, verdict: ${summary.verdict_hint ?? '?'}`)

    // The skill writes raw probe payloads to the CWD (the project root), whatever the data
    // root is. They can hold private data, so move them under the data root with the run
    // they belong to; both roots ignore *.probe-raw.json.
    const sweep = await agent(
      `Run exactly this in the project root, then report:
if ls ${RAW_GLOB(server.name)} >/dev/null 2>&1; then mv ${RAW_GLOB(server.name)} ${EVAL_DIR}/${server.name}/; fi
ls ${RAW_GLOB(server.name)} 2>/dev/null | wc -l
Return left_in_root: the number printed.`,
      {
        label: `sweep-raw:${server.name}`,
        phase: 'Generate',
        model: MODELS.mechanical,
        schema: {
          type: 'object',
          properties: { left_in_root: { type: 'number' } },
          required: ['left_in_root'],
        },
      }
    )
    if (sweep?.left_in_root !== 0) {
      log(`[${server.name}] WARNING: raw probe payloads still in the project root (${JSON.stringify(sweep)})`)
    }
    return { server, summary }
  },

  // Stage 2: Verify + Runner (via eval-kit commands)
  async ({ server, summary }) => {
    log(`[${server.name}] Starting verify/runner stage…`)

    const verifyRunner = await agent(
      `Do these two steps in the project root (your current working directory):

1. Run: ${EVAL_KIT} verify ${server.name}
   Capture its stdout and exit code.

2. Generate the sample runner by invoking the **mcp-client-kit:generate-mcp-runner** skill
   via the Skill tool. Tell the skill:
   - Artifacts are in ${EVAL_DIR}/${server.name}/ (${server.name}.py, ${server.name}.shapes.json,
     ${server.name}.verify.json).
   - Write the runner to ${EVAL_DIR}/${server.name}/run.py.
   - Transport ${server.transport}, auth ${server.auth}, launch/URL: ${server.launch}.
   - Read-only tools and resource accessors only (reading a resource never changes the
     server); do NOT auto-run the generated script.
   Let the skill select tools, pick real args from verify.json, emit one call per probed
   discriminator variant, and validate the output statically (ast/py_compile).
   run.py must be written by this invocation. If one already exists, overwrite it —
   never keep a file because it "already looks right".

Return a JSON object with these fields:
- verified: true if verify exited 0, false otherwise
- runner_generated: true only if ${EVAL_DIR}/${server.name}/run.py was written by this invocation and is statically valid, false otherwise
- verify_output: the stdout from the verify command (first 500 chars)`,
      {
        label: `verify:${server.name}`,
        phase: 'Verify',
        model: MODELS.verify,
        schema: {
          type: 'object',
          properties: {
            verified:         { type: 'boolean' },
            runner_generated: { type: 'boolean' },
            verify_output:    { type: 'string' },
          },
          required: ['verified', 'runner_generated'],
        },
      }
    )

    log(`[${server.name}] Verify done — verified=${verifyRunner.verified}, runner=${verifyRunner.runner_generated}`)
    return { server, summary, verifyRunner }
  },

  // Stage 3: Analyze — run session-analyzer on the generate agent's transcript
  async ({ server, summary, verifyRunner }) => {
    log(`[${server.name}] Starting analyze stage…`)

    const analyzePrompt = `You are running the session-analyzer skill on the eval agent transcript for server "${server.name}".

**Locating the transcript.** You must analyze the transcript of this run's
\`generate:${server.name}\` subagent — and only that one. Identify it exactly like this:
1. Search this project's workflow transcripts:
   \`~/.claude/projects/${PROJECT_SLUG}/*/subagents/workflows/wf_*/agent-*.jsonl\`
2. Keep only files containing this run's unique id (use \`grep -lF\`), which no other
   \`/run-eval\` run has:
   \`${RUN_NONCE}\`
3. Of those, keep only files containing this exact single-line marker, which appears only in
   the generate agent's prompt:
   \`skill for the **${server.name}** MCP server\`
4. Exclude any remaining file that also contains the string \`Locating the transcript\` — that
   is your OWN transcript and any retry of it (this very instruction carries both the run id
   and the marker, so your transcript self-matches; expected). Do NOT filter on the string
   \`session-analyzer\`: every subagent transcript carries it in the skill roster, so it
   excludes everything.
5. Exactly one file must remain: the generate transcript. Do not rank candidates by
   modification time and do not guess — the run id in step 2 already pins the correct run,
   so anything left over is a genuine ambiguity. If ZERO remain, STOP: do not widen the
   search, and do not fall back to files that merely mention \`${EVAL_DIR}/${server.name}/\` (the
   verify agent's transcript matches that too, and analyzing it attributes harness actions to
   the skill under test). (A \`resumeFromRunId\` continuation reuses the same run id and
   this search spans every session directory in the project, so the original run's generate
   transcript is normally still found — a resumed run should analyze normally. Zero matches
   there means the original \`wf_*\` directory is gone.)
Never ask the agent for its session ID — it cannot know its own transcript path.

**Ground truth — read what exists, predict nothing.** The verify stage has already run for this
server, so its artifacts are on disk before you start:
- \`${EVAL_DIR}/${server.name}/result.json\` — the authoritative verifier outcome. Never describe check
  results from memory or inference; quote this file.
${verifyRunner?.runner_generated
  ? `- \`${EVAL_DIR}/${server.name}/run.py\` — the sample runner. It is generated by the **harness's** verify
  stage, not by the generate-mcp-wrappers skill, so its absence from the skill run is expected and
  is not a finding.`
  : `- \`${EVAL_DIR}/${server.name}/run.py\` was **not** produced: the harness's runner stage failed or was
  skipped this run. Do not read it and do not invent its contents. Runner generation belongs to the
  harness, not to the generate-mcp-wrappers skill, so record this as a harness-side gap — never as a
  skipped skill step.`}

**Attribution.** The skill under test is loaded from the path printed by:
\`uv run python -c "from eval_harness.versions import runtime_versions; print(runtime_versions()['skill_path'])"\`
Read \`skills/generate-mcp-wrappers/SKILL.md\` under that path and attribute each action to a
concrete skill step by reading it, rather than inferring attribution from \`skills_in_context\`.

**Duration.** One run gets one number. Quote the \`Duration\` from the \`## Run Metadata\` block of
\`${EVAL_DIR}/${server.name}/session-overview.md\` — the generate agent brackets its whole run with
\`date +%s\`, so that value is authoritative. Do not derive a second span from transcript
timestamps and do not report both.

Use the session-analyzer skill to analyze what happened in the generate-mcp-wrappers skill run for "${server.name}".
Write the analysis to ${EVAL_DIR}/${server.name}/session-analyzer.md.
The analysis should cover: tool calls made, stages executed, decisions made, any errors/retries, approximate token usage.

For reference, the verify stage reported: verified=${verifyRunner?.verified}, runner_generated=${verifyRunner?.runner_generated}.

When done, return "DONE: ${EVAL_DIR}/${server.name}/session-analyzer.md written"

If you could not identify the generate transcript with confidence, do NOT analyze any other
file. Write ${EVAL_DIR}/${server.name}/session-analyzer.md containing only a
"## Transcript Not Identified" section explaining what you searched and what matched, and
return "FAILED: transcript not identified for ${server.name}".`

    const analyzeOk = (r) =>
      Boolean(r) && !r.includes('API Error') && !r.includes('Please run /login') && r.includes('DONE:')

    let analyzeResult = await agent(analyzePrompt, { label: `analyze:${server.name}`, phase: 'Analyze', model: MODELS.analyze })
    if (!analyzeOk(analyzeResult)) {
      log(`[${server.name}] Analyze failed — retrying once…`)
      analyzeResult = await agent(analyzePrompt, { label: `analyze:${server.name}:retry`, phase: 'Analyze', model: MODELS.analyze })
    }

    // A silently-failed analyze stage is worse than a loud one: the narrative and synthesis
    // stages downstream would otherwise present a missing analysis as a completed one.
    const analyzed = analyzeOk(analyzeResult)
    if (analyzed) {
      log(`[${server.name}] Analyze done`)
    } else {
      const reason = typeof analyzeResult === 'string' && analyzeResult.includes('FAILED:')
        ? 'transcript not identified'
        : 'no DONE marker returned'
      log(`[${server.name}] Analyze FAILED after retry (${reason}) — session-analyzer.md is missing or a stub`)
    }
    return { server, summary, verifyRunner, analyzed }
  }

)

// ── Phase 3: Synthesize — per-server narrative + cross-server synthesis ──────

phase('Synthesize')

const completed = results.filter(Boolean)
const successCount = completed.length
log(`Pipeline complete — ${successCount}/${servers.length} servers succeeded`)

const unanalyzed = completed.filter(r => !r.analyzed).map(r => r.server.name)
if (unanalyzed.length > 0) {
  log(`WARNING: ${unanalyzed.length} server(s) have no usable session analysis: ${unanalyzed.join(', ')}`)
}
log('Generating per-server narrative fragments…')

await pipeline(
  completed,
  async ({ server, analyzed }) => {
    await agent(
      `${analyzed ? '' : `NOTE: the session analysis for this server FAILED — ${EVAL_DIR}/${server.name}/session-analyzer.md is absent or a "Transcript Not Identified" stub. Say so in one sentence in the narrative and do not infer how the skill executed.

`}Read these two files:
- ${EVAL_DIR}/${server.name}/session-overview.md
- ${EVAL_DIR}/${server.name}/result.json

Write a concise 4–8 sentence narrative fragment to ${EVAL_DIR}/${server.name}/narrative.md covering:
- How many tools the server exposes and how many were probed
- Which modes were hit and the key reason (e.g. "all tools returned unstructured text → Mode A only")
- Any notable errors or recovery (one sentence max)
- Any Path-E/F guard decisions made
- Overall assessment

Do not copy large blocks from session-overview.md — synthesize.
Return "DONE: ${EVAL_DIR}/${server.name}/narrative.md written" when complete.`,
      { label: `narrative:${server.name}`, phase: 'Synthesize', model: MODELS.narrative }
    )
  }
)

log('Generating cross-server synthesis…')
await agent(
  `Read ${REPORT} (the mechanical matrix) and all ${EVAL_DIR}/*/narrative.md files that exist.

**Scope rule — no unverified harness claims.** The narratives describe servers, not the harness.
Any statement about what the eval harness itself does or cannot do (verify.py checks, skip
reasons, report rendering) must be read out of \`eval_harness/\` source before you write it, and
cited as \`file:line\`. If you cannot cite it, do not write it — a stale harness limitation
carried over from an earlier run has repeatedly become the report's top "next step" after the
code was already fixed. Prefer server-side observations; leave harness gaps to
the dated ${FIXES_DIR}/FIXES-eval-kit-<YYYY-MM-DD>.md reports.

Write a cross-server synthesis to ${EVAL_DIR}/_synthesis.md covering:
1. **Overall verdict** (1–2 sentences): how well the generate-mcp-wrappers skill performed across all servers
2. **Mode coverage gaps**: which servers hit only Mode A when richer probing could have yielded B/C; explain why
3. **Known issues**: recurring errors or patterns across servers
4. **Next steps**: the 2–3 highest-value improvements to pursue

Keep it under 400 words. Return "DONE: ${EVAL_DIR}/_synthesis.md written" when complete.`,
  { label: 'synthesize', phase: 'Synthesize', model: MODELS.synthesize }
)

// ── Phase 4: Report ──────────────────────────────────────────────────────────

phase('Report')

const reportResult = await agent(
  `Run this command in the project root (your current working directory):

  ${EVAL_KIT} report --with-narrative

This generates ${REPORT} from all result.json files with narrative fragments spliced in.
Return the first 30 lines of the generated report file at ${REPORT}.`,
  { label: 'report', phase: 'Report', model: MODELS.mechanical }
)

log(`Report generated: ${REPORT}`)
log(reportResult)

return {
  servers_evaluated: successCount,
  servers_unanalyzed: unanalyzed,
  results: completed.map(r => ({
    server:       r.server.name,
    verdict_hint: r.summary?.verdict_hint || 'unknown',
    verified:     r.verifyRunner?.verified || false,
    analyzed:     r.analyzed || false,
  })),
}
