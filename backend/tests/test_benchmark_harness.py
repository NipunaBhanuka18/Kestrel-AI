"""Benchmark harness (W2.5-01): manifest schema, scoring, metrics, runner, the real-pipeline adapter, and the
local git fixture suite (``kestrel-local-v1``).

Everything here is offline. The adapter tests drive the real LangGraph pipeline against the existing
GitHub / Gemini / E2B fakes from ``conftest.py``; the local-suite tests build the 20 fixture repositories into a
temporary directory and check their SHAs, labels, and wiring.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.harness import (  # noqa: E402
    DEFAULT_PRICING,
    build_report,
    classify,
    compute_metrics,
    decide_verdict,
    load_manifest,
    render_markdown,
    run_benchmark,
    score_case,
    symbol_matches,
    write_report,
)
from benchmarks.kestrel_pipeline import KestrelPipeline  # noqa: E402
from benchmarks.schema import (  # noqa: E402
    BenchmarkCase,
    BenchmarkManifest,
    BenchmarkReport,
    CaseResult,
    Classification,
    FindingSummary,
    PipelineOutcome,
    Pricing,
    Verdict,
)
from tests.fakes import BASE_SHA, HEAD_SHA, NUMBER, OWNER, REPO  # noqa: E402

MANIFEST_PATH = REPO_ROOT / "benchmarks" / "manifest.json"  # kestrel-local-v1 (local git fixtures)
GITHUB_MANIFEST_PATH = REPO_ROOT / "benchmarks" / "manifest_github.json"  # kestrel-regression-v1 (real PRs)
SHA_A, SHA_B, SHA_C = "a" * 40, "b" * 40, "c" * 40


def make_case(case_id: str = "PR-001", verdict: str = "REGRESSION", **kw: Any) -> BenchmarkCase:
    data: dict[str, Any] = {
        "case_id": case_id,
        "repo_url": "https://github.com/acme/lib",
        "pr_number": int(case_id[3:]),
        "base_sha": SHA_A,
        "head_sha": SHA_B,
        "expected_verdict": verdict,
        "target_symbol": "pkg/mod.py::Cls.method",
        "defect_category": "null_boundary" if verdict == "REGRESSION" else "clean_refactor",
        "description": "Ground-truth summary that is long enough.",
    }
    data.update(kw)
    return BenchmarkCase.model_validate(data)


def finding(symbol: str = "Cls.method", file: str = "pkg/mod.py") -> FindingSummary:
    return FindingSummary(title="t", target_file=file, target_symbol=symbol, category="null_state",
                          failure_kind="crash", exception_type="TypeError", base_result="passed")


def outcome(**kw: Any) -> PipelineOutcome:
    base: dict[str, Any] = {"run_id": "r", "observed_base_sha": SHA_A, "observed_head_sha": SHA_B,
                            "hypotheses_generated": 3, "tests_synthesized": 3, "tests_executed": 3,
                            "decisive_executions": 3}
    base.update(kw)
    return PipelineOutcome.model_validate(base)


# ---------------------------------------------------------------------------
# Frozen manifest
# ---------------------------------------------------------------------------


def test_github_manifest_is_valid_and_balanced() -> None:
    manifest, digest = load_manifest(GITHUB_MANIFEST_PATH)
    assert len(manifest.cases) == 20 and len(digest) == 64
    assert [c.case_id for c in manifest.cases] == [f"PR-{i:03d}" for i in range(1, 21)]
    verdicts = [c.expected_verdict for c in manifest.cases]
    assert verdicts.count(Verdict.REGRESSION) == 12 and verdicts.count(Verdict.CLEAN) == 8
    for c in manifest.cases:
        assert c.evidence and all(u.startswith("https://github.com/") for u in c.evidence), c.case_id
        assert c.target_file.endswith(".py"), c.case_id


def test_manifest_select_filters_and_limits() -> None:
    manifest, _ = load_manifest(GITHUB_MANIFEST_PATH)
    assert [c.case_id for c in manifest.select(["PR-003", "PR-001"])] == ["PR-001", "PR-003"]  # manifest order
    assert len(manifest.select(limit=4)) == 4
    assert [c.case_id for c in manifest.select(["PR-005", "PR-006"], limit=1)] == ["PR-005"]
    with pytest.raises(KeyError, match="PR-999"):
        manifest.select(["PR-999"])


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"case_id": "PR-1"}, "case_id"),
        ({"base_sha": "abc123"}, "40-character"),
        ({"head_sha": "G" * 40}, "40-character"),
        ({"head_sha": SHA_A}, "must differ"),
        ({"repo_url": "https://gitlab.com/acme/lib"}, "repo_url"),
        ({"target_symbol": "mod.method"}, "target_symbol"),
        ({"defect_category": "clean_refactor"}, "clean_"),
        ({"expected_verdict": "MAYBE"}, "expected_verdict"),
        ({"description": "short"}, "description"),
        ({"pr_number": 0}, "pr_number"),
        ({"unexpected": 1}, "unexpected"),
    ],
)
def test_case_schema_rejects_invalid(override: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        make_case(**override)


def test_clean_case_requires_clean_category() -> None:
    with pytest.raises(ValidationError, match="clean_"):
        make_case("PR-002", "CLEAN", defect_category="off_by_one")
    assert make_case("PR-002", "CLEAN", defect_category="clean_fix").expected_verdict is Verdict.CLEAN


def test_repo_url_is_normalized_and_pr_url_derived() -> None:
    c = make_case(repo_url="https://github.com/acme/lib.git/")
    assert c.repo_url == "https://github.com/acme/lib" and c.pr_url == "https://github.com/acme/lib/pull/1"
    assert (c.target_file, c.target_qualname) == ("pkg/mod.py", "Cls.method")


def test_manifest_rejects_duplicates() -> None:
    a = make_case("PR-001").model_dump()
    with pytest.raises(ValidationError, match="duplicate case_id"):
        BenchmarkManifest(name="n", version="1", frozen_at="2026-12-08", cases=[a, a])
    b = make_case("PR-002", pr_number=1).model_dump()
    with pytest.raises(ValidationError, match="appears twice"):
        BenchmarkManifest(name="n", version="1", frozen_at="2026-12-08", cases=[a, b])


# ---------------------------------------------------------------------------
# Verdicts, classification, localization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("expected", "actual", "cls"),
    [
        ("REGRESSION", "REGRESSION", Classification.TP),
        ("REGRESSION", "CLEAN", Classification.FN),
        ("CLEAN", "REGRESSION", Classification.FP),
        ("CLEAN", "CLEAN", Classification.TN),
        ("REGRESSION", "INCONCLUSIVE", Classification.INCONCLUSIVE),
        ("CLEAN", "INCONCLUSIVE", Classification.INCONCLUSIVE),
    ],
)
def test_classify(expected: str, actual: Any, cls: Classification) -> None:
    assert classify(Verdict(expected), actual) is cls


def test_verdict_rules() -> None:
    case = make_case()
    assert decide_verdict(case, outcome(findings=[finding()])) == ("REGRESSION", None)
    assert decide_verdict(case, outcome()) == ("CLEAN", None)

    verdict, reason = decide_verdict(case, outcome(error="E2B_API_KEY missing", findings=[finding()]))
    assert verdict == "INCONCLUSIVE" and reason is not None and reason.startswith("pipeline_error")

    verdict, reason = decide_verdict(case, outcome(observed_head_sha=SHA_C, findings=[finding()]))
    assert verdict == "INCONCLUSIVE" and reason is not None and "sha_drift" in reason and "head" in reason

    verdict, reason = decide_verdict(case, outcome(decisive_executions=0))
    assert verdict == "INCONCLUSIVE" and reason is not None and "timed out or was a broken harness" in reason

    verdict, reason = decide_verdict(case, outcome(tests_synthesized=0, tests_executed=0, decisive_executions=0))
    assert verdict == "INCONCLUSIVE" and reason is not None and "no test was generated" in reason


@pytest.mark.parametrize(
    ("symbol", "file", "hit"),
    [
        ("Cls.method", "pkg/mod.py", True),
        ("Cls", "pkg/mod.py", True),  # class-level test of the target method
        ("pkg.mod.Cls.method", "pkg/mod.py", True),  # same trailing name
        ("method", "pkg/mod.py", True),
        ("./Cls.method", "./pkg/mod.py", True),
        ("Other.helper", "pkg/mod.py", False),
        ("Cls.method", "pkg/other.py", False),
        ("", "pkg/mod.py", False),
    ],
)
def test_symbol_matching(symbol: str, file: str, hit: bool) -> None:
    assert symbol_matches(make_case(), finding(symbol, file)) is hit


def test_score_case_records_counts_cost_and_trace() -> None:
    pricing = Pricing(llm_input_usd_per_mtok=1.0, llm_output_usd_per_mtok=2.0, sandbox_usd_per_second=0.01)
    result = score_case(make_case(), outcome(findings=[finding()], input_tokens=1_000_000, output_tokens=500_000,
                                             sandbox_seconds=10, model="gemini-x"), 12.3456, pricing)
    assert result.classification is Classification.TP and result.matched_target_symbol is True
    assert (result.hypotheses_generated, result.tests_synthesized, result.tests_executed,
            result.verified_findings) == (3, 3, 3, 1)
    assert result.estimated_cost_usd == pytest.approx(1.0 + 1.0 + 0.1)
    assert result.latency_seconds == 12.346
    assert result.trace.sha_match is True and result.trace.model == "gemini-x"


def test_localization_only_scored_for_detected_regressions() -> None:
    fp = score_case(make_case("PR-002", "CLEAN"), outcome(findings=[finding()]), 1, DEFAULT_PRICING)
    fn = score_case(make_case(), outcome(), 1, DEFAULT_PRICING)
    miss = score_case(make_case(), outcome(findings=[finding("Other.x")]), 1, DEFAULT_PRICING)
    assert fp.classification is Classification.FP and fp.matched_target_symbol is None
    assert fn.classification is Classification.FN and fn.matched_target_symbol is None
    assert miss.classification is Classification.TP and miss.matched_target_symbol is False


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


def _result(expected: str, actual: Any, *, matched: bool | None = None, latency: float = 1.0,
            cost: float = 0.0) -> CaseResult:
    case = make_case("PR-001", expected)
    out = outcome(findings=[finding()] if actual == "REGRESSION" else [],
                  error="boom" if actual == "INCONCLUSIVE" else None)
    r = score_case(case, out, latency, DEFAULT_PRICING)
    return r.model_copy(update={"matched_target_symbol": matched if actual == "REGRESSION" else None,
                                "estimated_cost_usd": cost})


def test_metrics_mixed_run() -> None:
    results = [
        _result("REGRESSION", "REGRESSION", matched=True, latency=10, cost=0.02),  # TP, localized
        _result("REGRESSION", "REGRESSION", matched=False, latency=20, cost=0.02),  # TP, not localized
        _result("REGRESSION", "CLEAN", latency=30),  # FN
        _result("REGRESSION", "INCONCLUSIVE", latency=40),  # counts against recall
        _result("CLEAN", "REGRESSION", latency=50, cost=0.01),  # FP
        _result("CLEAN", "CLEAN", latency=60),  # TN
        _result("CLEAN", "CLEAN", latency=70),  # TN
        _result("CLEAN", "INCONCLUSIVE", latency=80),  # ignored by FPR
    ]
    m = compute_metrics(results)
    assert (m.total, m.tp, m.fp, m.tn, m.fn, m.inconclusive) == (8, 2, 1, 2, 1, 2)
    assert m.precision == pytest.approx(2 / 3)
    assert m.recall == pytest.approx(2 / 4)
    assert m.f1 == pytest.approx(2 * (2 / 3) * 0.5 / (2 / 3 + 0.5))
    assert m.false_positive_rate == pytest.approx(1 / 3)
    assert m.inconclusive_rate == pytest.approx(2 / 8)
    assert m.localization_accuracy == pytest.approx(1 / 2) and m.localization_matched == 1
    assert m.median_latency_seconds == pytest.approx(45)
    assert m.total_cost_usd == pytest.approx(0.05) and m.mean_cost_usd == pytest.approx(0.05 / 8)


def test_metrics_zero_division_is_none_not_an_error() -> None:
    empty = compute_metrics([])
    assert empty.total == 0 and empty.precision is None and empty.recall is None and empty.f1 is None
    assert empty.false_positive_rate is None and empty.inconclusive_rate is None
    assert empty.median_latency_seconds is None and empty.mean_cost_usd is None and empty.total_cost_usd == 0

    all_inconclusive = compute_metrics([_result("REGRESSION", "INCONCLUSIVE"), _result("CLEAN", "INCONCLUSIVE")])
    assert all_inconclusive.precision is None and all_inconclusive.false_positive_rate is None
    assert all_inconclusive.recall == 0.0 and all_inconclusive.inconclusive_rate == 1.0
    assert all_inconclusive.f1 is None and all_inconclusive.localization_accuracy is None

    only_clean = compute_metrics([_result("CLEAN", "CLEAN")])
    assert only_clean.recall is None and only_clean.precision is None and only_clean.false_positive_rate == 0.0

    all_missed = compute_metrics([_result("REGRESSION", "CLEAN"), _result("CLEAN", "REGRESSION")])
    assert all_missed.precision == 0.0 and all_missed.recall == 0.0 and all_missed.f1 == 0.0


def test_perfect_run() -> None:
    m = compute_metrics([_result("REGRESSION", "REGRESSION", matched=True), _result("CLEAN", "CLEAN")])
    assert (m.precision, m.recall, m.f1, m.false_positive_rate, m.localization_accuracy) == (1, 1, 1, 0, 1)


# ---------------------------------------------------------------------------
# Runner (mocked pipeline)
# ---------------------------------------------------------------------------


class MockPipeline:
    """Scripted pipeline: case_id -> outcome, exception, or a delay that trips the timeout."""

    def __init__(self, script: dict[str, PipelineOutcome | Exception | float]) -> None:
        self.script = script
        self.calls: list[str] = []

    async def __call__(self, case: BenchmarkCase) -> PipelineOutcome:
        self.calls.append(case.case_id)
        step = self.script[case.case_id]
        if isinstance(step, Exception):
            raise step
        if isinstance(step, float):
            await asyncio.sleep(step)
            raise AssertionError("should have timed out")
        return step.model_copy(update={"observed_base_sha": case.base_sha, "observed_head_sha": case.head_sha})


async def test_dry_run_with_mocked_pipeline_writes_artifacts(tmp_path: Path) -> None:
    manifest, digest = load_manifest(GITHUB_MANIFEST_PATH)
    cases = manifest.select(["PR-001", "PR-002", "PR-013", "PR-014", "PR-015"])
    pipeline = MockPipeline({
        "PR-001": outcome(findings=[finding("BaseRetrying._run_wait", "tenacity/__init__.py")],
                          input_tokens=20_000, output_tokens=3_000, sandbox_seconds=40.0, model="gemini-3.6-flash"),
        "PR-002": outcome(),  # missed regression
        "PR-013": outcome(),  # clean, correctly
        "PR-014": RuntimeError("sandbox exploded"),
        "PR-015": 5.0,  # exceeds the timeout
    })
    seen: list[tuple[str, int, int]] = []
    results = await run_benchmark(cases, pipeline, timeout_seconds=0.05,
                                  on_result=lambda r, i, n: seen.append((r.case_id, i, n)))

    assert pipeline.calls == ["PR-001", "PR-002", "PR-013", "PR-014", "PR-015"]
    assert seen == [("PR-001", 1, 5), ("PR-002", 2, 5), ("PR-013", 3, 5), ("PR-014", 4, 5), ("PR-015", 5, 5)]
    by_id = {r.case_id: r for r in results}
    assert by_id["PR-001"].classification is Classification.TP and by_id["PR-001"].matched_target_symbol is True
    assert by_id["PR-002"].classification is Classification.FN
    assert by_id["PR-013"].classification is Classification.TN
    assert by_id["PR-014"].classification is Classification.INCONCLUSIVE
    assert "harness_exception: RuntimeError: sandbox exploded" in (by_id["PR-014"].inconclusive_reason or "")
    assert "timeout" in (by_id["PR-015"].inconclusive_reason or "")

    report = build_report(tag="unit_test", manifest=manifest, manifest_sha256=digest, results=results,
                          pricing=DEFAULT_PRICING, kestrel_commit="deadbeef", selection={"limit": None})
    json_path, md_path = write_report(report, tmp_path / "results")
    assert (json_path.name, md_path.name) == ("unit_test.json", "unit_test.md")

    reloaded = BenchmarkReport.model_validate_json(json_path.read_text(encoding="utf-8"))
    assert reloaded.metrics == report.metrics and reloaded.model == "gemini-3.6-flash"
    assert (reloaded.metrics.tp, reloaded.metrics.fn, reloaded.metrics.tn, reloaded.metrics.inconclusive) == (1, 1, 1, 2)
    row = json.loads(json_path.read_text(encoding="utf-8"))["results"][0]
    for key in ("case_id", "expected_verdict", "actual_verdict", "classification", "hypotheses_generated",
                "tests_synthesized", "tests_executed", "verified_findings", "matched_target_symbol",
                "latency_seconds", "estimated_cost_usd", "trace"):
        assert key in row

    md = md_path.read_text(encoding="utf-8")
    for label in ("Precision", "Recall", "F1", "False-positive rate", "Inconclusive rate",
                  "Symbol localization accuracy", "Median latency", "Total cost", "Mean cost per PR"):
        assert f"| {label}" in md
    assert "| PR-001 |" in md and "**TP**" in md and "`deadbeef`" in md
    assert render_markdown(reloaded) == md


def _load_cli() -> ModuleType:
    spec = importlib.util.spec_from_file_location("run_benchmark_cli", REPO_ROOT / "scripts" / "run_benchmark.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_dry_run_makes_no_pipeline_calls(capsys: pytest.CaptureFixture[str]) -> None:
    cli = _load_cli()
    assert cli.main(["--dry-run", "--manifest", str(GITHUB_MANIFEST_PATH),
                     "--case-id", "PR-001", "--case-id", "PR-013"]) == 0
    out = capsys.readouterr().out
    assert "2 of 20 case(s)" in out and "jd/tenacity/pull/679" in out and "PR-002" not in out


def test_cli_rejects_bad_arguments(capsys: pytest.CaptureFixture[str]) -> None:
    cli = _load_cli()
    with pytest.raises(SystemExit):
        cli.parse_args(["--tag", "../escape"])
    with pytest.raises(SystemExit):
        cli.parse_args(["--limit", "0"])
    args = cli.parse_args(["--dry-run", "--case-id", "PR-404"])
    assert asyncio.run(cli.main_async(args)) == 2
    assert "unknown case id" in capsys.readouterr().err


async def test_cli_refuses_live_run_without_llm_and_sandbox(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cli = _load_cli()
    args = cli.parse_args(["--manifest", str(GITHUB_MANIFEST_PATH), "--case-id", "PR-001",
                           "--output-dir", str(tmp_path)])
    assert await cli.main_async(args) == 2  # conftest blanks GEMINI_API_KEY / E2B_API_KEY
    err = capsys.readouterr().err
    assert "GEMINI_API_KEY" in err and "E2B_API_KEY" in err
    assert not list(tmp_path.iterdir())


async def test_cli_with_injected_pipeline_writes_partial_and_final_artifacts(tmp_path: Path) -> None:
    cli = _load_cli()
    args = cli.parse_args(["--manifest", str(GITHUB_MANIFEST_PATH), "--limit", "2", "--tag", "cli_test",
                           "--output-dir", str(tmp_path)])
    pipeline = MockPipeline({"PR-001": outcome(findings=[finding("BaseRetrying._run_wait", "tenacity/__init__.py")]),
                             "PR-002": outcome()})
    assert await cli.main_async(args, pipeline=pipeline) == 0
    report = BenchmarkReport.model_validate_json((tmp_path / "cli_test.json").read_text(encoding="utf-8"))
    assert [r.classification for r in report.results] == [Classification.TP, Classification.FN]
    assert report.selection == {"case_ids": None, "limit": 2, "retries": 3}
    assert (tmp_path / "cli_test.md").exists()


# ---------------------------------------------------------------------------
# Real pipeline adapter (offline fakes for GitHub / Gemini / E2B)
# ---------------------------------------------------------------------------


def _fixture_case(**kw: Any) -> BenchmarkCase:
    fields: dict[str, Any] = {"repo_url": f"https://github.com/{OWNER}/{REPO}", "pr_number": NUMBER,
                              "base_sha": BASE_SHA, "head_sha": HEAD_SHA,
                              "target_symbol": "billing/discounts.py::apply_discount"}
    return make_case("PR-042", **(fields | kw))


async def test_kestrel_pipeline_adapter_end_to_end() -> None:
    from app.tools import llm

    original = llm.get_breaker_llm
    result = await score_and_run(_fixture_case())
    assert llm.get_breaker_llm is original  # the recording wrapper is removed afterwards

    assert result.classification is Classification.TP and result.matched_target_symbol is True
    # default_plan: 3 hypotheses -> 3 tests -> crash + assertion verified, 1 disproven
    assert (result.hypotheses_generated, result.tests_synthesized, result.tests_executed,
            result.verified_findings) == (3, 3, 3, 2)
    assert {f.failure_kind for f in result.findings} == {"crash", "assertion"}
    t = result.trace
    assert t.sha_match is True and t.input_tokens == 1234 and t.output_tokens == 567
    assert t.discard_reasons == {"hypothesis disproven": 1}
    assert t.events and t.events[0].agent == "context_agent"
    assert result.estimated_cost_usd > 0


async def test_kestrel_pipeline_adapter_detects_sha_drift() -> None:
    result = await score_and_run(_fixture_case(head_sha="f" * 40))
    assert result.classification is Classification.INCONCLUSIVE
    assert "sha_drift" in (result.inconclusive_reason or "") and result.trace.sha_match is False


async def test_kestrel_pipeline_adapter_reports_pipeline_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.tools import llm

    def unconfigured() -> Any:
        raise llm.LLMNotConfiguredError("GEMINI_API_KEY is not set")

    monkeypatch.setattr(llm, "get_breaker_llm", unconfigured)
    result = await score_and_run(_fixture_case())
    assert result.classification is Classification.INCONCLUSIVE
    assert "GEMINI_API_KEY" in (result.inconclusive_reason or "")
    assert result.tests_synthesized == 0 and result.verified_findings == 0


async def score_and_run(case: BenchmarkCase) -> CaseResult:
    [result] = await run_benchmark([case], KestrelPipeline(), timeout_seconds=60)
    return result


# ---------------------------------------------------------------------------
# Local git fixture suite (kestrel-local-v1)
# ---------------------------------------------------------------------------

LOCAL_CATEGORIES = {"null_boundary", "off_by_one", "type_coercion", "exception_handling", "state_invariant"}


def _load_builder() -> ModuleType:
    spec = importlib.util.spec_from_file_location("build_benchmark_fixtures",
                                                  REPO_ROOT / "scripts" / "build_benchmark_fixtures.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through sys.modules
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def local_suite(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """The frozen local manifest copied to a temp dir, with all 20 fixtures built next to it."""
    from concurrent.futures import ThreadPoolExecutor

    builder = _load_builder()
    root = tmp_path_factory.mktemp("local_suite")
    manifest_path = root / "manifest.json"
    manifest_path.write_bytes(MANIFEST_PATH.read_bytes())
    with ThreadPoolExecutor(max_workers=8) as pool:
        shas = dict(zip([s.case_id for s in builder.SPECS],
                        pool.map(lambda s: builder.build_fixture(s, root / "fixtures" / s.case_id), builder.SPECS),
                        strict=True))
    return {"builder": builder, "root": root, "manifest_path": manifest_path, "shas": shas}


def test_local_manifest_is_valid_balanced_and_offline() -> None:
    manifest, digest = load_manifest(MANIFEST_PATH)
    assert manifest.name == "kestrel-local-v1" and len(digest) == 64
    assert [c.case_id for c in manifest.cases] == [f"PR-{i:03d}" for i in range(1, 21)]
    regressions = [c for c in manifest.cases if c.expected_verdict is Verdict.REGRESSION]
    clean = [c for c in manifest.cases if c.expected_verdict is Verdict.CLEAN]
    assert len(regressions) == 12 and len(clean) == 8
    assert {c.defect_category.value for c in regressions} == LOCAL_CATEGORIES
    assert {c.defect_category.value for c in clean} == {"clean_refactor"}
    assert all(c.is_local and c.local_fixture_dir == f"fixtures/{c.case_id}" for c in manifest.cases)
    assert all(c.repo_url.startswith("https://github.com/kestrel-fixtures/") for c in manifest.cases)


@pytest.mark.parametrize("bad", ["../fixtures/PR-001", "/abs/PR-001", "fixtures/../x", "./fixtures", "a\\b",
                                 "fixtures/", ""])
def test_local_fixture_dir_rejects_unsafe_paths(bad: str) -> None:
    with pytest.raises(ValidationError, match="local_fixture_dir"):
        make_case(local_fixture_dir=bad)


def test_local_fixture_dir_is_optional() -> None:
    assert make_case().is_local is False
    c = make_case(local_fixture_dir="fixtures/PR-001")
    assert c.is_local and c.local_fixture_dir == "fixtures/PR-001"


def test_fixtures_rebuild_to_the_frozen_shas(local_suite: dict[str, Any]) -> None:
    """Reproducibility: a fresh build anywhere yields exactly the manifest's base/head SHAs."""
    manifest, _ = load_manifest(local_suite["manifest_path"])
    assert local_suite["shas"] == {c.case_id: (c.base_sha, c.head_sha) for c in manifest.cases}
    builder = local_suite["builder"]
    assert builder.manifest_dict(local_suite["shas"], "fixtures") == json.loads(
        MANIFEST_PATH.read_text(encoding="utf-8"))


