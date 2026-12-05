"""Compiled LangGraph workflow.

    START -> context_agent -> breaker_agent -> verifier_agent
          -> (verified bugs? patch_agent -> human_approval : END) -> END
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from app.agents.breaker_agent import breaker_agent
from app.agents.context_agent import context_agent
from app.agents.patch_agent import human_approval, patch_agent
from app.agents.verifier_agent import verifier_agent
from app.graph.state import KestrelGraphState


def route_after_verification(state: KestrelGraphState) -> Literal["patch_agent", "__end__"]:
    """Skip patching entirely when no bug survived sandbox verification."""
    return "patch_agent" if state.verified_bugs else "__end__"


def build_graph(checkpointer: BaseCheckpointSaver | None = None) -> CompiledStateGraph:
    builder = StateGraph(KestrelGraphState)
    builder.add_node("context_agent", context_agent)
    builder.add_node("breaker_agent", breaker_agent)
    builder.add_node("verifier_agent", verifier_agent)
    builder.add_node("patch_agent", patch_agent)
    builder.add_node("human_approval", human_approval)

    builder.add_edge(START, "context_agent")
    builder.add_edge("context_agent", "breaker_agent")
    builder.add_edge("breaker_agent", "verifier_agent")
    builder.add_conditional_edges("verifier_agent", route_after_verification, ["patch_agent", END])
    builder.add_edge("patch_agent", "human_approval")
    builder.add_edge("human_approval", END)

    # TODO: swap InMemorySaver for AsyncPostgresSaver (Supabase) for durable checkpoints.
    return builder.compile(checkpointer=checkpointer or InMemorySaver())


@lru_cache
def get_graph() -> CompiledStateGraph:
    return build_graph()
