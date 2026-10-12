"""Backward compatibility: the harness at HEAD judges every supported engine format.

`/rerun-eval-at-version` pins the engine and the skill but never the harness, and the
committed corpus mixes engine versions, so today's verifier must still read what older
engines wrote. Each sample under tests/fixtures/engines/<engine>/<server>/ is real
output from that engine (see the README there); its expected.json records what the
harness must report for it. The 0.9.0.dev1 samples take their expectations from the
committed result.json of that run, so they pin what the harness said at the time.

Only the offline checks run here. Roundtrip needs a live server.
"""

import json
import re
from pathlib import Path

import pytest
from packaging.version import Version

from eval_harness.verify import (
    _compute_modes_hit,
    _find_accessor,
    check_ast,
    check_idempotency,
    check_pii,
    check_signatures,
)
from eval_harness.versions import (
    RUN_ENGINE_FLOOR,
    SUPPORTED_ENGINE_FLOOR,
    engine_runnable,
    engine_supported,
    engine_version,
)

ENGINES = Path(__file__).parent / "fixtures" / "engines"
SAMPLES = sorted(p for p in ENGINES.glob("*/*") if p.is_dir())


def _expected(sample: Path) -> dict:
    return json.loads((sample / "expected.json").read_text(encoding="utf-8"))


def _skip_if_engine_too_old(sample: Path) -> None:
    """A sample needs an engine at least as new as the one that wrote it.

    Idempotency re-renders the sample with the installed engine, and a newer format
    (resource sections, say) cannot be rendered by an engine that predates it.
    """
    installed = engine_version()
    if installed is None or Version(installed) < Version(sample.parent.name):
        pytest.skip(f"installed engine {installed} predates sample engine {sample.parent.name}")


@pytest.mark.parametrize("sample", SAMPLES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_offline_checks_match_expected(sample: Path) -> None:
    _skip_if_engine_too_old(sample)
    server = sample.name
    module = sample / f"{server}.py"
    shapes = sample / f"{server}.shapes.json"
    expected = _expected(sample)

    results = [
        check_ast(module),
        check_signatures(module, shapes),
        check_idempotency(server, shapes),
        check_pii(shapes),
    ]
    assert {r.name: r.status for r in results} == expected["checks"]
    assert {r.name: r.detail for r in results} == expected["check_details"]

    shapes_data = json.loads(shapes.read_text(encoding="utf-8"))
    assert _compute_modes_hit(shapes_data) == expected["modes_hit"]


@pytest.mark.parametrize("sample", SAMPLES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_every_listed_resource_has_a_findable_accessor(sample: Path) -> None:
    """Roundtrip's resource fallback finds accessors by docstring; the format must hold.

    Also pins the template-variable map read from `_expand_uri`, against the variables
    the template string itself names.
    """
    server = sample.name
    manifest = json.loads((sample / f"{server}.mcpgen.json").read_text(encoding="utf-8"))
    src = (sample / f"{server}.py").read_text(encoding="utf-8")

    for uri in manifest.get("resources", {}):
        found = _find_accessor(src, uri, "resource")
        assert found is not None, uri
        assert found[1] == {}, uri
    for tpl in manifest.get("resource_templates", {}):
        found = _find_accessor(src, tpl, "resource_template")
        assert found is not None, tpl
        assert set(found[1]) == _template_variables(tpl), tpl


def _template_variables(tpl: str) -> set[str]:
    """Raw variable names in an RFC 6570 template: operator and modifiers stripped."""
    names: set[str] = set()
    for expr in re.findall(r"\{([^}]*)\}", tpl):
        for var in expr.lstrip("+#./;?&").split(","):
            names.add(re.sub(r"(\*|:\d+)$", "", var.strip()))
    return names


def test_floor_is_backed_by_the_oldest_sample() -> None:
    """The floor claims support exactly as far back as a sample proves it."""
    engines = sorted({p.parent.name for p in SAMPLES}, key=Version)
    assert engines, "no engine samples found"
    assert engines[0] == SUPPORTED_ENGINE_FLOOR


def test_every_sample_engine_is_supported() -> None:
    for sample in SAMPLES:
        assert engine_supported(sample.parent.name), sample
        assert _expected(sample)["engine"] == sample.parent.name, sample


@pytest.mark.parametrize(
    ("version", "supported"),
    [
        ("0.8.0", False),
        ("0.9.0.dev0", False),
        (SUPPORTED_ENGINE_FLOOR, True),
        ("0.9.0", True),
        ("0.11.0.dev1", True),
        ("not-a-version", False),
    ],
)
def test_engine_supported(version: str, supported: bool) -> None:
    assert engine_supported(version) is supported


def test_run_floor_is_never_below_the_judging_floor() -> None:
    """A run the harness may start is one whose output it can also judge."""
    assert Version(RUN_ENGINE_FLOOR) >= Version(SUPPORTED_ENGINE_FLOOR)


@pytest.mark.parametrize(
    ("version", "runnable"),
    [
        ("0.11.0.dev1", False),
        (RUN_ENGINE_FLOOR, True),
        ("0.11.0", True),
        ("not-a-version", False),
    ],
)
def test_engine_runnable(version: str, runnable: bool) -> None:
    assert engine_runnable(version) is runnable


@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (["0.11.0.dev1"], 0),
        (["--run", "0.11.0.dev1"], 1),
        (["--run", RUN_ENGINE_FLOOR], 0),
    ],
)
def test_supports_engine_run_flag(argv: list[str], code: int) -> None:
    """Judging an older engine's output stays allowed; running it does not."""
    from eval_harness.cli import main

    with pytest.raises(SystemExit) as exc:
        main(["supports-engine", *argv])
    assert exc.value.code == code
