"""eval-kit CLI — ties together verify, report, and gen-config."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# ── Emoji helpers ─────────────────────────────────────────────────────────────

_STATUS_ICON = {
    "pass": "✅",
    "fail": "❌",
    "skip": "⏭",
    "error": "⚠️",
}

_VERDICT_ICON = {
    "pass": "✅",
    "partial": "⚠️",
    "fail": "❌",
    "error": "⚠️",
}

# Prefix used by verify.py when mcpgen is absent — rendered with ⚠️ not ⏭
_DISABLED_SKIP_PREFIX = "mcpgen not installed"


# ── Subcommand implementations ────────────────────────────────────────────────


def cmd_verify(args: argparse.Namespace) -> int:
    """eval-kit verify <server>"""
    try:
        from eval_harness.manifest import get_server
        from eval_harness.verify import verify_server
    except ImportError as exc:
        print(f"ImportError: {exc}\nInstall the package first.", file=sys.stderr)
        return 1

    base_dir = Path(args.base_dir)
    manifest_path = Path(args.manifest)

    try:
        spec = get_server(args.server, path=manifest_path)
    except KeyError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Verifying {spec.name}...")

    result = verify_server(spec, base_dir=base_dir)

    checks: dict[str, str] = result.get("checks", {})
    details: dict[str, str] = result.get("check_details", {})

    for check_name, status in checks.items():
        detail = details.get(check_name, "")
        if status == "skip" and detail.startswith(_DISABLED_SKIP_PREFIX):
            icon = "⚠️"
        else:
            icon = _STATUS_ICON.get(status, "?")
        suffix = f"  {detail}" if detail else ""
        print(f"{icon} {check_name:<14} {status}{suffix}")

    verdict = result.get("verdict", "error")
    verdict_icon = _VERDICT_ICON.get(verdict, "?")
    print(f"\nVerdict: {verdict_icon} {verdict}")

    print(f"Written: {base_dir / spec.name / 'result.json'}")

    if verdict == "pass":
        return 0
    if verdict == "error":
        print(f"Warning: verify returned verdict=error for {spec.name}", file=sys.stderr)
        return 0
    # "partial" or "fail"
    return 1


def cmd_manifest(args: argparse.Namespace) -> int:
    """eval-kit manifest [<server>... | all]"""
    from eval_harness.manifest import load_manifest  # noqa: PLC0415

    specs = load_manifest(args.manifest)
    wanted = [name for name in args.servers if name != "all"]
    if wanted:
        known = {spec.name for spec in specs}
        missing = [name for name in wanted if name not in known]
        if missing:
            print(f"Error: server(s) not in {args.manifest}: {', '.join(missing)}", file=sys.stderr)
            return 1
        specs = [spec for spec in specs if spec.name in wanted]
    servers = [
        {
            "name": spec.name,
            "transport": spec.transport,
            "launch": spec.launch,
            "auth": spec.auth,
            "auth_notes": spec.auth_notes,
            "seed": spec.seed,
        }
        for spec in specs
    ]
    print(json.dumps({"servers": servers}, indent=2))
    return 0


def cmd_gen_config(args: argparse.Namespace) -> int:
    """eval-kit gen-config"""
    try:
        from eval_harness.gen_config import write_mcp_config
    except ImportError as exc:
        print(f"ImportError: {exc}\nInstall the package first.", file=sys.stderr)
        return 1

    out_path = write_mcp_config(
        out_path=args.out,
        manifest_path=args.manifest,
    )
    print(f"Config written: {out_path}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    """eval-kit report"""
    try:
        from eval_harness.report import find_results, generate_report
    except ImportError as exc:
        print(f"ImportError: {exc}\nInstall the package first.", file=sys.stderr)
        return 1

    base_dir = Path(args.base_dir)
    out_path = Path(args.out)

    # Count servers for the summary line
    result_paths = find_results(base_dir)
    n_servers = len(result_paths)

    generate_report(base_dir=base_dir, out_path=out_path, with_narrative=args.with_narrative)
    print(f"Report written: {out_path} ({n_servers} servers)")
    return 0


def cmd_check_artifacts(args: argparse.Namespace) -> int:
    """eval-kit check-artifacts"""
    try:
        from eval_harness.check_artifacts import check_artifacts
    except ImportError as exc:
        print(f"ImportError: {exc}\nInstall the package first.", file=sys.stderr)
        return 1

    violations = check_artifacts(
        repo_root=Path(args.repo_root),
        base_dir=args.base_dir,
        manifest=args.manifest,
        report=args.report,
    )

    if not violations:
        print("✅ committed eval artifacts are intact")
        return 0

    for violation in violations:
        print(f"❌ {violation}", file=sys.stderr)
    print(f"\n{len(violations)} violation(s)", file=sys.stderr)
    return 1


def cmd_supports_engine(args: argparse.Namespace) -> int:
    """eval-kit supports-engine"""
    from eval_harness.versions import (  # noqa: PLC0415
        RUN_ENGINE_FLOOR,
        SUPPORTED_ENGINE_FLOOR,
        engine_runnable,
        engine_supported,
        engine_version,
    )

    version = args.version or engine_version()
    if version is None:
        print("❌ no engine version given and mcp-client-kit is not installed", file=sys.stderr)
        return 1
    if args.run:
        floor, ok = RUN_ENGINE_FLOOR, engine_runnable(version)
        why = (
            "agents/server-eval-agent.md relies on `probe` rejecting isError results "
            "and bounding calls with --timeout"
        )
    else:
        floor, ok = SUPPORTED_ENGINE_FLOOR, engine_supported(version)
        why = "no sample under tests/fixtures/engines/ covers its output format"
    if ok:
        print(f"✅ engine {version} is supported (floor {floor})")
        return 0
    from packaging.version import InvalidVersion, Version  # noqa: PLC0415

    try:
        Version(version)
    except InvalidVersion:
        print(f"❌ {version!r} is not a PEP 440 version", file=sys.stderr)
        return 1
    kind = "run" if args.run else "harness"
    print(f"❌ engine {version} is below the {kind} floor {floor}: {why}", file=sys.stderr)
    return 1


def cmd_paths(args: argparse.Namespace) -> int:
    """eval-kit paths"""
    print(json.dumps(args.data_paths.as_dict(), indent=2))
    return 0


def _apply_data_root(args: argparse.Namespace) -> None:
    """Fill every path flag the user left unset from the resolved data root."""
    from eval_harness.paths import resolve  # noqa: PLC0415

    data = resolve(args.data_root)
    args.data_paths = data
    defaults = {
        "base_dir": data.base_dir,
        "manifest": data.manifest,
        "out": data.report if args.command == "report" else data.mcp_config,
    }
    if args.command == "check-artifacts":
        # check-artifacts reads its paths relative to --repo-root; only the root moves.
        if args.repo_root is None:
            args.repo_root = str(data.root)
        return
    for name, value in defaults.items():
        if getattr(args, name, "") is None:
            setattr(args, name, str(value))


# ── Parser ────────────────────────────────────────────────────────────────────


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="eval-kit",
        description="Evaluation harness CLI for mcpgen.",
    )
    parser.add_argument(
        "--data-root",
        default=None,
        metavar="DIR",
        help=(
            "Root of the eval data: servers/servers.toml, eval/<server>/, doc/EVAL_REPORT.md "
            "and .mcp.eval.json live under it. May be a separate git repository. "
            "(default: $EVAL_DATA_ROOT, else the current directory)"
        ),
    )
    sub = parser.add_subparsers(dest="command", metavar="<subcommand>")
    sub.required = True

    # --- verify ---
    p_verify = sub.add_parser("verify", help="Verify a server's generated artifacts.")
    p_verify.add_argument("server", help="Server name (must appear in manifest).")
    p_verify.add_argument(
        "--base-dir",
        default=None,
        metavar="DIR",
        help="Directory where <server>/ folders live (default: <data root>/eval).",
    )
    p_verify.add_argument(
        "--manifest",
        default=None,
        metavar="PATH",
        help="Path to servers.toml manifest (default: <data root>/servers/servers.toml).",
    )

    # --- manifest ---
    p_manifest = sub.add_parser(
        "manifest",
        help="Print servers from the manifest as JSON; exit 1 if a named server is missing.",
    )
    p_manifest.add_argument(
        "servers",
        nargs="*",
        metavar="SERVER",
        help="Server names to print, or 'all' (default: all).",
    )
    p_manifest.add_argument(
        "--manifest",
        default=None,
        metavar="PATH",
        help="Path to servers.toml manifest (default: <data root>/servers/servers.toml).",
    )

    # --- gen-config ---
    p_gen = sub.add_parser(
        "gen-config",
        help="Generate .mcp.eval.json from servers.toml (for mcpgen name resolution).",
    )
    p_gen.add_argument(
        "--manifest",
        default=None,
        metavar="PATH",
        help="Path to servers.toml manifest (default: <data root>/servers/servers.toml).",
    )
    p_gen.add_argument(
        "--out",
        default=None,
        metavar="PATH",
        help="Output JSON path (default: <data root>/.mcp.eval.json).",
    )

    # --- report ---
    p_report = sub.add_parser("report", help="Generate EVAL_REPORT.md from result.json files.")
    p_report.add_argument(
        "--base-dir",
        default=None,
        metavar="DIR",
        help="Directory where <server>/ folders live (default: <data root>/eval).",
    )
    p_report.add_argument(
        "--out",
        default=None,
        metavar="PATH",
        help="Output path for the report (default: <data root>/doc/EVAL_REPORT.md).",
    )
    p_report.add_argument(
        "--with-narrative",
        action="store_true",
        default=False,
        help="Splice per-server narrative.md and _synthesis.md fragments into the report.",
    )

    # --- check-artifacts ---
    p_check = sub.add_parser(
        "check-artifacts",
        help="Check the committed eval artifacts against the repo's invariants.",
    )
    p_check.add_argument(
        "--repo-root",
        default=None,
        metavar="DIR",
        help="Repository root to inspect (default: the data root).",
    )
    p_check.add_argument(
        "--base-dir",
        default="eval",
        metavar="DIR",
        help="Directory where <server>/ folders live, relative to the root (default: eval).",
    )
    p_check.add_argument(
        "--manifest",
        default="servers/servers.toml",
        metavar="PATH",
        help="Manifest path relative to the root (default: servers/servers.toml).",
    )
    p_check.add_argument(
        "--report",
        default="doc/EVAL_REPORT.md",
        metavar="PATH",
        help="Report path relative to the root (default: doc/EVAL_REPORT.md).",
    )

    # --- paths ---
    sub.add_parser("paths", help="Print the resolved data paths as JSON.")

    # --- supports-engine ---
    p_supports = sub.add_parser(
        "supports-engine",
        help="Exit 0 if the harness supports output from an engine version, 1 otherwise.",
    )
    p_supports.add_argument(
        "version",
        nargs="?",
        default=None,
        help="Engine version to check (default: the installed mcp-client-kit).",
    )
    p_supports.add_argument(
        "--run",
        action="store_true",
        default=False,
        help=(
            "Check against the floor for starting a new eval run (RUN_ENGINE_FLOOR) instead of "
            "the floor for judging existing results (SUPPORTED_ENGINE_FLOOR)."
        ),
    )

    return parser


# ── Entry point ───────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command != "supports-engine":
        try:
            _apply_data_root(args)
        except FileNotFoundError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)

    dispatch = {
        "verify": cmd_verify,
        "report": cmd_report,
        "gen-config": cmd_gen_config,
        "manifest": cmd_manifest,
        "check-artifacts": cmd_check_artifacts,
        "paths": cmd_paths,
        "supports-engine": cmd_supports_engine,
    }

    handler = dispatch[args.command]
    code = handler(args)
    sys.exit(code)
