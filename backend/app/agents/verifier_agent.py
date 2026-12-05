"""SandboxVerifierNode — runs adversarial tests in isolation.

Rule: a finding survives ONLY if its test FAILS. Passing tests are discarded.
"""

from __future__ import annotations

import asyncio
from typing import Any, Final

from app.agents.events import emit, simulate_work
from app.graph.state import KestrelGraphState
from app.schemas.pr_schema import (
    AdversarialTestCase,
    AgentEventType,
    BugFinding,
    Severity,
    TestCategory,
)
from app.tools import sandbox_runner

AGENT: Final = "verifier_agent"

_SEVERITY: dict[TestCategory, Severity] = {
    TestCategory.NULL_STATE: Severity.HIGH,
    TestCategory.LOGIC_FLAW: Severity.CRITICAL,
    TestCategory.TYPE_MISMATCH: Severity.MEDIUM,
    TestCategory.EDGE_CASE: Severity.MEDIUM,
    TestCategory.CONCURRENCY: Severity.HIGH,
}


async def verifier_agent(state: KestrelGraphState) -> dict[str, Any]:
    ctx = state.diff_context
    assert ctx is not None, "verifier_agent requires diff_context"
    emit(state.run_id, AGENT, AgentEventType.NODE_STARTED,
         f"Executing {len(state.test_cases)} test(s) against {ctx.head_sha[:7]} in isolated sandbox")
    await simulate_work()

    runner = sandbox_runner.get_sandbox_runner()
    proofs = await asyncio.gather(*(runner.run_test(t, ctx) for t in state.test_cases))

    verified: list[BugFinding] = []
    for test, proof in zip(state.test_cases, proofs, strict=True):
        await simulate_work(0.4)
        if proof.passed:
            emit(state.run_id, AGENT, AgentEventType.FINDING_DISCARDED,
                 f"Test passed — hypothesis rejected: {test.hypothesis}",
                 {"test_case_id": test.id})
            continue
        finding = _to_finding(test, proof)
        verified.append(finding)
        emit(state.run_id, AGENT, AgentEventType.FINDING_VERIFIED,
             f"Verified bug: {finding.title}", {"finding": finding.model_dump(mode="json")})

    emit(state.run_id, AGENT, AgentEventType.NODE_COMPLETED,
         f"{len(verified)} verified bug(s), {len(proofs) - len(verified)} false positive(s) discarded",
         {"verified": len(verified), "discarded": len(proofs) - len(verified)})
    return {"proofs": list(proofs), "verified_bugs": verified}


def _to_finding(test: AdversarialTestCase, proof: Any) -> BugFinding:
    return BugFinding(
        title=f"{test.target_symbol}: {test.category.replace('_', ' ')}",
        description=test.hypothesis,
        severity=_SEVERITY[test.category],
        file_path=test.target_file,
        line_start=7,
        line_end=8,
        test_case=test,
        proof=proof,
    )
