"""Helpers for emitting AgentEvents from inside LangGraph nodes via the custom stream channel."""

from __future__ import annotations

import asyncio
from typing import Any

from langgraph.config import get_stream_writer

from app.core.config import get_settings
from app.schemas.pr_schema import AgentEvent, AgentEventType, AgentName


def emit(
    run_id: str,
    agent: AgentName,
    type_: AgentEventType,
    message: str,
    data: dict[str, Any] | None = None,
) -> None:
    """Push an AgentEvent onto the graph's `custom` stream (consumed by the SSE endpoint)."""
    event = AgentEvent(run_id=run_id, agent=agent, type=type_, message=message, data=data or {})
    get_stream_writer()(event)


async def simulate_work(multiplier: float = 1.0) -> None:
    """Artificial latency so stubbed agents are watchable in the UI. 0 in tests."""
    delay = get_settings().agent_simulation_delay * multiplier
    if delay > 0:
        await asyncio.sleep(delay)
