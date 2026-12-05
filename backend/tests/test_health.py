"""Smoke tests: health endpoint, graph compilation, routing, and the end-to-end SSE stream."""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from httpx import AsyncClient

from app.graph import runner
from app.graph.state import KestrelGraphState
from app.graph.workflow import build_graph, route_after_verification
from app.schemas.pr_schema import (
    AdversarialTestCase,
    AgentEvent,
    AgentEventType,
    ApprovalDecision,
    DiffContext,
    PRInput,
    VerificationProof,
)
from app.tools import sandbox_runner

PR_URL = "https://github.com/acme/api/pull/42"


def _parse_sse(body: str) -> list[AgentEvent]:
    events = []
    for line in body.splitlines():
        if line.startswith("data:"):
            events.append(AgentEvent.model_validate(json.loads(line[5:].strip())))
    return events


async def test_health(client: AsyncClient) -> None:
    resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_graph_compiles() -> None:
    graph = build_graph()
    nodes = set(graph.get_graph().nodes)
    assert {"context_agent", "breaker_agent", "verifier_agent", "patch_agent", "human_approval"} <= nodes


def test_routing_skips_patch_when_no_bugs() -> None:
    state = KestrelGraphState(run_id="r", pr=PRInput(pr_url=PR_URL))
    assert route_after_verification(state) == "__end__"


def test_pr_input_parsing() -> None:
    pr = PRInput(pr_url=PR_URL + "/")
    assert (pr.owner, pr.repo, pr.number) == ("acme", "api", 42)
    with pytest.raises(ValueError):
        PRInput(pr_url="https://gitlab.com/acme/api/merge_requests/1")


async def test_analyze_rejects_bad_url(client: AsyncClient) -> None:
    resp = await client.post("/api/v1/analyze", json={"pr_url": "not-a-url"})
    assert resp.status_code == 422


async def test_analyze_streams_and_pauses_for_approval(client: AsyncClient) -> None:
    resp = await client.post("/api/v1/analyze", json={"pr_url": PR_URL})
    assert resp.status_code == 200
    run_id = resp.headers["x-run-id"]
    events = _parse_sse(resp.text)

    agents_started = [e.agent for e in events if e.type == AgentEventType.NODE_STARTED]
    assert agents_started == ["context_agent", "breaker_agent", "verifier_agent", "patch_agent"]
    assert sum(e.type == AgentEventType.FINDING_VERIFIED for e in events) == 2
    assert sum(e.type == AgentEventType.FINDING_DISCARDED for e in events) == 1
    assert events[-1].type == AgentEventType.AWAITING_APPROVAL

    resp = await client.post(f"/api/v1/runs/{run_id}/approve", json={"approved": True})
    assert resp.status_code == 200
    resumed = _parse_sse(resp.text)
    assert resumed[-1].type == AgentEventType.PIPELINE_COMPLETED
    assert resumed[-1].data["approved"] is True


async def test_approve_unknown_run_404(client: AsyncClient) -> None:
    resp = await client.post("/api/v1/runs/nope/approve", json={"approved": True})
    assert resp.status_code == 404


async def test_all_tests_pass_skips_patch(monkeypatch: pytest.MonkeyPatch) -> None:
    class AlwaysPasses:
        async def run_test(self, test_case: AdversarialTestCase, context: DiffContext) -> VerificationProof:
            return VerificationProof(test_case_id=test_case.id, passed=True, exit_code=0, duration_ms=1)

    monkeypatch.setattr(sandbox_runner, "get_sandbox_runner", lambda: AlwaysPasses())
    events = [e async for e in runner.start_run(uuid4().hex, PRInput(pr_url=PR_URL))]

    assert not any(e.type == AgentEventType.FINDING_VERIFIED for e in events)
    assert not any(e.agent == "patch_agent" and e.type == AgentEventType.NODE_STARTED for e in events)
    assert events[-2].type == AgentEventType.NODE_SKIPPED and events[-2].agent == "patch_agent"
    assert events[-1].type == AgentEventType.PIPELINE_COMPLETED


def test_bug_finding_rejects_passing_proof() -> None:
    from app.schemas.pr_schema import BugFinding, Severity, TestCategory

    tc = AdversarialTestCase(target_file="a.py", target_symbol="f", category=TestCategory.EDGE_CASE,
                             hypothesis="h", test_code="pass")
    with pytest.raises(ValueError):
        BugFinding(title="t", description="d", severity=Severity.LOW, file_path="a.py", test_case=tc,
                   proof=VerificationProof(test_case_id=tc.id, passed=True, exit_code=0, duration_ms=0))


def test_approval_decision_defaults() -> None:
    assert ApprovalDecision(approved=False).patch_ids is None
