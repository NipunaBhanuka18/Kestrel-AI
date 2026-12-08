"""Run Kestrel's regression benchmark and write ``<tag>.json`` + ``<tag>.md``.

Usage (from the repository root; the backend's uv environment provides the dependencies)::

    uv run --project backend python scripts/build_benchmark_fixtures.py   # once: build the local fixtures
    uv run --project backend python scripts/run_benchmark.py --dry-run
    uv run --project backend python scripts/run_benchmark.py --case-id PR-001 --tag trace_pr001
    uv run --project backend python scripts/run_benchmark.py --tag baseline_local
    uv run --project backend python scripts/run_benchmark.py --manifest benchmarks/manifest_github.json         --tag baseline_main                                                # the real-GitHub dataset

``--dry-run`` makes no LLM, sandbox, or network calls. For local-fixture cases it still checks the pipeline
wiring end to end on the ingestion side: the fixture exists, its branches match the frozen SHAs, and Kestrel's
own ingestion code (served by the local git client) resolves the case's ``target_symbol`` as a modified symbol.

Free-tier quotas: the artifact is rewritten after every case. If the LLM is still rate-limited (HTTP 429) after
all retries, the run stops, keeps what it finished, and exits 0; re-run the same command with ``--resume`` after
the quota resets to run only the remaining cases (rows that ended in a provider error are re-run too)::

    uv run --project backend python scripts/run_benchmark.py --tag baseline_local --resume

Live runs need ``GEMINI_API_KEY`` and ``E2B_API_KEY`` (``GITHUB_TOKEN`` strongly recommended for rate
limits) in ``backend/.env`` or the environment. Without them the run refuses to start rather than produce a
baseline made only of INCONCLUSIVE results. Results are rewritten after every case, so an interrupted run
keeps its partial artifact.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
for _p in (REPO_ROOT, BACKEND_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from benchmarks.harness import (  # noqa: E402
    DEFAULT_PRICING,
    Pipeline,
    build_report,
    is_quota_exhausted,
    is_transient_result,
    load_manifest,
    run_benchmark,
    write_report,
)
from benchmarks.local_repo import check_fixture  # noqa: E402
from benchmarks.schema import BenchmarkCase, BenchmarkReport, CaseResult, Pricing  # noqa: E402

TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,80}$")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--manifest", type=Path, default=REPO_ROOT / "benchmarks" / "manifest.json")
    ap.add_argument("--output-dir", type=Path, default=REPO_ROOT / "benchmarks" / "results")
    ap.add_argument("--tag", default="baseline_local", help="Artifact name: <output-dir>/<tag>.json|.md")
    ap.add_argument("--case-id", action="append", dest="case_ids", metavar="PR-001",
                    help="Run only this case (repeatable).")
    ap.add_argument("--limit", type=int, default=None, help="Run at most N cases (after --case-id filtering).")
    ap.add_argument("--case-timeout", type=float, default=900.0,
                    help="Seconds before a case is recorded as INCONCLUSIVE (default 900).")
    ap.add_argument("--retries", type=int, default=3,
                    help="Re-run a case up to N times after a transient provider error (503/429/UNAVAILABLE). "
                         "Verdicts are never retried. Default 3.")
    ap.add_argument("--retry-backoff", type=float, default=30.0,
                    help="Seconds before the first retry; doubles each time (default 30).")
    ap.add_argument("--resume", action="store_true",
                    help="Continue <output-dir>/<tag>.json: keep its finished cases, re-run only pending ones and "
                         "rows that ended in a provider error (503/429), then recompute the metrics.")
    ap.add_argument("--dry-run", action="store_true",
                    help="Validate the manifest and check local-fixture wiring; no network, LLM, or sandbox calls.")
    ap.add_argument("--price-input-per-mtok", type=float, default=DEFAULT_PRICING.llm_input_usd_per_mtok)
    ap.add_argument("--price-output-per-mtok", type=float, default=DEFAULT_PRICING.llm_output_usd_per_mtok)
    ap.add_argument("--price-sandbox-per-second", type=float, default=DEFAULT_PRICING.sandbox_usd_per_second)
    args = ap.parse_args(argv)
    if not TAG_RE.match(args.tag):
        ap.error("--tag may contain only letters, digits, '_', '.', '-'")
    if args.limit is not None and args.limit < 1:
        ap.error("--limit must be >= 1")
    if args.retries < 0 or args.retry_backoff < 0:
        ap.error("--retries and --retry-backoff must be >= 0")
    return args


def kestrel_commit() -> str | None:
    try:
        out = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"], capture_output=True, text=True,
                             timeout=10, check=True).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(REPO_ROOT), "status", "--porcelain", "--", "backend/app"],
                               capture_output=True, text=True, timeout=10, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return f"{out}{'+dirty' if dirty else ''}"


def missing_live_config() -> list[str]:
    """Names of required settings that are not configured (reads backend/.env like the server does)."""
    from app.core.config import get_settings

    s = get_settings()
    return [name for name, ok in (("GEMINI_API_KEY", s.gemini_enabled), ("E2B_API_KEY", s.e2b_enabled)) if not ok]


def _progress(result: CaseResult, i: int, n: int) -> None:
    note = f" — {result.inconclusive_reason}" if result.inconclusive_reason else ""
    if result.trace.attempts > 1:
        note = f" [attempts={result.trace.attempts}]" + note
    print(f"[{i}/{n}] {result.case_id} expected={result.expected_verdict.value} actual={result.actual_verdict} "
          f"-> {result.classification.value} ({result.verified_findings} verified, "
          f"{result.latency_seconds:.1f}s){note[:200]}", flush=True)


async def ingest_check(case: BenchmarkCase, fixture_root: Path) -> str | None:
    """Run Kestrel's ingestion (PR meta, changed files, symbol resolution) on a local fixture, offline.

    Returns a problem description, or ``None`` when ``target_symbol`` is among the resolved modified symbols.
    """
    from app.tools.ast_analyzer import resolve_modified_symbols
    from benchmarks.local_github import LocalGitClient
    from benchmarks.local_repo import resolve_fixture

    owner, repo = case.repo_url.removeprefix("https://github.com/").split("/", 1)
    async with LocalGitClient(resolve_fixture(fixture_root, case), owner, repo, case.pr_number) as gh:
        meta = await gh.get_pull_request(owner, repo, case.pr_number)
        files = await gh.fetch_changed_files(meta)
    symbols = {f"{s.file_path}::{s.qualified_name}" for s in resolve_modified_symbols(files)}
    if case.target_symbol not in symbols:
        return f"target {case.target_symbol} not among modified symbols {sorted(symbols)}"
    return None


async def check_wiring(cases: list[BenchmarkCase], fixture_root: Path) -> dict[str, list[str]]:
    """case_id -> problems for every local case (empty list = ready to run)."""
    out: dict[str, list[str]] = {}
    for c in cases:
        if c.is_local:
            problems = check_fixture(fixture_root, c)
            if not problems:
                problem = await ingest_check(c, fixture_root)
                problems = [problem] if problem else []
            out[c.case_id] = problems
    return out


def load_resumable(path: Path, manifest_sha256: str) -> tuple[list[CaseResult], str | None]:
    """Finished rows of an earlier artifact (provider-error rows dropped) and its Kestrel commit.

    Raises ``ValueError`` when the artifact was produced from a different manifest (results not comparable).
    """
    if not path.exists():
        return [], None
    prior = BenchmarkReport.model_validate_json(path.read_text(encoding="utf-8"))
    if prior.manifest_sha256 != manifest_sha256:
        raise ValueError(f"{path.name} was produced from manifest sha256 {prior.manifest_sha256[:16]}..., not "
                         f"{manifest_sha256[:16]}...; results are not comparable (use a new --tag)")
    return [r for r in prior.results if not is_transient_result(r)], prior.kestrel_commit


async def main_async(args: argparse.Namespace, pipeline: Pipeline | None = None) -> int:
    manifest, digest = load_manifest(args.manifest.resolve())
    try:
        cases = manifest.select(args.case_ids, args.limit)
    except KeyError as exc:
        print(f"error: {exc.args[0]}", file=sys.stderr)
        return 2
    print(f"{manifest.name} v{manifest.version}: {len(cases)} of {len(manifest.cases)} case(s) "
          f"(manifest sha256 {digest[:16]}...)")

    fixture_root = args.manifest.resolve().parent
    wiring = await check_wiring(cases, fixture_root)
    broken = {cid: p for cid, p in wiring.items() if p}

    if args.dry_run:
        for c in cases:
            status = "" if not c.is_local else ("  wiring: ok" if not wiring[c.case_id]
                                                else f"  wiring: FAIL ({'; '.join(wiring[c.case_id])})")
            where = f"local:{c.local_fixture_dir}" if c.is_local else c.pr_url
            print(f"  {c.case_id}  {c.expected_verdict.value:<10} {c.defect_category.value:<18} "
                  f"{where}  {c.base_sha[:7]}..{c.head_sha[:7]}  {c.target_symbol}{status}")
        if wiring:
            print(f"Local fixture wiring: {len(wiring) - len(broken)}/{len(wiring)} ok")
        if broken:
            print("error: fix the fixtures first (scripts/build_benchmark_fixtures.py rebuilds them)",
                  file=sys.stderr)
            return 1
        return 0

    if broken:
        for cid, problems in broken.items():
            print(f"error: {cid}: {'; '.join(problems)}", file=sys.stderr)
        print("error: local fixtures are missing or drifted; run scripts/build_benchmark_fixtures.py",
              file=sys.stderr)
        return 2

    if pipeline is None:
        missing = missing_live_config()
        if missing:
            print(f"error: {', '.join(missing)} not configured (backend/.env). A baseline needs the real LLM "
                  "and sandbox; refusing to record a run of guaranteed INCONCLUSIVE results.", file=sys.stderr)
            return 2
        from benchmarks.kestrel_pipeline import KestrelPipeline

        pipeline = KestrelPipeline(fixture_root=fixture_root)

    pricing = Pricing(llm_input_usd_per_mtok=args.price_input_per_mtok,
                      llm_output_usd_per_mtok=args.price_output_per_mtok,
                      sandbox_usd_per_second=args.price_sandbox_per_second)
    commit = kestrel_commit()
    out_dir = args.output_dir.resolve()
    prior: list[CaseResult] = []
    if args.resume:
        try:
            prior, prior_commit = load_resumable(out_dir / f"{args.tag}.json", digest)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if prior_commit and commit and prior_commit != commit:
            print(f"warning: resuming results recorded at Kestrel commit {prior_commit} from {commit}; "
                  "both are recorded in the artifact", file=sys.stderr)
            commit = ", ".join(dict.fromkeys(c.strip() for c in f"{prior_commit}, {commit}".split(",")))
        wanted = {c.case_id for c in cases}
        prior = [r for r in prior if r.case_id in wanted]
        done = {r.case_id for r in prior}
        pending = [c for c in cases if c.case_id not in done]
        print(f"Resuming {args.tag}: {len(prior)} case(s) kept, {len(pending)} to run")
    else:
        pending = cases

    order = {c.case_id: i for i, c in enumerate(cases)}
    selection: dict[str, str | int | list[str] | None] = {"case_ids": args.case_ids, "limit": args.limit,
                                                          "retries": args.retries}
    results: list[CaseResult] = list(prior)

    def report() -> BenchmarkReport:
        return build_report(tag=args.tag, manifest=manifest, manifest_sha256=digest,
                            results=sorted(results, key=lambda r: order[r.case_id]),
                            pricing=pricing, kestrel_commit=commit, selection=selection)

    def on_result(result: CaseResult, i: int, n: int) -> None:
        results.append(result)
        _progress(result, i, n)
        write_report(report(), out_dir)  # flush after every case: an interrupted run keeps its progress

    finished = await run_benchmark(pending, pipeline, pricing=pricing, timeout_seconds=args.case_timeout,
                                   on_result=on_result, retries=args.retries,
                                   retry_backoff_seconds=args.retry_backoff, stop_when=is_quota_exhausted)
    final = report()
    json_path, md_path = write_report(final, out_dir)
    m = final.metrics
    print(f"\nTP={m.tp} FP={m.fp} TN={m.tn} FN={m.fn} INCONCLUSIVE={m.inconclusive}")
    print(f"Wrote {json_path}\nWrote {md_path}")
    if len(finished) < len(pending):
        print(f"\nLLM quota exhausted (HTTP 429 after {args.retries} retries). Completed {len(results)}/"
              f"{len(cases)} cases; re-run with --resume after quota reset:\n"
              f"  python scripts/run_benchmark.py --manifest {args.manifest} --tag {args.tag} --resume")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    # Resolve user paths first, then run from backend/ so Settings reads backend/.env like the server does.
    args.manifest, args.output_dir = args.manifest.resolve(), args.output_dir.resolve()
    if not args.dry_run:
        os.chdir(BACKEND_DIR)
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
