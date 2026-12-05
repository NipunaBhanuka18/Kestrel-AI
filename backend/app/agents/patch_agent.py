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
    TestCategory,
)
from app.tools import github_mcp

AGENT: Final = "patch_agent"

_PATCHES: dict[TestCategory, str] = {
    TestCategory.NULL_STATE: """\
--- a/{path}
+++ b/{path}
@@ -6,3 +6,5 @@
 def apply_discount(order, code):
+    if not code:
+        return order.total
     rate = DISCOUNTS[code.upper()]
     return order.total * (1 - rate)
""",
    TestCategory.LOGIC_FLAW: """\
--- a/{path}
+++ b/{path}
@@ -6,3 +6,3 @@
 def apply_discount(order, code):
     rate = DISCOUNTS[code.upper()]
-    return order.total * (1 - rate)
+    return max(order.total * (1 - min(rate, Decimal("1"))), Decimal("0"))
""",
}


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
    # TODO: replace with LLM-generated patch, re-verified in sandbox before proposing.
    template = _PATCHES.get(bug.test_case.category, "--- a/{path}\n+++ b/{path}\n")
    return PatchProposal(
        finding_id=bug.id,
        summary=f"Fix {bug.title}",
        diff=template.format(path=bug.file_path),
    )
