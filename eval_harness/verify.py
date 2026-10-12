"""Deterministic verifier for mcp-client-kit-eval: runs 5 checks on a server's
generated artifacts and writes result.json.

Checks:
  1. ast          — generated .py parses without SyntaxError
  2. signatures   — return-type annotations match shapes.json contracts
  3. idempotency  — render_module() is deterministic (offline; real schemas when on disk)
  4. pii          — shapes.json probed_args and resource URI keys contain no PII-like values
  5. roundtrip    — live call returns typed dict (requires creds + non-mutating tool,
                    falling back to a shaped resource accessor)

Every result also carries a "versions" stamp (engine + skill ref) so runs stay
comparable across mcp-client-kit releases.
"""

from __future__ import annotations

import ast
import json
import os
import re
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from eval_harness.manifest import ServerSpec
from eval_harness.versions import runtime_versions

# ── Result types ─────────────────────────────────────────────────────────────


@dataclass
class CheckResult:
    name: str
    status: Literal["pass", "fail", "skip"]
    detail: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


def pass_(name: str, detail: str = "") -> CheckResult:
    return CheckResult(name=name, status="pass", detail=detail)


def fail_(name: str, detail: str, extra: dict[str, Any] | None = None) -> CheckResult:
    return CheckResult(name=name, status="fail", detail=detail, extra=extra or {})


def skip_(name: str, reason: str) -> CheckResult:
    return CheckResult(name=name, status="skip", detail=reason)


# ── PII patterns ──────────────────────────────────────────────────────────────

_RE_EMAIL = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
_RE_LONG_NUM = re.compile(r"\b\d{8,}\b")
_RE_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)
# Exactly 32, word-bounded: Notion-style dashless ids match, a 40-char sha does not.
_RE_UUID_DASHLESS = re.compile(r"\b[0-9a-f]{32}\b", re.IGNORECASE)
_RE_HOME_PATH = re.compile(r"/(?:Users|home)/[^/\s]+")
_RE_PUBLIC_ID = re.compile(r"\b(?:pmid|pmc|doi|arxiv|isbn|orcid):\S+", re.IGNORECASE)

# Mutating verbs — tool names containing any of these are considered mutating
_MUTATING_VERBS = {
    "create",
    "update",
    "delete",
    "remove",
    "send",
    "write",
    "post",
    "patch",
    "put",
    "cancel",
    "approve",
    "submit",
    "assign",
    "push",
    "merge",
    "fork",
}

# shapes.json holds resource entries beside the tool entries (mcp-client-kit >= 0.11.0),
# keyed by a static URI or a template string instead of a tool name.
_RESOURCE_KINDS = ("resource", "resource_template")


def _is_resource_entry(key: str, entry: Any) -> bool:
    """Whether a shapes.json entry types a resource accessor rather than a tool.

    Mirrors mcpgen.codegen._is_resource_entry (private there): `kind` decides,
    falling back to a `:` in the key, since URIs always carry one and MCP tool
    names should not.
    """
    return (isinstance(entry, dict) and entry.get("kind") in _RESOURCE_KINDS) or ":" in key


