"""Compiled LangGraph workflow.

    START -> context_agent -> breaker_agent -> verifier_agent
          -> (verified bugs? patch_agent -> human_approval : END) -> END

Any node that sets ``state.error`` (GitHub, LLM, or sandbox failure) routes straight to END.
"""

from __future__ import annotations

from enum import Enum
from functools import lru_cache
from types import ModuleType
from typing import Literal

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from pydantic import BaseModel
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from app.agents.breaker_agent import breaker_agent
from app.agents.context_agent import context_agent
from app.agents.patch_agent import human_approval, patch_agent
from app.agents.verifier_agent import verifier_agent
from app.graph import state as state_module
from app.graph.state import KestrelGraphState
from app.schemas import pr_schema


def route_after_context(state: KestrelGraphState) -> Literal["breaker_agent", "__end__"]:
    """Stop early when the PR could not be ingested (not found, private, rate limited, ...)."""
    return "__end__" if state.error else "breaker_agent"


def route_after_breaker(state: KestrelGraphState) -> Literal["verifier_agent", "__end__"]:
    """Stop early when tests could not be generated (LLM not configured / failed)."""
    return "__end__" if state.error else "verifier_agent"


def route_after_verification(state: KestrelGraphState) -> Literal["patch_agent", "__end__"]:
    """Skip patching when verification failed or no bug survived sandbox verification."""
    if state.error:
        return "__end__"
    return "patch_agent" if state.verified_bugs else "__end__"


def checkpoint_allowed_types(*modules: ModuleType) -> list[tuple[str, str]]:
    """(module, class) pairs for every Pydantic model / Enum the checkpointer may deserialize.

    LangGraph's msgpack serde only revives allow-listed types; unregistered types emit a warning today
    and will be blocked in a future release, which would break pause/resume (HITL).
    """
    mods = modules or (pr_schema, state_module)
    return sorted(
        (mod.__name__, name)
        for mod in mods
        for name, obj in vars(mod).items()
        if isinstance(obj, type) and obj.__module__ == mod.__name__ and issubclass(obj, BaseModel | Enum)
    )


def build_graph(checkpointer: BaseCheckpointSaver | None = None) -> CompiledStateGraph:
    builder = StateGraph(KestrelGraphState)
    builder.add_node("context_agent", context_agent)
    builder.add_node("breaker_agent", breaker_agent)
    builder.add_node("verifier_agent", verifier_agent)
    builder.add_node("patch_agent", patch_agent)
    builder.add_node("human_approval", human_approval)

    builder.add_edge(START, "context_agent")
    builder.add_conditional_edges("context_agent", route_after_context, ["breaker_agent", END])
    builder.add_conditional_edges("breaker_agent", route_after_breaker, ["verifier_agent", END])
    builder.add_conditional_edges("verifier_agent", route_after_verification, ["patch_agent", END])
    builder.add_edge("patch_agent", "human_approval")
    builder.add_edge("human_approval", END)

    # TODO: swap InMemorySaver for AsyncPostgresSaver (Supabase) for durable checkpoints.
    serde = JsonPlusSerializer(allowed_msgpack_modules=checkpoint_allowed_types())
    return builder.compile(checkpointer=checkpointer or InMemorySaver(serde=serde))


@lru_cache
def get_graph() -> CompiledStateGraph:
    return build_graph()
