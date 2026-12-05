"""PatchAgent — proposes minimal fix patches, then pauses for Human-in-the-Loop approval."""

from __future__ import annotations

from typing import Any, Final

from langgraph.types import interrupt

from app.agents.events import emit, simulate_work
from app.graph.state import KestrelGraphState
from app.schemas.pr_schema import (
    AgentEventType,
    ApprovalDecision,
    BugFinding,
    PatchProposal,
    PatchStatus,
)
from app.tools import github_mcp

AGENT: Final = "patch_agent"



async def patch_agent(state: KestrelGraphState) -> dict[str, Any]:
    emit(state.run_id, AGENT, AgentEventType.NODE_STARTED,
         f"Drafting minimal patches for {len(state.verified_bugs)} verified bug(s)")
    await simulate_work()

    patches: list[PatchProposal] = []
    for bug in state.verified_bugs:
        patch = _propose(bug)
        patches.append(patch)
        emit(state.run_id, AGENT, AgentEventType.PATCH_PROPOSED, patch.summary,
             {"patch": patch.model_dump(mode="json")})
        await simulate_work(0.4)

    emit(state.run_id, AGENT, AgentEventType.AWAITING_APPROVAL,
         "Patches ready — awaiting human approval before posting to GitHub",
         {"patch_ids": [p.id for p in patches]})
    return {"patches": patches}


async def human_approval(state: KestrelGraphState) -> dict[str, Any]:
    """HITL gate. `interrupt` pauses the graph; resume with Command(resume=ApprovalDecision)."""
    raw = interrupt({"patch_ids": [p.id for p in state.patches]})
    decision = ApprovalDecision.model_validate(raw)

    selected = set(decision.patch_ids) if decision.patch_ids is not None else {p.id for p in state.patches}
    updated: list[PatchProposal] = []
    async with github_mcp.get_github_client() as client:
        for p in state.patches:
            if decision.approved and p.id in selected:
                url = await client.post_patch_comment(state.pr, p)
                updated.append(p.model_copy(update={"status": PatchStatus.POSTED}))
                emit(state.run_id, AGENT, AgentEventType.NODE_PROGRESS, f"Posted patch {p.id}",
                     {"patch_id": p.id, "url": url})
            else:
                updated.append(p.model_copy(update={"status": PatchStatus.REJECTED}))

    emit(state.run_id, AGENT, AgentEventType.NODE_COMPLETED,
         "Patches posted to GitHub" if decision.approved else "Patches rejected by reviewer",
         {"approved": decision.approved})
    return {"patches": updated, "approved": decision.approved}


def _propose(bug: BugFinding) -> PatchProposal:
    # TODO(Phase 3): LLM-generated minimal diff, re-verified in the sandbox before it is proposed.
    # Until then the proposal is an explicit placeholder so a fake fix is never presented as real.
    lines = f":{bug.line_start}-{bug.line_end}" if bug.line_start else ""
    return PatchProposal(
        finding_id=bug.id,
        summary=f"Fix {bug.title} (automated patch generation lands in Phase 3)",
        diff=(
            f"--- a/{bug.file_path}\n+++ b/{bug.file_path}\n"
            "# Kestrel: automated, sandbox-verified patch generation arrives in Phase 3.\n"
            f"# Verified bug: {bug.title}\n"
            f"# Location: {bug.file_path}{lines}\n"
            f"# Reproduce: {bug.proof.command or bug.test_case.run_command}\n"
        ),
    )
