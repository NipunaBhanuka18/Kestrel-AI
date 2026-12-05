"""Phase 0–2 hardening: sandbox network isolation, run lifecycle, resilience edge cases."""

from __future__ import annotations

import shlex
from collections.abc import Iterator
from uuid import uuid4

import pytest
from httpx import AsyncClient

from app.agents.breaker_agent import build_user_prompt
from app.core.config import get_settings
from app.graph import runner
from app.graph.workflow import get_graph
from app.schemas.pr_schema import (
    AgentEvent,
    AgentEventType,
    ApprovalDecision,
    DiffContext,
    ModifiedSymbol,
    PRInput,
)
from app.tools import ast_analyzer, sandbox_runner
from app.tools.failure_classifier import classify_node, classify_pytest
from app.tools.sandbox_runner import ENV_KEYS, REPO_DIR, WORKSPACE_ROOTS, E2BSandboxRunner, isolate_command
from tests.fakes import BASE_SHA, HEAD_SHA, NUMBER, OWNER, PR_META, REPO, FakeE2B, FakeGitHub

PR_URL = f"https://github.com/{OWNER}/{REPO}/pull/{NUMBER}"


async def _run(url: str = PR_URL, run_id: str | None = None) -> list[AgentEvent]:
    return [e async for e in runner.start_run(run_id or uuid4().hex, PRInput(pr_url=url))]


def _msgs(events: list[AgentEvent]) -> list[str]:
    return [e.message for e in events]


@pytest.fixture
def settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    """Change settings via env for one test, then restore the cached Settings."""
    get_settings.cache_clear()
    yield monkeypatch
    monkeypatch.undo()
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Network isolation
# ---------------------------------------------------------------------------


def test_isolation_wrapper_shape() -> None:
    cmd = "python -m pytest -q 'test it.py' && echo \"done\""
    wrapped = isolate_command(cmd, 1000, 1000)
    assert wrapped.startswith(f"sudo -n --preserve-env={','.join(ENV_KEYS)} unshare --net -- ")
    for flag in ("--reuid=1000", "--regid=1000", "--no-new-privs", "--inh-caps=-all", "--bounding-set=-all"):
        assert flag in wrapped
    assert "ip link set lo up" in wrapped
    assert shlex.split(wrapped)[-1] == cmd  # the test command survives quoting byte-for-byte


async def test_tests_only_run_inside_verified_isolation(fake_e2b: FakeE2B) -> None:
    events = await _run()
    sbx = fake_e2b.last
    assert sbx.unisolated_test_runs == []  # no PR code ever ran with network access
    assert any("isolation_probe" in c for c in sbx.isolated_commands)
    assert sum("pytest" in c for c in sbx.isolated_commands) >= 3
    log = [c for c, _ in sbx.commands_log]
    probe_at = next(i for i, c in enumerate(log) if "isolation_probe" in c)
    setup_at = max(i for i, c in enumerate(log) if "pip install" in c)
    first_test_at = next(i for i, c in enumerate(log) if "pytest" in c and "pip install" not in c)
    assert setup_at < probe_at < first_test_at  # install deps -> lock network -> run PR code
    assert any(m.startswith("Network locked for test execution") for m in _msgs(events))


async def test_isolation_failure_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = FakeE2B(isolation_broken=True)
    monkeypatch.setattr(sandbox_runner, "get_sandbox_runner", lambda: E2BSandboxRunner(sandbox_factory=factory))
    events = await _run()
    sbx = factory.last
    assert events[-1].type == AgentEventType.ERROR and events[-1].data["error_type"] == "SandboxError"
    assert "Network isolation could not be verified" in events[-1].message
    assert not any("pytest" in c for c in sbx.isolated_commands) and sbx.unisolated_test_runs == []
    assert not any(e.type == AgentEventType.FINDING_VERIFIED for e in events)
    assert sbx.killed


