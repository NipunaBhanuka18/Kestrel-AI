"""Runs the compiled graph and converts its output into a flat stream of AgentEvents.

Lifecycle guarantees:

* **Bounded concurrency:** at most ``MAX_CONCURRENT_RUNS`` pipelines stream at once (each may hold a Gemini
  call and an E2B microVM); extra requests are rejected with :class:`RunCapacityError` (HTTP 429).
* **Single resume:** a run cannot be resumed twice concurrently (:class:`RunBusyError`, HTTP 409).
* **No checkpoint leaks:** a run's checkpoint is deleted as soon as it completes, fails, or the client
  disconnects mid-run. Runs paused for approval are kept until resumed or until ``HITL_PENDING_TTL_SECONDS``.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.types import Command

from app.core.config import get_settings
from app.graph.state import KestrelGraphState
from app.graph.workflow import get_graph
from app.schemas.pr_schema import AgentEvent, AgentEventType, ApprovalDecision, PRInput

logger = logging.getLogger(__name__)

_active: set[str] = set()  # run ids currently streaming (start or resume)
_awaiting: dict[str, float] = {}  # run id -> monotonic time it paused for approval


class RunCapacityError(Exception):
    """Too many pipelines are already running."""


class RunBusyError(Exception):
    """This run is already streaming (e.g. a duplicate approval)."""


def _config(run_id: str) -> RunnableConfig:
    return {"configurable": {"thread_id": run_id}}


async def _forget(run_id: str) -> None:
    _awaiting.pop(run_id, None)
    checkpointer = get_graph().checkpointer
    if checkpointer is not None and not isinstance(checkpointer, bool):
        with suppress(Exception):
            await checkpointer.adelete_thread(run_id)


async def _sweep_expired() -> None:
    ttl = get_settings().hitl_pending_ttl_seconds
    now = time.monotonic()
    for run_id in [r for r, t in _awaiting.items() if now - t > ttl and r not in _active]:
        await _forget(run_id)


async def reserve(run_id: str) -> None:
    """Claim a streaming slot for ``run_id``. Call before returning the SSE response."""
    await _sweep_expired()
    if run_id in _active:
        raise RunBusyError(run_id)
    if len(_active) >= get_settings().max_concurrent_runs:
        raise RunCapacityError(run_id)
    _active.add(run_id)


def active_runs() -> int:
    return len(_active)


async def start_run(run_id: str, pr: PRInput) -> AsyncGenerator[AgentEvent, None]:
    initial = KestrelGraphState(run_id=run_id, pr=pr)
    # aclosing: if the caller stops early (client disconnect), close the inner stream NOW so its cleanup
    # (sandbox teardown, slot release, checkpoint deletion) does not wait for garbage collection.
    async with aclosing(_stream(run_id, initial)) as events:
        async for event in events:
            yield event


async def resume_run(run_id: str, decision: ApprovalDecision) -> AsyncGenerator[AgentEvent, None]:
    _awaiting.pop(run_id, None)
    async with aclosing(_stream(run_id, Command(resume=decision.model_dump()))) as events:
        async for event in events:
            yield event


async def is_awaiting_approval(run_id: str) -> bool:
    snapshot = await get_graph().aget_state(_config(run_id))
    return "human_approval" in snapshot.next


async def _stream(run_id: str, graph_input: Any) -> AsyncGenerator[AgentEvent, None]:
    graph = get_graph()
    config = _config(run_id)
    _active.add(run_id)  # idempotent with reserve(); also covers direct callers (tests, scripts)
    interrupted = False
    try:
        try:
            async for mode, chunk in graph.astream(graph_input, config, stream_mode=["custom", "updates"]):
                if mode == "custom" and isinstance(chunk, AgentEvent):
                    yield chunk
                elif mode == "updates" and isinstance(chunk, dict) and "__interrupt__" in chunk:
                    interrupted = True
        except Exception as exc:  # surface failures to the client instead of dropping the stream
            logger.exception("Pipeline run %s failed", run_id)
            yield AgentEvent(run_id=run_id, agent="pipeline", type=AgentEventType.ERROR,
                             message=f"Pipeline failed: {exc}")
            return

        if interrupted:
            _awaiting[run_id] = time.monotonic()
            return  # paused for HITL; patch_agent already emitted AWAITING_APPROVAL

        final = KestrelGraphState.model_validate((await graph.aget_state(config)).values)
        if final.error:
            return  # the failing node already emitted an `error` event; no completion summary
        if not final.verified_bugs:
            yield AgentEvent(run_id=run_id, agent="patch_agent", type=AgentEventType.NODE_SKIPPED,
                             message="No verified bugs — patch generation skipped")
        yield AgentEvent(
            run_id=run_id,
            agent="pipeline",
            type=AgentEventType.PIPELINE_COMPLETED,
            message=f"Pipeline complete: {len(final.verified_bugs)} verified bug(s)",
            data={
                "verified_bugs": len(final.verified_bugs),
                "tests_run": len(final.proofs),
                "approved": final.approved,
            },
        )
    finally:
        # Runs on completion, error, AND client disconnect (generator cancellation / aclose).
        _active.discard(run_id)
        if not interrupted:
            await _forget(run_id)
