"""ContextAgent — fetches PR diff, metadata, and surrounding file context."""

from __future__ import annotations

from typing import Any, Final

from app.agents.events import emit, simulate_work
from app.graph.state import KestrelGraphState
from app.schemas.pr_schema import AgentEventType
from app.tools import github_mcp

AGENT: Final = "context_agent"


async def context_agent(state: KestrelGraphState) -> dict[str, Any]:
    pr = state.pr
    emit(state.run_id, AGENT, AgentEventType.NODE_STARTED,
         f"Fetching {pr.owner}/{pr.repo}#{pr.number} via GitHub MCP")
    await simulate_work()

    client = github_mcp.get_github_client()
    ctx = await client.fetch_diff_context(pr)

    emit(state.run_id, AGENT, AgentEventType.NODE_PROGRESS,
         f"Loaded {len(ctx.files)} changed file(s) on {ctx.head_ref}",
         {"files": [f.path for f in ctx.files], "head_sha": ctx.head_sha})
    await simulate_work(0.5)

    emit(state.run_id, AGENT, AgentEventType.NODE_COMPLETED,
         f'Context ready: "{ctx.title}" by @{ctx.author}',
         {"title": ctx.title, "author": ctx.author, "language": ctx.language})
    return {"diff_context": ctx}