def _split_entries(shapes: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Split shapes.json into (tool entries, resource entries), preserving order."""
    tools: dict[str, Any] = {}
    resources: dict[str, Any] = {}
    for key, entry in shapes.items():
        (resources if _is_resource_entry(key, entry) else tools)[key] = entry
    return tools, resources


# ── Unobserved shapes ─────────────────────────────────────────────────────────

# Values of a shapes entry's `_probe_status`: why no probe observed its shape. These are
# the generate-mcp-wrappers skill's `## unprobed` causes, verbatim and in its order, so
# the overview and the shapes file share one vocabulary. `_probe_status` is an eval-kit
# convention — mcpgen never reads it — and an optional `_probe_detail` string carries the
# evidence (the blocking arg, the quoted entitlement class, the printed error line).
PROBE_CAUSES = (
    "id-gated",
    "entitlement-gated",
    "empty store",
    "tool error",
    "timeout",
    "inconclusive",
)

# Causes where the environment, not the skill, kept a shape from being observed: an id
# only a mutating tool mints, a plan the account lacks, a store holding no records. Such
# entries are left out of checking without turning the check into a gap. Every other
# cause, an unrecognized value included, is a gap.
_NA_CAUSES = frozenset({"id-gated", "entitlement-gated", "empty store"})

# Detail prefixes for the two classes. The gap prefix is in _GAP_SKIP_PREFIXES; the N/A
# one is not, and also heads a passing check's detail to say what it left out.
_UNOBSERVED_GAP = "probe_unobserved"
_UNOBSERVED_NA = "probe_env_blocked"


def _unobserved(shape: Any) -> str | None:
    """The cause an entry records for never being observed, or None if it was observed.

    Any truthy `_probe_status` marks the shape unobserved. A value outside PROBE_CAUSES
    is returned as written, and classifies as a gap, like `inconclusive`.
    """
    status = shape.get("_probe_status") if isinstance(shape, dict) else None
    if not status:
        return None
    return status if isinstance(status, str) else json.dumps(status)


def _unobserved_entries(shapes: dict[str, Any]) -> dict[str, str]:
    """Every unobserved entry of *shapes*, key -> cause."""
    return {key: cause for key, entry in shapes.items() if (cause := _unobserved(entry))}


def _is_gap_cause(cause: str) -> bool:
    return cause not in _NA_CAUSES


def _describe_unobserved(entries: dict[str, str]) -> str:
    """`<cause>: <key>, <key>; <cause>: <key>` — deterministic for identical input.

    Causes follow PROBE_CAUSES; unrecognized ones come after, sorted and marked. Keys
    are sorted within each cause.
    """
    by_cause: dict[str, list[str]] = {}
    for key, cause in entries.items():
        by_cause.setdefault(cause, []).append(key)
    rank = {cause: i for i, cause in enumerate(PROBE_CAUSES)}
    ordered = sorted(by_cause, key=lambda c: (rank.get(c, len(PROBE_CAUSES)), c))
    return "; ".join(
        f"{c if c in rank else f'{c!r} (unrecognized)'}: {', '.join(sorted(by_cause[c]))}"
        for c in ordered
    )


def _unobserved_detail(prefix: str, entries: dict[str, str], what: str) -> str:
    return f"{prefix}: {len(entries)} shape(s) {what} — {_describe_unobserved(entries)}"


# ── Check 1: AST ──────────────────────────────────────────────────────────────


def check_ast(server_py: Path) -> CheckResult:
    """Parse the generated .py; fail on SyntaxError."""
    try:
        content = server_py.read_text(encoding="utf-8")
        ast.parse(content)
        return pass_("ast")
    except SyntaxError as e:
        return fail_("ast", str(e))
    except OSError as e:
        return fail_("ast", f"Could not read file: {e}")


# ── Check 2: Signatures ───────────────────────────────────────────────────────


def _sanitize_tool_name(name: str) -> str:
    """The Python function name codegen gives a tool (replicates codegen.sanitize)."""
    import keyword  # noqa: PLC0415

    sanitized = re.sub(r"\W", "_", name)
    if not sanitized or sanitized[0].isdigit():
        sanitized = "_" + sanitized
    if keyword.iskeyword(sanitized):
        sanitized += "_"
    return sanitized


def _normalize_type(expr: str) -> str:
    """Canonical spelling of a type expression, so `dict[str,int]` equals `dict[str, int]`."""
    try:
        return ast.unparse(ast.parse(expr, mode="eval").body)
    except SyntaxError:
        return expr


@dataclass
class _ModuleIndex:
    """Top-level defs and TypedDict models of a generated module, from its AST."""

    # Every def of a name in source order: @overload stubs first, the implementation last.
    functions: dict[str, list[ast.AsyncFunctionDef | ast.FunctionDef]]
    # Model name -> {field: normalized type}.
    models: dict[str, dict[str, str]]


def _index_module(tree: ast.Module) -> _ModuleIndex:
    functions: dict[str, list[ast.AsyncFunctionDef | ast.FunctionDef]] = {}
    models: dict[str, dict[str, str]] = {}
    for node in tree.body:
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
            functions.setdefault(node.name, []).append(node)
        elif isinstance(node, ast.ClassDef) and any(
            ast.unparse(base) == "TypedDict" for base in node.bases
        ):
            models[node.name] = {
                stmt.target.id: _normalize_type(ast.unparse(stmt.annotation))
                for stmt in node.body
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
            }
    return _ModuleIndex(functions, models)


def _is_overload(fn: ast.AsyncFunctionDef | ast.FunctionDef) -> bool:
    return any(ast.unparse(d) in ("overload", "typing.overload") for d in fn.decorator_list)


def _model_problem(
    index: _ModuleIndex, annotation: str, return_model: str, container: Any, fields: Any
) -> str | None:
    """Why *annotation* does not return the model a shapes entry declares, or None.

    The model may carry a `_N` suffix: codegen renames a model whose name collides
    with a different field set and annotates the entry that caused the rename with
    the new name. The contract is the field set, so that is what is compared.
    """
    inner = annotation
    if container == "list":
        m = re.fullmatch(r"list\[(.+)\]", annotation)
        if m is None:
            return f"returns '{annotation}', expected list[{return_model}]"
        inner = m.group(1)
    if not re.fullmatch(rf"{re.escape(return_model)}(_\d+)?", inner):
        return f"returns '{annotation}', expected model {return_model}"
    if inner not in index.models:
        return f"returns '{annotation}' but the module defines no TypedDict {inner}"
    declared = {k: _normalize_type(v) for k, v in (fields or {}).items() if isinstance(v, str)}
    if index.models[inner] != declared:
        return (
            f"returns {inner}, whose fields {index.models[inner]} differ from "
            f"the shapes entry's {declared}"
        )
    return None


def _signature_problems(
    key: str, shape: dict[str, Any], src: str, index: _ModuleIndex
) -> list[str]:
    """Problems with the generated function one shapes entry types."""
    if _is_resource_entry(key, shape):
        found = _find_accessor(src, key, shape.get("kind"))
        fn_name = found[0] if found else None
    else:
        fn_name = key if key in index.functions else _sanitize_tool_name(key)
    defs = index.functions.get(fn_name or "")
    if not defs:
        # codegen drops an entry that matches nothing it listed (a retired tool,
        # a mistyped resource key) and says so only on stderr.
        return [f"{key}: no generated function — the entry was not applied"]

    impl = defs[-1]
    impl_ret = ast.unparse(impl.returns) if impl.returns is not None else ""
    variants = shape.get("variants")
    if shape.get("discriminator") and isinstance(variants, dict):
        overload_rets = [ast.unparse(d.returns) for d in defs if _is_overload(d) and d.returns]
        # Codegen reads the container from the entry, never from a variant, and wraps
        # every overload in it.
        container = shape.get("return_container")
        problems: list[str] = []
        for value, variant in variants.items():
            model = variant.get("return_model") if isinstance(variant, dict) else None
            if model is None:
                continue
            reasons = [
                _model_problem(index, ret, model, container, variant.get("fields"))
                for ret in overload_rets
            ]
            if all(r is not None for r in reasons):
                problems.append(f"{key}: no @overload returns {model} for variant {value!r}")
        return problems

    return_model = shape.get("return_model")
    if return_model is None:
        if impl_ret != "Any":
            return [f"{key}: untyped entry, but {fn_name} returns '{impl_ret}' instead of Any"]
        return []
    problem = _model_problem(
        index, impl_ret, return_model, shape.get("return_container"), shape.get("fields")
    )
    return [f"{key}: {fn_name} {problem}"] if problem else []


def check_signatures(server_py: Path, shapes_json: Path) -> CheckResult:
    """Verify each shapes.json entry against the return annotation of its own function.

    Every entry is matched to the function it types — a tool wrapper by name, a
    resource accessor by its `Resource:` docstring line — and that function's
    annotation must name a TypedDict whose fields are the entry's, `list[...]` of
    one when the entry says so, or `Any` for an untyped entry. Discriminated
    entries need one @overload per typed variant. Matching per function rather
    than searching the whole file keeps one entry's annotation from vouching for
    another's.

    An unobserved entry (`_probe_status` set) is never validated: its shape is
    unknown. One whose cause is a gap skips the whole check as a gap; N/A causes
    only drop their own entries, and a pass says which.
    """
    try:
        source = server_py.read_text(encoding="utf-8")
    except OSError as e:
        return fail_("signatures", f"Could not read file: {e}")

    try:
        shapes: dict[str, Any] = json.loads(shapes_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        return skip_("signatures", f"Could not load shapes.json: {e}")

    unobserved = _unobserved_entries(shapes)
    if any(_is_gap_cause(cause) for cause in unobserved.values()):
        return skip_(
            "signatures", _unobserved_detail(_UNOBSERVED_GAP, unobserved, "never observed")
        )

    try:
        index = _index_module(ast.parse(source))
    except SyntaxError as e:
        return fail_("signatures", f"module does not parse: {e}")

    failures: list[str] = []
    for key, shape in shapes.items():
        if isinstance(shape, dict) and key not in unobserved:
            failures.extend(_signature_problems(key, shape, source, index))

    # Check imports when return models are present
    if index.models:
        if "from __future__ import annotations" not in source:
            failures.append("missing 'from __future__ import annotations'")
        if "TypedDict" not in source:
            failures.append("missing TypedDict in imports")

    if failures:
        return fail_("signatures", "; ".join(failures), extra={"failures": failures})
    if unobserved:
        return pass_("signatures", _unobserved_detail(_UNOBSERVED_NA, unobserved, "excluded"))
    return pass_("signatures")


# ── Check 3: Idempotency ──────────────────────────────────────────────────────


@dataclass
class _RenderInput:
    """Everything render_module() takes from a server's listing, plus a source label."""

    tools: list[dict[str, Any]]
    # None means "not listed" (a manifest written before resources were tracked),
    # which render_module treats differently from an empty listing.
    resources: list[dict[str, Any]] | None
    resource_templates: list[dict[str, Any]] | None
    label: str


def _manifest_section(
    payload: dict[str, Any], section: str, key_field: str
) -> list[dict[str, Any]] | None:
    """Rebuild a manifest resource section (keyed by URI or template) as a listing.

    The key field is set last for the same reason "name" is on tools: a meta
    block carrying its own conflicting key must not re-key the entry.
    """
    raw = payload.get(section)
    if not isinstance(raw, dict):
        return None
    return [{**meta, key_field: key} for key, meta in raw.items() if isinstance(meta, dict)]


def _resource_label(render: _RenderInput) -> str:
    """Suffix naming the resource listing rendered, empty when there was none."""
    n_static = len(render.resources or [])
    n_tpl = len(render.resource_templates or [])
    if not (n_static or n_tpl):
        return ""
    return f" + {n_static} resource(s), {n_tpl} template(s)"


def _idempotency_tools(server: str, shapes_json: Path, shapes_data: dict[str, Any]) -> _RenderInput:
    """Listing to render for the idempotency check, plus a label for the source.

    Prefers the real ``tools/list`` payload saved next to the shapes as
    ``<server>.mcpgen.json`` — parameter rendering, ``Literal[...]`` enum emission
    and default ordering only get exercised when the schemas carry actual
    properties. The same manifest carries the ``resources`` and
    ``resource_templates`` sections, so resource accessors are rendered too.
    Falls back to property-less stubs when that file is missing, and reports which
    input was used so a degraded run is visible in result.json.
    """
    mcpgen_json = shapes_json.parent / f"{server}.mcpgen.json"
    degraded: str
    if not mcpgen_json.exists():
        degraded = f"no {mcpgen_json.name} on disk"
    else:
        try:
            payload = json.loads(mcpgen_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            degraded = f"{mcpgen_json.name} present but unusable ({type(e).__name__})"
            payload = None

        raw_tools = payload.get("tools") if isinstance(payload, dict) else None
        if isinstance(payload, dict) and isinstance(raw_tools, dict) and raw_tools:
            # "name" is set last so a payload that carries its own conflicting
            # "name" key cannot rename the tool out from under the shapes.
            tools = [
                {**spec, "name": name} for name, spec in raw_tools.items() if isinstance(spec, dict)
            ]
            if tools:
                render = _RenderInput(
                    tools=tools,
                    resources=_manifest_section(payload, "resources", "uri"),
                    resource_templates=_manifest_section(
                        payload, "resource_templates", "uriTemplate"
                    ),
                    label="",
                )
                label = f"real tool schemas from {mcpgen_json.name}" + _resource_label(render)
                dropped = len(raw_tools) - len(tools)
                if dropped:
                    # Silently skipping these would overstate what the check covered.
                    label += f" ({dropped} malformed tool spec(s) skipped)"
                render.label = label
                return render
            degraded = f"{mcpgen_json.name} present but unusable (no dict-valued tool specs)"
        else:
            # payload is None only when the read/parse above already set `degraded`.
            if payload is not None:
                what = "empty 'tools' mapping" if raw_tools == {} else "no 'tools' mapping"
                degraded = f"{mcpgen_json.name} present but unusable ({what})"

    tool_entries, resource_entries = _split_entries(shapes_data)
    stub_tools = [
        {"name": k, "inputSchema": {"type": "object", "properties": {}}} for k in tool_entries
    ]
    # A resource entry stands in for its own listing: an untagged one is taken as
    # static, the kind codegen applies it to first.
    stub_templates = [
        {"uriTemplate": k}
        for k, e in resource_entries.items()
        if isinstance(e, dict) and e.get("kind") == "resource_template"
    ]
    template_keys = {t["uriTemplate"] for t in stub_templates}
    stub_statics = [{"uri": k} for k in resource_entries if k not in template_keys]
    render = _RenderInput(
        tools=stub_tools,
        resources=stub_statics or None,
        resource_templates=stub_templates or None,
        label="",
    )
    render.label = f"stub schemas only — {degraded}" + _resource_label(render)
    return render


def check_idempotency(server: str, shapes_json: Path) -> CheckResult:
    """Call render_module() twice on the same input and assert identical output.

    Renders from the server's real tool schemas when they are on disk, falling
    back to property-less stubs otherwise; the pass detail names which was used.
    """
    try:
        import mcpgen.codegen as codegen  # noqa: PLC0415
    except ImportError:
        return skip_("idempotency", "mcpgen not installed — check DISABLED (install to enable)")

    try:
        shapes_data: dict[str, Any] = json.loads(shapes_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        return skip_("idempotency", f"Could not load shapes.json: {e}")

    render = _idempotency_tools(server, shapes_json, shapes_data)
    kwargs: dict[str, Any] = {"shapes": shapes_data}
    # Pass the resource listings only when the input tracks them, so a manifest
    # written before 0.11.0 renders through exactly the call those engines accept.
    if render.resources is not None:
        kwargs["resources"] = render.resources
    if render.resource_templates is not None:
        kwargs["resource_templates"] = render.resource_templates

    try:
        result1 = codegen.render_module(server, render.tools, **kwargs)
        result2 = codegen.render_module(server, render.tools, **kwargs)
    except Exception as e:  # noqa: BLE001
        return fail_("idempotency", f"render_module raised: {e}")

    if result1 == result2:
        return pass_("idempotency", f"offline determinism check ({render.label})")
    return fail_(
        "idempotency",
        "render_module() produced different output on two calls (non-determinism bug)",
    )


# ── Check 4: PII ──────────────────────────────────────────────────────────────


def _is_placeholder(value: str) -> bool:
    """Return True if the string looks like a placeholder (e.g. <example-id>)."""
    return "<" in value and ">" in value


def _is_uniform_hex_run(body: str) -> bool:
    """Return True when body is a single hex character repeated (empty counts)."""
    return len(set(body)) <= 1


def _is_placeholder_uuid(value: str) -> bool:
    """Return True for a synthetic UUID such as 11111111-2222-4333-8444-555555555559.

    Servers that validate their id arguments reject `<example-id>`, so the scrub
    step substitutes syntactically valid UUIDs built from a repeated hex digit per
    group. Allowances: groups 3 and 4 may lead with a forced version/variant nibble,
    and the last group may end with a digit that distinguishes sibling placeholders.
    Real ids are never that uniform.
    """
    groups = value.lower().split("-")
    if len(groups) != 5:
        return False
    for i, group in enumerate(groups):
        body = group[1:] if i in (2, 3) else group[:-1] if i == 4 else group
        if not _is_uniform_hex_run(body):
            return False
    return True


def _is_placeholder_uuid_dashless(value: str) -> bool:
    """Return True for a synthetic dashless 32-hex id such as 00000000...0000.

    Notion-style ids carry no dashes, and the scrub keeps the format its server
    accepts, so the same uniformity rule applies to the run as a whole instead of
    per group. As with the last dashed group, a trailing character may differ to
    distinguish sibling placeholders.
    """
    return _is_uniform_hex_run(value[:-1].lower())


def _find_pii(value: str) -> str | None:
    """Return the first PII-like substring in value, or None if it holds none.

    Two kinds of value are blanked out before the scan, because the remaining
    patterns would trip over digit runs that carry no personal data. Placeholder
    ids are scrub output, excused in both the dashed UUID form and the dashless
    32-hex form servers such as Notion require. Prefixed public ids
    (`pmid:34515826`, `doi:10.1038/...`) are functional bibliographic
    identifiers; only the explicit prefix earns the exemption, so a bare numeric
    id still fails the long-number pattern.
    """
    scrubbed = _RE_PUBLIC_ID.sub(" ", value)
    scrubbed = _RE_UUID.sub(
        lambda m: " " if _is_placeholder_uuid(m.group()) else m.group(), scrubbed
    )
    scrubbed = _RE_UUID_DASHLESS.sub(
        lambda m: " " if _is_placeholder_uuid_dashless(m.group()) else m.group(),
        scrubbed,
    )
    for pattern in (_RE_EMAIL, _RE_LONG_NUM, _RE_UUID, _RE_HOME_PATH):
        m = pattern.search(scrubbed)
        if m:
            return m.group()
    return None


def _scan_for_pii(
    tool_name: str,
    obj: Any,
    path: str,
    findings: list[tuple[str, str, str]],
) -> None:
    """Recursively scan obj for PII-like string values."""
    if isinstance(obj, str):
        if _is_placeholder(obj):
            return
        if _find_pii(obj) is not None:
            preview = obj[:80] + ("..." if len(obj) > 80 else "")
            findings.append((tool_name, path, preview))
            return  # one finding per value is enough
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _scan_for_pii(tool_name, v, f"{path}.{k}" if path else k, findings)
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            _scan_for_pii(tool_name, item, f"{path}[{i}]", findings)


def check_pii(shapes_json: Path) -> CheckResult:
    """Scan probed_args, and resource entry keys, in shapes.json for PII-like values.

    `merge` scrubs probed_args but leaves a resource entry's key alone — changing
    it would break codegen's match — so a static URI that embeds a personal id
    reaches the committed shapes.json verbatim. This check is the only gate on it.
    """
    try:
        shapes: dict[str, Any] = json.loads(shapes_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        return skip_("pii", f"Could not load shapes.json: {e}")

    findings: list[tuple[str, str, str]] = []
    for tool_name, shape in shapes.items():
        if _is_resource_entry(tool_name, shape):
            _scan_for_pii(tool_name, tool_name, "<key>", findings)
        probed_args = shape.get("probed_args", {})
        _scan_for_pii(tool_name, probed_args, "", findings)

    if findings:
        detail_lines = [f"{tool} @ {fpath!r}: {preview!r}" for tool, fpath, preview in findings]
        return fail_(
            "pii",
            f"{len(findings)} PII-like value(s) found in probed_args",
            extra={"findings": detail_lines},
        )
    return pass_("pii")


# ── Check 5: Roundtrip ────────────────────────────────────────────────────────


def _is_mutating(tool_name: str) -> bool:
    name_lower = tool_name.lower()
    return any(verb in name_lower for verb in _MUTATING_VERBS)


# ── Live-call retry ──────────────────────────────────────────────────────────

# A transient vendor hiccup is not a statement about the generated wrapper, but
# a bare `fail_` here reads in EVAL_REPORT.md as "the wrapper does not
# round-trip". Retry the narrow set of causes that are demonstrably the
# vendor's, and nothing else: a 404, a 403 or a TypeError is a real finding and
# must fail on the first attempt.
_RETRY_ATTEMPTS = 3
_RETRY_BACKOFF = (2.0, 5.0)  # seconds before attempt 2, then before attempt 3
_CALL_TIMEOUT = 30  # per attempt, not total
_RETRYABLE_STATUS = frozenset({408, 429, 502, 503, 504})
_STATUS_IN_MESSAGE = re.compile(r"\b(408|429|502|503|504)\b")


def _is_retryable(exc: BaseException) -> bool:
    """True when the exception names a transport fault or a retryable status."""
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int):
        # An exception that carries a status has already answered the question.
        return status in _RETRYABLE_STATUS
    # MCP servers commonly re-raise a vendor failure as a plain RuntimeError
    # whose only record of the status is the message text.
    return bool(_STATUS_IN_MESSAGE.search(str(exc)))


def _call_once(fn: Any, caller: Any, probed_args: dict[str, Any]) -> Any:
    """Run one live call, bounded by _CALL_TIMEOUT, from sync or async context."""
    import asyncio  # noqa: PLC0415

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop is not None and loop.is_running():
        import concurrent.futures  # noqa: PLC0415

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(asyncio.run, fn(caller, **probed_args))
            return future.result(timeout=_CALL_TIMEOUT)
    # Both paths must be bounded, or a hung server hangs the whole verifier.
    return asyncio.run(asyncio.wait_for(fn(caller, **probed_args), _CALL_TIMEOUT))


def _call_with_retry(fn: Any, caller: Any, probed_args: dict[str, Any]) -> tuple[Any, int]:
    """Return (result, attempt_number). Raises the last exception if all fail.

    Only exceptions are retried, so a well-formed result — including an
    error-shaped one — is returned to the shape validation below and never
    re-called.
    """
    import time  # noqa: PLC0415

    for attempt in range(1, _RETRY_ATTEMPTS + 1):
        try:
            return _call_once(fn, caller, probed_args), attempt
        except Exception as e:  # noqa: BLE001, PERF203
            if attempt == _RETRY_ATTEMPTS or not _is_retryable(e):
                # The caller reports how many live calls were actually made;
                # deriving it from the final exception alone would undercount
                # a run whose first attempt was transient and whose second
                # was not.
                e._eval_attempts = attempt  # type: ignore[attr-defined]  # noqa: SLF001
                raise
            time.sleep(_RETRY_BACKOFF[attempt - 1])
    raise AssertionError("unreachable")  # pragma: no cover


_ACCESSOR_LABELS = {"resource": "Resource: ", "resource_template": "Resource template: "}


def _find_accessor(src: str, key: str, kind: Any) -> tuple[str, dict[str, str]] | None:
    """Locate the generated accessor for a resource entry, by its docstring.

    codegen names accessors from the URI and de-duplicates them against tools, so
    the name cannot be derived from the key alone. Every accessor's docstring
    carries a stable `Resource: <uri>` or `Resource template: <template>` line
    instead — the same line generate-mcp-runner finds them by. An entry with no
    `kind` matches either label, as codegen applies it to either.

    Returns the function name and a map from the template's raw variable names to
    the accessor's keyword parameters, read from its `_expand_uri(tpl, {...})`
    call: codegen renames variables that are not usable identifiers
    (`unit.type` -> `unit_type`), and shapes.json keys them by the raw name.
    """
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return None
    labels = (
        [_ACCESSOR_LABELS[kind]] if kind in _ACCESSOR_LABELS else list(_ACCESSOR_LABELS.values())
    )
    wanted = {label + key for label in labels}
    for node in tree.body:
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        doc = ast.get_docstring(node) or ""
        if not wanted.intersection(line.strip() for line in doc.splitlines()):
            continue
        params: dict[str, str] = {}
        for call in ast.walk(node):
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name)
                and call.func.id == "_expand_uri"
                and len(call.args) >= 2
                and isinstance(call.args[1], ast.Dict)
            ):
                for k, v in zip(call.args[1].keys, call.args[1].values, strict=True):
                    if (
                        isinstance(k, ast.Constant)
                        and isinstance(k.value, str)
                        and isinstance(v, ast.Name)
                    ):
                        params[k.value] = v.id
        return node.name, params
    return None


def check_roundtrip(spec: ServerSpec, server_dir: Path, shapes_json: Path) -> CheckResult:
    """Live call: find a shaped non-mutating tool, call it, verify typed return.

    Tools come first. Only when no tool qualifies does a shaped resource entry
    stand in, read live through its generated `read_*` accessor.
    """
    try:
        shapes: dict[str, Any] = json.loads(shapes_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        return skip_("roundtrip", f"Could not load shapes.json: {e}")

    tool_shapes, resource_shapes = _split_entries(shapes)

    # Find a shaped, non-mutating tool
    candidate_name: str | None = None
    candidate_shape: dict[str, Any] | None = None
    for tool_name, shape in tool_shapes.items():
        # An unobserved shape, whatever the cause, invalidates every reading of it,
        # including a return_model inferred from an error body, so it must never be
        # replayed live. Note this check is deliberately narrower than the one in
        # check_signatures: that check validates EVERY shape against the module, so
        # a single gap sinks it; roundtrip only needs ONE trustworthy tool, so an
        # unobserved sibling must not forfeit otherwise-real coverage. The cause is
        # reported below, but only when no healthy candidate survives.
        if _unobserved(shape):
            continue
        if shape.get("return_model") is not None and not _is_mutating(tool_name):
            candidate_name = tool_name
            candidate_shape = shape
            break

    # Fallback: a shaped resource. Reading one never changes the server, so there
    # is no mutating classification to apply; the unobserved rule still holds.
    is_resource = False
    if candidate_name is None:
        for key, shape in resource_shapes.items():
            if _unobserved(shape):
                continue
            if shape.get("return_model") is not None:
                candidate_name, candidate_shape, is_resource = key, shape, True
                break

    if candidate_name is None or candidate_shape is None:
        # Distinguish "nothing to replay by design" from a real coverage gap:
        # a server whose every tool returns prose has no typed return to check,
        # which is the expected terminal state — not a near-miss. Both of the
        # guards below must come first: "by design" and "only mutating" are positive
        # claims about every shape, and neither an empty shapes file nor a shape no
        # probe observed establishes them. A gap cause outranks an N/A one.
        if not shapes:
            return skip_("roundtrip", "shapes_json_empty")
        unobserved = _unobserved_entries(shapes)
        if any(_is_gap_cause(cause) for cause in unobserved.values()):
            return skip_(
                "roundtrip", _unobserved_detail(_UNOBSERVED_GAP, unobserved, "never observed")
            )
        if unobserved:
            return skip_(
                "roundtrip", _unobserved_detail(_UNOBSERVED_NA, unobserved, "never observed")
            )
        # A shaped resource would have been picked above, so only tools remain here.
        if any(shape.get("return_model") is not None for shape in tool_shapes.values()):
            return skip_("roundtrip", "only_mutating_shaped_tools")
        return skip_("roundtrip", "no_shaped_tool_by_design")

    # Check credentials
    if spec.auth_kind == "oauth":
        return skip_("roundtrip", "oauth_not_supported_in_verifier")

    if spec.auth_kind == "bearer":
        env_var = spec.bearer_env_var
        if env_var is None or os.environ.get(env_var) is None:
            var_name = env_var or "UNKNOWN"
            return skip_("roundtrip", f"missing_cred_{var_name}")

    # We have a candidate and (if needed) credentials — attempt the live call
    server_py = server_dir / f"{spec.name}.py"
    try:
        src = server_py.read_text(encoding="utf-8")
    except OSError as e:
        return fail_("roundtrip", f"Could not read generated module: {e}")

    try:
        from mcpgen._bridge import (  # noqa: PLC0415
            McpBridgeCaller,
        )
    except ImportError:
        return skip_("roundtrip", "mcpgen not installed — check DISABLED (install to enable)")

    # Build the caller
    bearer_token: str | None = None
    if spec.auth_kind == "bearer" and spec.bearer_env_var:
        bearer_token = os.environ.get(spec.bearer_env_var)

    # Expand manifest env vars (e.g. CONTEXT7_API_KEY) from the host environment.
    # The MCP SDK only auto-inherits a narrow allowlist to stdio children; keys like
    # API tokens must be passed explicitly.  Drop any key whose ${VAR} reference
    # stayed unresolved (var absent from os.environ) so we never forward a literal
    # placeholder string.  This is a no-op for servers with no env block.
    resolved_env: dict[str, str] | None = None
    if spec.env:
        expanded = {k: os.path.expandvars(v) for k, v in spec.env.items()}
        resolved = {k: v for k, v in expanded.items() if "${" not in v}
        resolved_env = resolved or None

    try:
        if spec.transport == "stdio":
            caller = McpBridgeCaller(cmd=spec.launch, bearer=bearer_token, env=resolved_env)
        else:
            caller = McpBridgeCaller(url=spec.launch, bearer=bearer_token, env=resolved_env)
    except Exception as e:
        return fail_("roundtrip", f"Failed to construct caller: {e}")

    # Load the generated module via exec
    ns: dict[str, Any] = {}
    try:
        exec(compile(src, f"{spec.name}.py", "exec"), ns)  # noqa: S102
    except ImportError as e:
        return skip_("roundtrip", f"generated module has unresolvable imports: {e}")
    except Exception as e:  # noqa: BLE001
        return fail_("roundtrip", f"exec of generated module failed: {e}")

    accessor_params: dict[str, str] = {}
    if is_resource:
        found = _find_accessor(src, candidate_name, candidate_shape.get("kind"))
        if found is None:
            return skip_(
                "roundtrip",
                f"resource accessor for '{candidate_name}' not found in generated module",
            )
        fn_name, accessor_params = found
        fn = ns.get(fn_name)
    else:
        # Find the function corresponding to candidate_name
        # Tool names may be sanitized — try direct name first, then sanitized form
        fn_name = candidate_name
        fn = ns.get(candidate_name)
    if fn is None and not is_resource:
        fn = ns.get(_sanitize_tool_name(candidate_name))

    if fn is None or not callable(fn):
        return skip_(
            "roundtrip",
            f"function '{fn_name}' not found in generated module namespace",
        )

    probed_args = candidate_shape.get("probed_args", {})
    if isinstance(probed_args, list):
        # Multi-probe: several arg-variants were used to surface field variance.
        # Any single variant is a valid live call, so use the first one instead
        # of skipping roundtrip coverage outright.
        probed_args = probed_args[0] if probed_args else {}
    if not isinstance(probed_args, dict):
        return skip_(
            "roundtrip",
            f"probed_args has unexpected type {type(probed_args).__name__}",
        )
    # Prefer real pre-scrub args from a gitignored sidecar when available, so the
    # live call uses values the server accepts instead of <example-*> placeholders.
    verify_args_path = shapes_json.parent / f"{spec.name}.verify.json"
    if verify_args_path.exists():
        try:
            overrides = json.loads(verify_args_path.read_text(encoding="utf-8"))
            override_val = overrides.get(candidate_name) if isinstance(overrides, dict) else None
            if isinstance(override_val, list):
                override_val = override_val[0] if override_val else None
            if isinstance(override_val, dict):
                probed_args = override_val
        except (OSError, json.JSONDecodeError):
            pass  # unreadable sidecar — fall through to placeholder guard
    if any(isinstance(v, str) and _is_placeholder(v) for v in probed_args.values()):
        return skip_("roundtrip", "probed_args_contain_placeholders")
    if is_resource:
        # Resource args are keyed by the template's raw variable names; the
        # accessor takes codegen's (possibly renamed) keyword parameters.
        unmapped = sorted(k for k in probed_args if k not in accessor_params)
        if unmapped:
            return skip_(
                "roundtrip",
                f"resource_args_unmappable: accessor '{fn_name}' has no parameter for {unmapped!r}",
            )
        probed_args = {accessor_params[k]: v for k, v in probed_args.items()}
    return_model: str = candidate_shape["return_model"]
    return_container: str | None = candidate_shape.get("return_container")
    expected_fields: dict[str, Any] = candidate_shape.get("fields", {})

    try:
        result, attempts = _call_with_retry(fn, caller, probed_args)
    except Exception as e:  # noqa: BLE001
        tb = traceback.format_exc()
        return fail_(
            "roundtrip",
            f"live call raised {type(e).__name__}: {e}",
            extra={"traceback": tb, "attempts": getattr(e, "_eval_attempts", 1)},
        )

    # Validate result shape
    if return_container == "list":
        if not isinstance(result, list):
            return fail_(
                "roundtrip",
                f"expected list[{return_model}] but got {type(result).__name__}",
            )
        if result and isinstance(result[0], dict) and expected_fields:
            item = result[0]
            matching = [k for k in expected_fields if k in item]
            if not matching:
                expected = list(expected_fields.keys())
                return fail_(
                    "roundtrip",
                    f"first item in list has none of the expected fields {expected!r}",
                )
    else:
        if isinstance(result, str):
            return fail_(
                "roundtrip",
                f"expected typed dict ({return_model}) but got a string result",
            )
        if isinstance(result, dict) and expected_fields:
            matching = [k for k in expected_fields if k in result]
            if not matching:
                return fail_(
                    "roundtrip",
                    f"result dict has none of the expected fields {list(expected_fields.keys())!r}",
                )

    if is_resource:
        detail = f"live read of resource '{candidate_name}' via '{fn_name}' returned typed result"
    else:
        detail = f"live call to '{candidate_name}' returned typed result"
    if attempts > 1:
        # Keep the flakiness visible without letting it change the verdict.
        detail += f" (succeeded on attempt {attempts})"
    return pass_("roundtrip", detail)


# ── Modes detection ───────────────────────────────────────────────────────────


def _compute_modes_hit(shapes: dict[str, Any] | None) -> list[str]:
    """Determine which eval modes are exercised by the shapes.

    Modes A–D describe tool wrappers; resource entries only ever add R (a typed
    resource accessor). A blob resource stays untyped by design and adds nothing.
    """
    if shapes is None:
        return []

    tool_shapes, resource_shapes = _split_entries(shapes)
    modes: set[str] = set()

    if any(s.get("return_model") is not None for s in resource_shapes.values()):
        modes.add("R")

    if any(s.get("return_model") is None for s in tool_shapes.values()):
        modes.add("A")

    for shape in tool_shapes.values():
        return_model = shape.get("return_model")
        return_container = shape.get("return_container")
        if return_model is not None:
            if return_container == "list":
                modes.add("C")
            else:
                modes.add("B")
        if "discriminator" in shape:
            modes.add("D")

    return sorted(modes)


# ── Main entry point ──────────────────────────────────────────────────────────


# Skip reasons that mean "nothing was established", as opposed to a genuine N/A.
# Absent and unreadable shapes belong here for the same reason an empty one does:
# all three leave the server's return types unknown, and the worse outcome must not
# report the better verdict.
_GAP_SKIP_PREFIXES = (
    "shapes_json_empty",
    f"{_UNOBSERVED_GAP}:",
    # Emitted before `_probe_status` carried a cause; kept so older results classify.
    "probe_inconclusive",
    "no shapes.json found",
    "Could not load shapes.json",
)


def _is_gap_skip(check: CheckResult) -> bool:
    """True when a skip records a coverage gap rather than an expected N/A."""
    return check.status == "skip" and check.detail.startswith(_GAP_SKIP_PREFIXES)


def _write_result(server_dir: Path, result: dict[str, Any]) -> None:
    """Atomically write result.json into a server's eval directory."""
    server_dir.mkdir(parents=True, exist_ok=True)
    result_path = server_dir / "result.json"
    tmp = result_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(result, indent=2), encoding="utf-8")
    tmp.rename(result_path)


def verify_server(spec: ServerSpec, base_dir: Path = Path("eval")) -> dict[str, Any]:
    """Run all 5 checks for a server and write result.json.

    Returns the result dict.
    """
    server_dir = base_dir / spec.name
    server_py = server_dir / f"{spec.name}.py"
    shapes_json = server_dir / f"{spec.name}.shapes.json"

    # If generated file doesn't exist at all — early error return
    if not server_py.exists():
        result: dict[str, Any] = {
            "server": spec.name,
            "transport": spec.transport,
            "auth": spec.auth,
            "checks": {},
            "check_details": {},
            "modes_hit": [],
            "verdict": "error",
            "error": "no generated file found",
            "versions": runtime_versions(),
        }
        # The analyze stage is told result.json is authoritative, so the error
        # path must leave one on disk too — not just return it to the caller.
        _write_result(server_dir, result)
        return result

    shapes_present = shapes_json.exists()

    # Run checks
    ast_result = check_ast(server_py)

    if shapes_present:
        sig_result = check_signatures(server_py, shapes_json)
        idem_result = check_idempotency(spec.name, shapes_json)
        pii_result = check_pii(shapes_json)
        rt_result = check_roundtrip(spec, server_dir, shapes_json)
    else:
        sig_result = skip_("signatures", "no shapes.json found")
        idem_result = skip_("idempotency", "no shapes.json found")
        pii_result = skip_("pii", "no shapes.json found")
        rt_result = skip_("roundtrip", "no shapes.json found")

    all_checks = [ast_result, sig_result, idem_result, pii_result, rt_result]

    # Load shapes for modes computation (None if not present)
    shapes_data: dict[str, Any] | None = None
    if shapes_present:
        try:
            shapes_data = json.loads(shapes_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            shapes_data = {}

    modes_hit = _compute_modes_hit(shapes_data)

    # Determine verdict
    if ast_result.status == "fail":
        verdict = "fail"
    else:
        non_skip = [c for c in all_checks if c.status != "skip"]
        if any(c.status == "fail" for c in non_skip):
            verdict = "partial"
        elif any(_is_gap_skip(c) for c in all_checks):
            # Skips are otherwise excluded from the verdict, which is right for a
            # genuine N/A but wrong for a gap: a server whose probes were blocked
            # or whose shapes are empty established nothing, and must not read as
            # a clean pass just because the offline checks had nothing to reject.
            verdict = "partial"
        else:
            verdict = "pass"

    result = {
        "server": spec.name,
        "transport": spec.transport,
        "auth": spec.auth,
        "checks": {c.name: c.status for c in all_checks},
        "check_details": {c.name: c.detail for c in all_checks},
        "modes_hit": modes_hit,
        "verdict": verdict,
        "versions": runtime_versions(),
    }

    _write_result(server_dir, result)

    return result
