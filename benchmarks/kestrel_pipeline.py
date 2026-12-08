"""Adapter that runs Kestrel's real LangGraph pipeline on one benchmark case and reports what it observed.

It is strictly an observer:

* the graph is built with :func:`app.graph.workflow.build_graph` — the same nodes, routing, and settings the
  API uses — on a private in-memory checkpointer so benchmark runs never touch the server's run registry;
* the run stops where the product stops for a human: at the ``human_approval`` interrupt (findings exist)
  or at ``END`` (nothing verified / early error). Nothing is approved or posted;
* the only hook is a pass-through wrapper around the breaker LLM that records the raw plan size and token
  usage. It forwards every call unchanged;
* for local-fixture cases, ``github_mcp.get_github_client`` is pointed at a :class:`LocalGitClient` for the
  duration of the run, so the PR is read from the fixture repository instead of GitHub. The agents' ingestion
  code is unchanged; only its data source is.

Requires the backend on ``sys.path`` (``scripts/run_benchmark.py`` arranges this) and, for live runs,
``GEMINI_API_KEY`` + ``E2B_API_KEY`` (``GITHUB_TOKEN`` recommended) in ``backend/.env`` or the environment.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from benchmarks.schema import BenchmarkCase, FindingSummary, PipelineOutcome, TraceEvent

if TYPE_CHECKING:
    from app.tools.llm import BreakerLLM, BreakerResult

DECISIVE_KINDS = frozenset({"passed", "assertion", "crash"})
MAX_EVENT_CHARS = 500


class _RecordingBreaker:
    """Pass-through :class:`BreakerLLM` that remembers each result (plan size, tokens, model)."""

    def __init__(self, inner: BreakerLLM) -> None:
        self._inner = inner
        self.model_name = inner.model_name
        self.results: list[BreakerResult] = []

    async def generate_tests(self, system_prompt: str, user_prompt: str) -> BreakerResult:
        result = await self._inner.generate_tests(system_prompt, user_prompt)
        self.results.append(result)
        return result


@contextmanager
def _record_breaker() -> Iterator[list[_RecordingBreaker]]:
    from app.tools import llm

    original = llm.get_breaker_llm
    made: list[_RecordingBreaker] = []

    def factory() -> BreakerLLM:
        wrapper = _RecordingBreaker(original())  # LLMNotConfiguredError propagates exactly as before
        made.append(wrapper)
        return wrapper

    llm.get_breaker_llm = factory
    try:
        yield made
    finally:
        llm.get_breaker_llm = original


@contextmanager
def _serve_local_fixture(case: BenchmarkCase, fixture_root: Path) -> Iterator[None]:
    from app.tools import github_mcp
    from benchmarks.local_github import LocalGitClient
    from benchmarks.local_repo import resolve_fixture

    owner, repo = case.repo_url.removeprefix("https://github.com/").split("/", 1)
    repo_dir = resolve_fixture(fixture_root, case)
    original = github_mcp.get_github_client
    github_mcp.get_github_client = lambda: LocalGitClient(repo_dir, owner, repo, case.pr_number)
    try:
        yield
    finally:
        github_mcp.get_github_client = original


def _span_seconds(events: list[TraceEvent], agent: str) -> float:
    ts = [e.t for e in events if e.agent == agent]
    return round(max(ts) - min(ts), 3) if len(ts) >= 2 else 0.0


class KestrelPipeline:
    """Callable pipeline for :func:`benchmarks.harness.run_benchmark`. Run cases sequentially."""

    def __init__(self, max_events: int = 400, fixture_root: Path | None = None) -> None:
        self.max_events = max_events
        self.fixture_root = fixture_root  # directory local_fixture_dir is relative to (the manifest's)

    async def __call__(self, case: BenchmarkCase) -> PipelineOutcome:
        from langchain_core.runnables import RunnableConfig

        from app.graph.state import KestrelGraphState
        from app.graph.workflow import build_graph
        from app.schemas.pr_schema import AgentEvent, PRInput

        graph = build_graph()  # fresh checkpointer per case: no cross-run state
        run_id = f"bench-{case.case_id.lower()}-{uuid4().hex[:8]}"
        config: RunnableConfig = {"configurable": {"thread_id": run_id}}
        initial = KestrelGraphState(run_id=run_id, pr=PRInput(pr_url=case.pr_url))

        start = time.monotonic()
        events: list[TraceEvent] = []
        error: str | None = None
        local: AbstractContextManager[None] = nullcontext()
        if case.is_local:
            if self.fixture_root is None:
                raise ValueError(f"{case.case_id} is a local-fixture case but no fixture_root was given")
            local = _serve_local_fixture(case, self.fixture_root)
        with local, _record_breaker() as breakers:
            try:
                async for mode, chunk in graph.astream(initial, config, stream_mode=["custom", "updates"]):
                    if mode == "custom" and isinstance(chunk, AgentEvent):
                        events.append(TraceEvent(t=round(time.monotonic() - start, 3), agent=chunk.agent,
                                                 type=chunk.type.value, message=chunk.message[:MAX_EVENT_CHARS]))
            except Exception as exc:  # noqa: BLE001 - same contract as the API: failures become an error
                error = f"{type(exc).__name__}: {exc}"

        final = KestrelGraphState.model_validate((await graph.aget_state(config)).values)
        error = error or final.error
        ctx = final.diff_context

        kinds = Counter(p.failure_kind or ("passed" if p.passed else "unknown") for p in final.proofs)
        discards = Counter(e.message.split("(", 1)[1].split(")", 1)[0]
                           for e in events if e.type == "finding_discarded" and "(" in e.message)
        plan_sizes = [len(r.plan.tests) for b in breakers for r in b.results]
        input_tokens = sum(r.input_tokens or 0 for b in breakers for r in b.results)
        output_tokens = sum(r.output_tokens or 0 for b in breakers for r in b.results)
        model = next((r.model for b in breakers for r in b.results), None) or next(
            (b.model_name for b in breakers), None)

        return PipelineOutcome(
            run_id=run_id,
            error=error,
            observed_base_sha=ctx.base_sha if ctx else None,
            observed_head_sha=ctx.head_sha if ctx else None,
            hypotheses_generated=sum(plan_sizes),
            tests_synthesized=len(final.test_cases),
            tests_executed=len(final.proofs),
            decisive_executions=sum(n for k, n in kinds.items() if k in DECISIVE_KINDS),
            findings=[_summarize(b) for b in final.verified_bugs],
            discard_reasons=dict(discards),
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            sandbox_seconds=_span_seconds(events, "verifier_agent"),
            node_seconds={a: _span_seconds(events, a) for a in ("context_agent", "breaker_agent",
                                                                "verifier_agent", "patch_agent")},
            events=events[-self.max_events:],
        )


def _summarize(bug: Any) -> FindingSummary:
    return FindingSummary(
        title=bug.title,
        target_file=bug.test_case.target_file,
        target_symbol=bug.test_case.target_symbol,
        category=str(bug.test_case.category),
        failure_kind=bug.proof.failure_kind,
        exception_type=bug.proof.exception_type,
        base_result=bug.proof.base_result,
        line_start=bug.line_start,
        line_end=bug.line_end,
    )
