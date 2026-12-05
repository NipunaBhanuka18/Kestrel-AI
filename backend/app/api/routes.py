"""HTTP + SSE endpoints."""

from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import uuid4

from fastapi import APIRouter, HTTPException, status
from sse_starlette.sse import EventSourceResponse, ServerSentEvent

from app.graph.runner import (
    RunBusyError,
    RunCapacityError,
    is_awaiting_approval,
    reserve,
    resume_run,
    start_run,
)
from app.schemas.pr_schema import AgentEvent, ApprovalDecision, PRInput

router = APIRouter()


async def _to_sse(events: AsyncIterator[AgentEvent]) -> AsyncIterator[ServerSentEvent]:
    i = 0
    try:
        async for event in events:
            yield ServerSentEvent(data=event.model_dump_json(), id=str(i))
            i += 1
    finally:
        # Client disconnects cancel this generator; close the pipeline generator so its cleanup
        # (sandbox teardown, checkpoint deletion, slot release) runs deterministically.
        aclose = getattr(events, "aclose", None)
        if aclose is not None:
            await aclose()


@router.post("/analyze", summary="Analyze a PR; streams AgentEvent JSON via SSE")
async def analyze(pr: PRInput) -> EventSourceResponse:
    run_id = uuid4().hex
    try:
        await reserve(run_id)
    except RunCapacityError:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "Too many analyses are running; try again shortly"
        ) from None
    return EventSourceResponse(_to_sse(start_run(run_id, pr)), headers={"X-Run-Id": run_id})


@router.post(
    "/runs/{run_id}/approve",
    summary="Resume a paused run with a Human-in-the-Loop decision; streams remaining events",
)
async def approve(run_id: str, decision: ApprovalDecision) -> EventSourceResponse:
    if not await is_awaiting_approval(run_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No run awaiting approval with that id")
    try:
        await reserve(run_id)
    except RunBusyError:
        raise HTTPException(status.HTTP_409_CONFLICT, "This run is already being resumed") from None
    except RunCapacityError:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "Too many analyses are running; try again shortly"
        ) from None
    return EventSourceResponse(_to_sse(resume_run(run_id, decision)))