async def test_isolation_can_be_disabled_explicitly(settings_env: pytest.MonkeyPatch, fake_e2b: FakeE2B) -> None:
    settings_env.setenv("SANDBOX_NETWORK_ISOLATION", "false")
    events = await _run()
    assert any(m.startswith("WARNING: network isolation disabled") for m in _msgs(events))
    assert fake_e2b.last.isolated_commands == [] and fake_e2b.last.unisolated_test_runs


T = "test_kestrel_x.py"


@pytest.mark.parametrize(
    ("exc_line", "frame_file"),
    [
        ("socket.gaierror: [Errno -3] Temporary failure in name resolution", f"{REPO_DIR}/pkg/client.py"),
        ("ConnectionRefusedError: [Errno 111] Connection refused", f"{REPO_DIR}/pkg/client.py"),
        ("requests.exceptions.ConnectionError: HTTPSConnectionPool(host='api.x.com')", f"{REPO_DIR}/pkg/client.py"),
        ("OSError: [Errno 101] Network is unreachable", f"{REPO_DIR}/pkg/client.py"),
    ],
)
def test_network_failures_in_product_code_are_not_bugs(exc_line: str, frame_file: str) -> None:
    out = ("Traceback (most recent call last):\n"
           f'  File "{REPO_DIR}/{T}", line 3, in test_case\n    fetch()\n'
           f'  File "{frame_file}", line 9, in fetch\n    return get(URL)\n{exc_line}\n')
    cls = classify_pytest(1, out, T, WORKSPACE_ROOTS)
    assert cls.kind == "harness_error" and "network access is blocked" in cls.detail


@pytest.mark.parametrize(
    "header",
    ["Error: getaddrinfo ENOTFOUND api.example.com", "TypeError: fetch failed"],
)
def test_node_network_failures_are_not_bugs(header: str) -> None:
    out = f"{header}\n    at fetchIt (file://{REPO_DIR}/src/api.js:4:9)\n    at file://{REPO_DIR}/k.test.mjs:3:1\n"
    assert classify_node(1, out, "k.test.mjs", WORKSPACE_ROOTS).kind == "harness_error"


def test_real_crashes_still_count_as_bugs() -> None:
    out = ("Traceback (most recent call last):\n"
           f'  File "{REPO_DIR}/{T}", line 3, in test_case\n    parse("")\n'
           f'  File "{REPO_DIR}/pkg/p.py", line 5, in parse\n    return s[0]\nIndexError: string index out of range\n')
    assert classify_pytest(1, out, T, WORKSPACE_ROOTS).kind == "crash"


# ---------------------------------------------------------------------------
# Run lifecycle
# ---------------------------------------------------------------------------


async def _checkpoint_values(run_id: str) -> dict:  # type: ignore[type-arg]
    return dict((await get_graph().aget_state({"configurable": {"thread_id": run_id}})).values)


async def test_checkpoints_are_released(fake_llm) -> None:  # type: ignore[no-untyped-def]
    from app.tools.llm import BreakerPlan
    from tests.fakes import py_spec

    # paused run keeps its checkpoint until resumed, then it is deleted
    paused = uuid4().hex
    events = await _run(run_id=paused)
    assert events[-1].type == AgentEventType.AWAITING_APPROVAL and await _checkpoint_values(paused)
    resumed = [e async for e in runner.resume_run(paused, ApprovalDecision(approved=False))]
    assert resumed[-1].type == AgentEventType.PIPELINE_COMPLETED
    assert await _checkpoint_values(paused) == {}

    # completed (clean) run is deleted immediately
    fake_llm.parsed = BreakerPlan.model_validate({"analysis": "a", "tests": [py_spec("ok", "pass")]})
    clean = uuid4().hex
    await _run(run_id=clean)
    assert await _checkpoint_values(clean) == {}
    assert runner.active_runs() == 0


async def test_expired_pending_approvals_are_swept(settings_env: pytest.MonkeyPatch) -> None:
    paused = uuid4().hex
    await _run(run_id=paused)
    assert await runner.is_awaiting_approval(paused)
    runner._awaiting[paused] -= 10**6  # pretend it has been pending for ~11 days
    await runner.reserve("another-run")
    runner._active.discard("another-run")
    assert not await runner.is_awaiting_approval(paused)


