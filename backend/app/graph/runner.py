"""Runs the compiled graph and converts its output into a flat stream of AgentEvents."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.types import Command

from app.graph.state import KestrelGraphState
from app.graph.workflow import get_graph
from app.schemas.pr_schema import AgentEvent, AgentEventType, ApprovalDecision, PRInput

logger = logging.getLogger(__name__)


def _config(run_id: str) -> RunnableConfig:
    return {"configurable": {"thread_id": run_id}}


async def start_run(run_id: str, pr: PRInput) -> AsyncIterator[AgentEvent]:
    initial = KestrelGraphState(run_id=run_id, pr=pr)
    async for event in _stream(run_id, initial):
        yield event


async def resume_run(run_id: str, decision: ApprovalDecision) -> AsyncIterator[AgentEvent]:
    async for event in _stream(run_id, Command(resume=decision.model_dump())):
        yield event


async def is_awaiting_approval(run_id: str) -> bool:
    snapshot = await get_graph().aget_state(_config(run_id))
    return "human_approval" in snapshot.next


async def _stream(run_id: str, graph_input: Any) -> AsyncIterator[AgentEvent]:
    graph = get_graph()
    config = _config(run_id)
    interrupted = False
    try:
        async for mode, chunk in graph.astream(
            graph_input, config, stream_mode=["custom", "updates"]
        ):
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
