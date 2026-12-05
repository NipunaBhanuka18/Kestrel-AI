"""Helpers for emitting AgentEvents from inside LangGraph nodes via the custom stream channel."""

from __future__ import annotations

from typing import Any

from langgraph.config import get_stream_writer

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