async def test_concurrency_cap_returns_429(client: AsyncClient, settings_env: pytest.MonkeyPatch) -> None:
    settings_env.setenv("MAX_CONCURRENT_RUNS", "1")
    runner._active.add("busy-run")
    try:
        resp = await client.post("/api/v1/analyze", json={"pr_url": PR_URL})
        assert resp.status_code == 429
    finally:
        runner._active.discard("busy-run")
    assert (await client.post("/api/v1/analyze", json={"pr_url": PR_URL})).status_code == 200


async def test_duplicate_approval_returns_409(client: AsyncClient) -> None:
    resp = await client.post("/api/v1/analyze", json={"pr_url": PR_URL})
    run_id = resp.headers["x-run-id"]
    runner._active.add(run_id)  # simulate an approval stream already in flight
    try:
        dup = await client.post(f"/api/v1/runs/{run_id}/approve", json={"approved": True})
        assert dup.status_code == 409
    finally:
        runner._active.discard(run_id)
    ok = await client.post(f"/api/v1/runs/{run_id}/approve", json={"approved": True})
    assert ok.status_code == 200


async def test_client_disconnect_mid_verification_cleans_up(fake_e2b: FakeE2B) -> None:
    run_id = uuid4().hex
    gen = runner.start_run(run_id, PRInput(pr_url=PR_URL))
    async for event in gen:
        if event.message.startswith("[1/"):  # first test about to execute inside the microVM
            break
    await gen.aclose()  # what the SSE layer does when the browser disconnects
    assert fake_e2b.last.killed
    assert runner.active_runs() == 0
    assert await _checkpoint_values(run_id) == {}


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


def test_pathological_python_does_not_crash_the_analyzer() -> None:
    src = "x = " + "1 + " * 60000 + "1\n"
    assert ast_analyzer.extract_python_symbols(src) == []
    assert ast_analyzer._python_imports(src, "x.py") == []


async def test_empty_pr_completes_cleanly(fake_github: FakeGitHub, fake_llm, fake_e2b: FakeE2B) -> None:  # type: ignore[no-untyped-def]
    fake_github.extra_prs[9] = ({**PR_META, "number": 9}, [])
    events = await _run(f"https://github.com/{OWNER}/{REPO}/pull/9")
    assert fake_llm.calls == [] and fake_e2b.created == []
    assert events[-2].type == AgentEventType.NODE_SKIPPED and events[-1].type == AgentEventType.PIPELINE_COMPLETED


def test_prompt_symbol_list_is_bounded() -> None:
    syms = [ModifiedSymbol(file_path="a.py", name=f"f{i}", qualified_name=f"f{i}", kind="function",
                           start_line=i + 1, end_line=i + 1) for i in range(500)]
    ctx = DiffContext(owner=OWNER, repo=REPO, number=NUMBER, title="t", author="a", base_ref="main",
                      base_sha=BASE_SHA, head_ref="f", head_sha=HEAD_SHA, modified_symbols=syms)
    prompt, _ = build_user_prompt(ctx, budget=1_000_000, max_tests=5)
    assert "- … and 300 more" in prompt and ":: f199 " in prompt and ":: f200 " not in prompt


async def test_patch_placeholder_pauses_then_resolves() -> None:
    run_id = uuid4().hex
    events = await _run(run_id=run_id)
    proposed = [e for e in events if e.type == AgentEventType.PATCH_PROPOSED]
    assert len(proposed) == 2 and events[-1].type == AgentEventType.AWAITING_APPROVAL
    patch = proposed[0].data["patch"]
    assert "lands in Phase 3" in patch["summary"] and "arrives in Phase 3" in patch["diff"]
    assert "# Reproduce: python -m pytest" in patch["diff"] and patch["status"] == "pending_approval"
    resumed = [e async for e in runner.resume_run(run_id, ApprovalDecision(approved=False))]
    assert resumed[-2].message == "Patches rejected by reviewer"
    assert resumed[-1].data == {"verified_bugs": 2, "tests_run": 3, "approved": False}
