"""Benchmark harness: run a pipeline over frozen cases, score each run, and aggregate metrics.

The harness never changes how the pipeline detects bugs. It consumes a :data:`Pipeline` (an async callable
returning a :class:`PipelineOutcome`) and applies fixed, documented scoring rules:

Verdict (per run)
    * ``INCONCLUSIVE`` — the pipeline errored or timed out; or it analyzed a different commit pair than the
      manifest froze (``sha_drift``); or it reported no bug *and* no executed test reached a decisive result
      (every test timed out / was a broken harness / none were generated), i.e. "clean" with zero evidence.
    * ``REGRESSION`` — at least one sandbox-verified finding.
    * ``CLEAN`` — no verified finding, backed by at least one decisive execution.

Classification
    ``TP`` / ``FN`` for expected REGRESSION, ``FP`` / ``TN`` for expected CLEAN, ``INCONCLUSIVE`` otherwise.

Metrics (``None`` when the denominator is zero)
    * precision = TP / (TP + FP)
    * recall    = TP / (number of REGRESSION cases)      — an inconclusive regression counts as a miss
    * F1        = harmonic mean of precision and recall
    * FPR       = FP / (FP + TN)                         — over clean cases with a decisive verdict
    * inconclusive rate = INCONCLUSIVE / total
    * localization accuracy = TP whose finding hits ``target_symbol`` / TP
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import statistics
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

from benchmarks.schema import (
    ActualVerdict,
    BenchmarkCase,
    BenchmarkManifest,
    BenchmarkMetrics,
    BenchmarkReport,
    CaseResult,
    Classification,
    FindingSummary,
    PipelineOutcome,
    Pricing,
    TraceMetadata,
    Verdict,
)

Pipeline = Callable[[BenchmarkCase], Awaitable[PipelineOutcome]]
ProgressFn = Callable[[CaseResult, int, int], None]

# Assumed list prices; override on the CLI. They are written into every artifact.
DEFAULT_PRICING = Pricing(
    llm_input_usd_per_mtok=0.50,  # Gemini Flash-class input, USD per 1M tokens
    llm_output_usd_per_mtok=3.00,  # Gemini Flash-class output, USD per 1M tokens
    sandbox_usd_per_second=0.000028,  # E2B 2 vCPU microVM, USD per second
)


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def load_manifest(path: Path) -> tuple[BenchmarkManifest, str]:
    """Parse and validate a manifest. Returns it with the SHA-256 of the exact file bytes."""
    raw = path.read_bytes()
    return BenchmarkManifest.model_validate_json(raw), hashlib.sha256(raw).hexdigest()


# ---------------------------------------------------------------------------
# Scoring (pure)
# ---------------------------------------------------------------------------


def decide_verdict(case: BenchmarkCase, outcome: PipelineOutcome) -> tuple[ActualVerdict, str | None]:
    """Map a pipeline outcome to (verdict, inconclusive_reason)."""
    if outcome.error:
        return "INCONCLUSIVE", f"pipeline_error: {outcome.error}"
    drift = [
        f"{label} {observed[:12]} != {expected[:12]}"
        for label, observed, expected in (
            ("base", outcome.observed_base_sha, case.base_sha),
            ("head", outcome.observed_head_sha, case.head_sha),
        )
        if observed is not None and observed != expected
    ]
    if drift:
        return "INCONCLUSIVE", "sha_drift: " + "; ".join(drift)
    if outcome.findings:
        return "REGRESSION", None
    if outcome.decisive_executions == 0:
        return "INCONCLUSIVE", (
            "no_decisive_execution: no test was generated" if outcome.tests_synthesized == 0
            else "no_decisive_execution: every executed test timed out or was a broken harness"
        )
    return "CLEAN", None


def classify(expected: Verdict, actual: ActualVerdict) -> Classification:
    if actual == "INCONCLUSIVE":
        return Classification.INCONCLUSIVE
    if expected is Verdict.REGRESSION:
        return Classification.TP if actual == "REGRESSION" else Classification.FN
    return Classification.FP if actual == "REGRESSION" else Classification.TN


def _dotted(symbol: str) -> list[str]:
    return [p for p in symbol.replace("::", ".").split(".") if p]


def symbol_matches(case: BenchmarkCase, finding: FindingSummary) -> bool:
    """A finding localizes to the case when it targets the same file and a related symbol.

    Related means one qualified name is a dotted prefix of the other (``Panel`` ~ ``Panel.__rich_console__``)
    or the trailing names are equal (``escape`` ~ ``rich.markup.escape``).
    """
    if finding.target_file.strip("./") != case.target_file.strip("./"):
        return False
    expected, found = _dotted(case.target_qualname), _dotted(finding.target_symbol)
    if not expected or not found:
        return False
    n = min(len(expected), len(found))
    return expected[:n] == found[:n] or expected[-1] == found[-1]


def score_case(case: BenchmarkCase, outcome: PipelineOutcome, latency_seconds: float,
               pricing: Pricing) -> CaseResult:
    verdict, reason = decide_verdict(case, outcome)
    matched: bool | None = None
    if case.expected_verdict is Verdict.REGRESSION and verdict == "REGRESSION":
        matched = any(symbol_matches(case, f) for f in outcome.findings)
    sha_match = None
    if outcome.observed_head_sha is not None:
        sha_match = outcome.observed_head_sha == case.head_sha and outcome.observed_base_sha == case.base_sha
    return CaseResult(
        case_id=case.case_id,
        repo_url=case.repo_url,
        pr_number=case.pr_number,
        defect_category=case.defect_category,
        target_symbol=case.target_symbol,
        expected_verdict=case.expected_verdict,
        actual_verdict=verdict,
        classification=classify(case.expected_verdict, verdict),
        inconclusive_reason=reason,
        hypotheses_generated=outcome.hypotheses_generated,
        tests_synthesized=outcome.tests_synthesized,
        tests_executed=outcome.tests_executed,
        verified_findings=len(outcome.findings),
        findings=outcome.findings,
        matched_target_symbol=matched,
        latency_seconds=round(latency_seconds, 3),
        estimated_cost_usd=round(pricing.cost(outcome.input_tokens, outcome.output_tokens,
                                              outcome.sandbox_seconds), 6),
        trace=TraceMetadata(
            run_id=outcome.run_id,
            pr_url=case.pr_url,
            local_fixture=case.is_local,
            model=outcome.model,
            input_tokens=outcome.input_tokens,
            output_tokens=outcome.output_tokens,
            sandbox_seconds=round(outcome.sandbox_seconds, 3),
            node_seconds=outcome.node_seconds,
            observed_base_sha=outcome.observed_base_sha,
            observed_head_sha=outcome.observed_head_sha,
            sha_match=sha_match,
            discard_reasons=outcome.discard_reasons,
            error=outcome.error,
            events=outcome.events,
        ),
    )


def _ratio(num: int, den: int) -> float | None:
    return num / den if den else None


def compute_metrics(results: list[CaseResult]) -> BenchmarkMetrics:
    counts = {c: sum(r.classification is c for r in results) for c in Classification}
    tp, fp, tn, fn = (counts[Classification.TP], counts[Classification.FP],
                      counts[Classification.TN], counts[Classification.FN])
    inconclusive = counts[Classification.INCONCLUSIVE]
    regressions = sum(r.expected_verdict is Verdict.REGRESSION for r in results)

    precision = _ratio(tp, tp + fp)
    recall = _ratio(tp, regressions)
    f1 = (2 * precision * recall / (precision + recall)
          if precision is not None and recall is not None and precision + recall > 0
          else (0.0 if precision is not None and recall is not None else None))
    matched = sum(r.classification is Classification.TP and r.matched_target_symbol is True for r in results)
    total_cost = sum(r.estimated_cost_usd for r in results)
    return BenchmarkMetrics(
        total=len(results),
        tp=tp, fp=fp, tn=tn, fn=fn, inconclusive=inconclusive,
        precision=precision,
        recall=recall,
        f1=f1,
        false_positive_rate=_ratio(fp, fp + tn),
        inconclusive_rate=_ratio(inconclusive, len(results)),
        localization_accuracy=_ratio(matched, tp),
        localization_matched=matched,
        median_latency_seconds=statistics.median(r.latency_seconds for r in results) if results else None,
        total_cost_usd=round(total_cost, 6),
        mean_cost_usd=round(total_cost / len(results), 6) if results else None,
    )


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------


# Provider-side transient failures (not verdicts). Only these are retried, so retries can never cherry-pick results.
TRANSIENT_ERROR_RE = re.compile(r"\b(503|429|UNAVAILABLE|RESOURCE_EXHAUSTED|overloaded|DEADLINE_EXCEEDED)\b",
                                re.IGNORECASE)


QUOTA_ERROR_RE = re.compile(r"\b429\b|RESOURCE_EXHAUSTED", re.IGNORECASE)


def is_transient(outcome: PipelineOutcome) -> bool:
    return bool(outcome.error) and bool(TRANSIENT_ERROR_RE.search(outcome.error or ""))


def is_transient_result(result: CaseResult) -> bool:
    """An INCONCLUSIVE row caused by a provider outage or rate limit (not a verdict): safe to re-run."""
    return (result.classification is Classification.INCONCLUSIVE
            and bool(TRANSIENT_ERROR_RE.search(result.inconclusive_reason or "")))


def is_quota_exhausted(result: CaseResult) -> bool:
    """Still rate-limited (HTTP 429) after every retry: the provider quota is spent, so stop the run."""
    return (result.classification is Classification.INCONCLUSIVE
            and bool(QUOTA_ERROR_RE.search(result.inconclusive_reason or "")))


async def _attempt(case: BenchmarkCase, pipeline: Pipeline, timeout_seconds: float | None) -> PipelineOutcome:
    try:
        return await asyncio.wait_for(pipeline(case), timeout_seconds)
    except TimeoutError:
        return PipelineOutcome(run_id="", error=f"timeout: case exceeded {timeout_seconds:g}s")
    except Exception as exc:  # noqa: BLE001 - one broken case must not abort the benchmark
        return PipelineOutcome(run_id="", error=f"harness_exception: {type(exc).__name__}: {exc}")


async def run_case(case: BenchmarkCase, pipeline: Pipeline, pricing: Pricing,
                   timeout_seconds: float | None = None, *, retries: int = 0,
                   retry_backoff_seconds: float = 30.0) -> CaseResult:
    """Run one case. Harness failures and timeouts become INCONCLUSIVE results, never crashes.

    A run that ends in a *transient provider error* (HTTP 503/429, UNAVAILABLE, ...) is re-run up to ``retries``
    times with exponential backoff. Any other outcome, including every verdict, is final. Latency and cost are
    those of the final attempt; the attempt count and the retried errors are recorded in the trace.
    """
    retried: list[str] = []
    while True:
        start = time.monotonic()
        outcome = await _attempt(case, pipeline, timeout_seconds)
        latency = time.monotonic() - start
        if not is_transient(outcome) or len(retried) >= retries:
            break
        retried.append((outcome.error or "")[:300])
        await asyncio.sleep(retry_backoff_seconds * 2 ** (len(retried) - 1))
    result = score_case(case, outcome, latency, pricing)
    result.trace.attempts = len(retried) + 1
    result.trace.retried_errors = retried
    return result


async def run_benchmark(
    cases: list[BenchmarkCase],
    pipeline: Pipeline,
    *,
    pricing: Pricing = DEFAULT_PRICING,
    timeout_seconds: float | None = None,
    on_result: ProgressFn | None = None,
    retries: int = 0,
    retry_backoff_seconds: float = 30.0,
    stop_when: Callable[[CaseResult], bool] | None = None,
) -> list[CaseResult]:
    """Run cases sequentially (one sandbox at a time keeps runs comparable and inside rate limits).

    If ``stop_when(result)`` is true, that result is discarded (not reported, not returned) and the run stops,
    so the caller can resume from that case later.
    """
    results: list[CaseResult] = []
    for i, case in enumerate(cases, 1):
        result = await run_case(case, pipeline, pricing, timeout_seconds, retries=retries,
                                retry_backoff_seconds=retry_backoff_seconds)
        if stop_when is not None and stop_when(result):
            break
        results.append(result)
        if on_result is not None:
            on_result(result, i, len(cases))
    return results


def build_report(
    *,
    tag: str,
    manifest: BenchmarkManifest,
    manifest_sha256: str,
    results: list[CaseResult],
    pricing: Pricing,
    kestrel_commit: str | None = None,
    selection: dict[str, str | int | list[str] | None] | None = None,
) -> BenchmarkReport:
    models = sorted({r.trace.model for r in results if r.trace.model})
    return BenchmarkReport(
        tag=tag,
        created_at=datetime.now(UTC),
        manifest_name=manifest.name,
        manifest_version=manifest.version,
        manifest_sha256=manifest_sha256,
        kestrel_commit=kestrel_commit,
        model=", ".join(models) or None,
        pricing=pricing,
        selection=selection or {},
        metrics=compute_metrics(results),
        results=results,
    )


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v * 100:.1f}%"


def _num(v: float | None, fmt: str = "{:.2f}") -> str:
    return "n/a" if v is None else fmt.format(v)


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_markdown(report: BenchmarkReport) -> str:
    m = report.metrics
    p = report.pricing
    lines = [
        f"# Kestrel benchmark: `{report.tag}`",
        "",
        f"- **Manifest:** {report.manifest_name} v{report.manifest_version} "
        f"(sha256 `{report.manifest_sha256[:16]}…`)",
        f"- **Kestrel commit:** `{report.kestrel_commit or 'unknown'}`",
        f"- **Model:** {report.model or 'n/a'}",
        f"- **Created:** {report.created_at.isoformat(timespec='seconds')}",
        f"- **Cases run:** {m.total}"
        + (f" (selection: {', '.join(f'{k}={v}' for k, v in report.selection.items() if v)})"
           if any(report.selection.values()) else ""),
        "",
        "## Metrics",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Precision | {_pct(m.precision)} |",
        f"| Recall | {_pct(m.recall)} |",
        f"| F1 | {_num(m.f1, '{:.3f}')} |",
        f"| False-positive rate | {_pct(m.false_positive_rate)} |",
        f"| Inconclusive rate | {_pct(m.inconclusive_rate)} |",
        f"| Symbol localization accuracy | {_pct(m.localization_accuracy)} ({m.localization_matched}/{m.tp} TP) |",
        f"| Median latency | {_num(m.median_latency_seconds, '{:.1f}')} s |",
        f"| Total cost (est.) | ${m.total_cost_usd:.4f} |",
        f"| Mean cost per PR (est.) | {'n/a' if m.mean_cost_usd is None else f'${m.mean_cost_usd:.4f}'} |",
        "",
        "## Confusion matrix",
        "",
        "| | Predicted REGRESSION | Predicted CLEAN | INCONCLUSIVE |",
        "| --- | --- | --- | --- |",
        f"| **Expected REGRESSION** | TP = {m.tp} | FN = {m.fn} | "
        f"{sum(r.classification is Classification.INCONCLUSIVE and r.expected_verdict is Verdict.REGRESSION for r in report.results)} |",
        f"| **Expected CLEAN** | FP = {m.fp} | TN = {m.tn} | "
        f"{sum(r.classification is Classification.INCONCLUSIVE and r.expected_verdict is Verdict.CLEAN for r in report.results)} |",
        "",
        "## Per-case results",
        "",
        "| Case | PR | Category | Expected | Actual | Class | Hyp. | Tests | Exec. | Verified | Symbol hit "
        "| Latency (s) | Cost (USD) | Note |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in report.results:
        repo = r.repo_url.removeprefix("https://github.com/")
        pr = (f"{repo}#{r.pr_number} (local)" if r.trace.local_fixture
              else f"[{repo}#{r.pr_number}]({r.trace.pr_url})")
        hit = "n/a" if r.matched_target_symbol is None else ("yes" if r.matched_target_symbol else "no")
        lines.append(
            f"| {r.case_id} | {pr} | {r.defect_category.value} "
            f"| {r.expected_verdict.value} | {r.actual_verdict} | **{r.classification.value}** "
            f"| {r.hypotheses_generated} | {r.tests_synthesized} | {r.tests_executed} | {r.verified_findings} "
            f"| {hit} | {r.latency_seconds:.1f} | {r.estimated_cost_usd:.4f} | {_cell((r.inconclusive_reason or '')[:120])} |"
        )
    lines += [
        "",
        "## Definitions",
        "",
        "- **Verdict:** REGRESSION if ≥ 1 sandbox-verified finding; CLEAN if none and at least one test executed "
        "decisively (passed or failed in product code); otherwise INCONCLUSIVE (pipeline error, timeout, SHA "
        "drift, or no decisive execution).",
        "- **Precision** = TP / (TP + FP). **Recall** = TP / all REGRESSION cases (inconclusive regressions count "
        "as misses). **FPR** = FP / (FP + TN). **Inconclusive rate** = INCONCLUSIVE / total.",
        "- **Symbol localization** = share of TPs where a verified finding targets the expected file and a related "
        "symbol (dotted-prefix or same trailing name).",
        f"- **Cost (estimate):** input tokens × ${p.llm_input_usd_per_mtok}/1M + output tokens × "
        f"${p.llm_output_usd_per_mtok}/1M + verifier wall time × ${p.sandbox_usd_per_second}/s.",
        "",
    ]
    return "\n".join(lines)


def write_report(report: BenchmarkReport, output_dir: Path) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / f"{report.tag}.json"
    md_path = output_dir / f"{report.tag}.md"
    json_path.write_text(json.dumps(report.model_dump(mode="json"), indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    return json_path, md_path