def test_fixture_labels_hold_on_base_and_head(local_suite: dict[str, Any]) -> None:
    """Every label is machine-checked: regressions fail the oracle only on HEAD; clean PRs pass on both."""
    from concurrent.futures import ThreadPoolExecutor

    builder, root, shas = local_suite["builder"], local_suite["root"], local_suite["shas"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        checks = list(pool.map(
            lambda s: builder.verify_labels(s, root / "fixtures" / s.case_id, *shas[s.case_id]), builder.SPECS))
    failures = [f"{c.case_id}: {c.detail}" for c in checks if not c.ok]
    assert not failures, failures
    assert all(c.oracle_base and c.tests_base and c.tests_head for c in checks)
    assert sum(not c.oracle_head for c in checks) == 12


def test_check_fixture_reports_missing_and_drift(local_suite: dict[str, Any], tmp_path: Path) -> None:
    from benchmarks.local_repo import check_fixture

    manifest, _ = load_manifest(local_suite["manifest_path"])
    case = manifest.cases[0]
    assert check_fixture(local_suite["root"], case) == []
    assert "not found" in check_fixture(tmp_path, case)[0]
    drifted = case.model_copy(update={"head_sha": "f" * 40})
    assert any("head drift" in p for p in check_fixture(local_suite["root"], drifted))
    wrong_target = case.model_copy(update={"target_symbol": "textkit/other.py::slugify"})
    assert any("not changed" in p for p in check_fixture(local_suite["root"], wrong_target))


async def test_local_git_client_serves_a_github_shaped_pr(local_suite: dict[str, Any]) -> None:
    import io
    import tarfile

    from app.tools.github_mcp import GitHubNotFoundError
    from benchmarks.local_github import LocalGitClient

    manifest, _ = load_manifest(local_suite["manifest_path"])
    case = next(c for c in manifest.cases if c.case_id == "PR-011")
    gh = LocalGitClient(local_suite["root"] / "fixtures" / "PR-011", "kestrel-fixtures", "cachekit", 27)

    meta = await gh.get_pull_request("kestrel-fixtures", "cachekit", 27)
    assert (meta.base_sha, meta.head_sha) == (case.base_sha, case.head_sha)
    assert meta.base_ref == "main" and meta.head_ref == "perf/lru-put"
    assert meta.title == "Drop redundant move_to_end in LRUCache.put" and meta.body

    [f] = await gh.get_pull_request_files("kestrel-fixtures", "cachekit", 27)
    assert (f.filename, f.status, f.additions, f.deletions) == ("cachekit/lru.py", "modified", 0, 2)
    assert f.patch is not None and f.patch.startswith("@@ ") and "-            self._data.move_to_end(key)" in f.patch

    changed = await gh.fetch_changed_files(meta)
    assert changed[0].full_content and "def put" in changed[0].full_content and changed[0].changed_lines

    base = await gh.get_file_contents("kestrel-fixtures", "cachekit", "cachekit/lru.py", case.base_sha)
    assert base.content is not None and "if key in self._data:\n            self._data.move_to_end" in base.content
    missing = await gh.get_file_contents("kestrel-fixtures", "cachekit", "nope.py", case.head_sha)
    assert missing.skipped_reason == "not_found"
    directory = await gh.get_file_contents("kestrel-fixtures", "cachekit", "cachekit", case.head_sha)
    assert directory.skipped_reason == "not_a_file"

    tree = await gh.get_repository_tree("kestrel-fixtures", "cachekit", case.head_sha)
    assert {"cachekit/lru.py", "tests/test_lru.py", "pyproject.toml"} <= {e.path for e in tree.entries}

    blob, why = await gh.download_tarball("kestrel-fixtures", "cachekit", case.head_sha, 10_000_000)
    assert why == "ok" and blob is not None
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        names = [m.name for m in tar.getmembers() if m.isfile()]
    assert names and all(n.split("/", 1)[0] == f"kestrel-fixtures-cachekit-{case.head_sha[:7]}" for n in names)
    assert (await gh.download_tarball("kestrel-fixtures", "cachekit", case.head_sha, 10))[0] is None

    with pytest.raises(GitHubNotFoundError):
        await gh.get_pull_request("someone-else", "cachekit", 27)
    with pytest.raises(GitHubNotFoundError):
        await gh.get_pull_request("kestrel-fixtures", "cachekit", 28)


async def test_cli_dry_run_checks_local_wiring(local_suite: dict[str, Any], tmp_path: Path,
                                               capsys: pytest.CaptureFixture[str]) -> None:
    cli = _load_cli()
    args = cli.parse_args(["--dry-run", "--manifest", str(local_suite["manifest_path"])])
    assert await cli.main_async(args) == 0
    out = capsys.readouterr().out
    assert "20 of 20 case(s)" in out and "Local fixture wiring: 20/20 ok" in out and "FAIL" not in out

    # No fixtures next to the manifest: dry-run reports broken wiring, live run refuses before any pipeline call.
    lonely = tmp_path / "manifest.json"
    lonely.write_bytes(MANIFEST_PATH.read_bytes())
    assert await cli.main_async(cli.parse_args(["--dry-run", "--manifest", str(lonely), "--limit", "2"])) == 1
    assert "wiring: FAIL" in capsys.readouterr().out
    pipeline = MockPipeline({})
    live = cli.parse_args(["--manifest", str(lonely), "--limit", "1", "--output-dir", str(tmp_path / "out")])
    assert await cli.main_async(live, pipeline=pipeline) == 2
    assert pipeline.calls == [] and "build_benchmark_fixtures" in capsys.readouterr().err


async def test_kestrel_pipeline_runs_unmodified_graph_on_local_fixture(
        local_suite: dict[str, Any], fake_github: Any, fake_llm: Any, fake_e2b: Any) -> None:
    """The real graph ingests the PR from the local repo (zero GitHub requests) and scores a TP."""
    from app.tools import github_mcp
    from app.tools.llm import BreakerPlan
    from tests.fakes import py_spec

    fake_llm.parsed = BreakerPlan.model_validate({"analysis": "put no longer refreshes recency", "tests": [
        py_spec("updated_key_evicted", "assertion", category="logic_flaw", target="cachekit/lru.py",
                symbol="LRUCache.put"),
    ]})
    manifest, _ = load_manifest(local_suite["manifest_path"])
    case = next(c for c in manifest.cases if c.case_id == "PR-011")
    original = github_mcp.get_github_client

    [result] = await run_benchmark([case], KestrelPipeline(fixture_root=local_suite["root"]), timeout_seconds=60)

    assert github_mcp.get_github_client is original  # local client removed afterwards
    assert fake_github.requests == []  # nothing went to (fake) GitHub
    assert result.classification is Classification.TP, (
        result.inconclusive_reason, [e.message for e in result.trace.events][-8:])
    assert result.matched_target_symbol is True
    assert result.trace.sha_match is True and result.trace.local_fixture is True
    sandbox = fake_e2b.last
    from app.tools.sandbox_runner import BASE_DIR, REPO_DIR
    head_src, base_src = sandbox.files[f"{REPO_DIR}/cachekit/lru.py"], sandbox.files[f"{BASE_DIR}/cachekit/lru.py"]
    head_src = head_src.decode() if isinstance(head_src, bytes) else head_src
    base_src = base_src.decode() if isinstance(base_src, bytes) else base_src
    assert "move_to_end(key)\n        self._data[key] = value" not in head_src  # HEAD snapshot from git archive
    assert "if key in self._data:" in base_src  # BASE workspace reverted from the fixture's base commit

    md = render_markdown(build_report(tag="t", manifest=manifest, manifest_sha256="0" * 64, results=[result],
                                      pricing=DEFAULT_PRICING))
    assert "kestrel-fixtures/cachekit#27 (local)" in md and "](https://github.com/kestrel-fixtures" not in md


async def test_kestrel_pipeline_requires_fixture_root_for_local_cases(local_suite: dict[str, Any]) -> None:
    manifest, _ = load_manifest(local_suite["manifest_path"])
    [result] = await run_benchmark(manifest.cases[:1], KestrelPipeline(), timeout_seconds=10)
    assert result.classification is Classification.INCONCLUSIVE
    assert "no fixture_root" in (result.inconclusive_reason or "")


# ---------------------------------------------------------------------------
# Transient-error retries
# ---------------------------------------------------------------------------


class SequencePipeline:
    """Returns the scripted outcomes in order (one per attempt)."""

    def __init__(self, outcomes: list[PipelineOutcome]) -> None:
        self.outcomes = outcomes
        self.calls = 0

    async def __call__(self, case: BenchmarkCase) -> PipelineOutcome:
        self.calls += 1
        return self.outcomes.pop(0)


UNAVAILABLE = "LLMError: Gemini request failed (GoogleAPIError): 503 UNAVAILABLE. This model is overloaded."


async def test_transient_errors_are_retried_then_scored() -> None:
    pipe = SequencePipeline([outcome(error=UNAVAILABLE), outcome(error="429 RESOURCE_EXHAUSTED"),
                             outcome(findings=[finding()])])
    [r] = await run_benchmark([make_case()], pipe, retries=3, retry_backoff_seconds=0)
    assert pipe.calls == 3 and r.classification is Classification.TP
    assert r.trace.attempts == 3 and len(r.trace.retried_errors) == 2 and "503" in r.trace.retried_errors[0]


async def test_retries_are_bounded_and_never_applied_to_verdicts_or_real_errors() -> None:
    exhausted = SequencePipeline([outcome(error=UNAVAILABLE)] * 3)
    [r] = await run_benchmark([make_case()], exhausted, retries=2, retry_backoff_seconds=0)
    assert exhausted.calls == 3 and r.classification is Classification.INCONCLUSIVE and r.trace.attempts == 3

    for first in (outcome(), outcome(findings=[finding()]), outcome(error="ValueError: bad plan"),
                  outcome(decisive_executions=0)):
        pipe = SequencePipeline([first, outcome(findings=[finding()])])
        [r] = await run_benchmark([make_case()], pipe, retries=3, retry_backoff_seconds=0)
        assert pipe.calls == 1 and r.trace.attempts == 1 and r.trace.retried_errors == []


# ---------------------------------------------------------------------------
# Resumable runs (--resume) across quota resets
# ---------------------------------------------------------------------------

QUOTA_429 = ("Gemini request failed (GoogleRateLimitError): 429 RESOURCE_EXHAUSTED. "
             "You exceeded your current quota, please check your plan and billing details.")


async def test_quota_exhaustion_saves_progress_and_resume_runs_only_pending(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cli = _load_cli()
    base = ["--manifest", str(GITHUB_MANIFEST_PATH), "--limit", "4", "--tag", "resumable", "--retries", "0",
            "--output-dir", str(tmp_path)]
    regress = finding("BaseRetrying._run_wait", "tenacity/__init__.py")

    # Session 1: PR-001 finishes, PR-002 hits 503 (recorded INCONCLUSIVE), PR-003 hits the daily quota -> stop.
    first = MockPipeline({"PR-001": outcome(findings=[regress]),
                          "PR-002": outcome(error="Gemini request failed: 503 UNAVAILABLE"),
                          "PR-003": outcome(error=QUOTA_429), "PR-004": outcome()})
    assert await cli.main_async(cli.parse_args(base), pipeline=first) == 0
    assert first.calls == ["PR-001", "PR-002", "PR-003"]  # stopped before PR-004
    out = capsys.readouterr().out
    assert "Completed 2/4 cases; re-run with --resume after quota reset" in out
    saved = BenchmarkReport.model_validate_json((tmp_path / "resumable.json").read_text(encoding="utf-8"))
    assert [r.case_id for r in saved.results] == ["PR-001", "PR-002"]  # the quota-failed case is not recorded
    assert (tmp_path / "resumable.md").exists()

    # Session 2 (after the reset): keep PR-001, re-run the 503 row, run the never-started cases, in manifest order.
    second = MockPipeline({"PR-002": outcome(), "PR-003": outcome(findings=[regress]), "PR-004": outcome()})
    assert await cli.main_async(cli.parse_args([*base, "--resume"]), pipeline=second) == 0
    assert second.calls == ["PR-002", "PR-003", "PR-004"]
    assert "Resuming resumable: 1 case(s) kept, 3 to run" in capsys.readouterr().out
    final = BenchmarkReport.model_validate_json((tmp_path / "resumable.json").read_text(encoding="utf-8"))
    assert [r.case_id for r in final.results] == ["PR-001", "PR-002", "PR-003", "PR-004"]
    assert final.results[0].trace.run_id == saved.results[0].trace.run_id  # kept row is untouched
    assert final.metrics.total == 4 and final.metrics.tp == 2 and final.metrics.inconclusive == 0
    assert "| PR-004 |" in (tmp_path / "resumable.md").read_text(encoding="utf-8")

    # Session 3: nothing left to do.
    third = MockPipeline({})
    assert await cli.main_async(cli.parse_args([*base, "--resume"]), pipeline=third) == 0
    assert third.calls == [] and "4 case(s) kept, 0 to run" in capsys.readouterr().out


async def test_resume_refuses_an_artifact_from_another_manifest(tmp_path: Path,
                                                               capsys: pytest.CaptureFixture[str]) -> None:
    cli = _load_cli()
    common = ["--limit", "1", "--tag", "mixed", "--retries", "0", "--output-dir", str(tmp_path)]
    pipe = MockPipeline({"PR-001": outcome()})
    assert await cli.main_async(cli.parse_args(["--manifest", str(GITHUB_MANIFEST_PATH), *common]), pipeline=pipe) == 0
    other = tmp_path / "other_manifest.json"
    other.write_text(GITHUB_MANIFEST_PATH.read_text(encoding="utf-8").replace('"1.0.0"', '"1.0.1"', 1),
                     encoding="utf-8")
    capsys.readouterr()
    assert await cli.main_async(cli.parse_args(["--manifest", str(other), *common, "--resume"]),
                                pipeline=MockPipeline({})) == 2
    assert "not comparable" in capsys.readouterr().err


async def test_resume_without_prior_artifact_runs_everything(tmp_path: Path) -> None:
    cli = _load_cli()
    pipe = MockPipeline({"PR-001": outcome(), "PR-002": outcome()})
    args = cli.parse_args(["--manifest", str(GITHUB_MANIFEST_PATH), "--limit", "2", "--tag", "fresh",
                           "--retries", "0", "--output-dir", str(tmp_path), "--resume"])
    assert await cli.main_async(args, pipeline=pipe) == 0 and pipe.calls == ["PR-001", "PR-002"]
