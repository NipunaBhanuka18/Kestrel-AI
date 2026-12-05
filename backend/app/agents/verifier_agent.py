"""SandboxVerifierNode — executes adversarial tests in an isolated E2B microVM.

Zero-false-positive filter (docs/ARCHITECTURE.md §4), per test:

1. Run on HEAD. ``passed`` -> discard (hypothesis disproven). ``timeout`` -> discard (inconclusive).
   ``harness_error`` (syntax/import/collection errors, exceptions raised by the test itself) -> discard.
2. ``assertion`` / ``crash`` -> re-run (``VERIFIER_DETERMINISM_RERUNS``); any change in the failure
   signature -> discard as flaky.
3. Base-branch check (when the target file exists at base): the same test runs against the base workspace.
   An identical failure means the bug pre-dates the PR -> discard (not blamed on this PR).
4. Survivors become ``BugFinding``s carrying the full ``VerificationProof``.
"""

from __future__ import annotations

import asyncio
from typing import Any, Final

from app.agents.events import emit
from app.core.config import Settings, get_settings
from app.graph.state import KestrelGraphState
from app.schemas.pr_schema import (
    AdversarialTestCase,
    AgentEventType,
    BaseResult,
    BugFinding,
    DiffContext,
    VerificationProof,
)
from app.tools import github_mcp, sandbox_runner
from app.tools.failure_classifier import Classification, classify
from app.tools.sandbox_runner import (
    TOOLS_DIR,
    WORKSPACE_ROOTS,
    ExecutionResult,
    SandboxError,
    SandboxNotConfiguredError,
    SandboxSession,
)

AGENT: Final = "verifier_agent"
PYTEST_SETUP: Final = "python -m pip install -q --disable-pip-version-check pytest"
TSX_SETUP: Final = f"npm install --silent --no-save --no-package-lock --prefix {TOOLS_DIR} tsx"


def setup_plan(tests: list[AdversarialTestCase]) -> list[str]:
    """Unique setup commands: runtime tooling first, then the breaker's allow-listed installs."""
    cmds: list[str] = []
    if any(t.language == "python" for t in tests):
        cmds.append(PYTEST_SETUP)
    if any(t.language == "typescript" for t in tests):
        cmds.append(TSX_SETUP)
    for t in tests:
        cmds += t.setup_commands
    return list(dict.fromkeys(cmds))


def _classify(test: AdversarialTestCase, res: ExecutionResult) -> Classification:
    return classify(test.language, res.exit_code, res.output, test.test_filename, WORKSPACE_ROOTS,
                    timed_out=res.timed_out)


def _base_feasible(test: AdversarialTestCase, ctx: DiffContext) -> bool:
    f = next((f for f in ctx.files if f.path == test.target_file), None)
    return f is not None and f.status in ("modified", "renamed", "changed")


def _finding_lines(test: AdversarialTestCase, ctx: DiffContext, cls: Classification) -> tuple[int | None, int | None]:
    for s in ctx.modified_symbols:
        if s.file_path == test.target_file and test.target_symbol in (s.qualified_name, s.name):
            return s.start_line, s.end_line
    target_frames = [f for f in cls.frames if f.file.endswith("/" + test.target_file)]
    if target_frames:
        return target_frames[-1].line, target_frames[-1].line
    return None, None


async def _base_files(gh: github_mcp.GitHubMCPClient, ctx: DiffContext) -> dict[str, str | None]:
    """Changed files reverted to BASE: modified/renamed -> base content, added -> absent."""
    out: dict[str, str | None] = {}

    async def load(path: str, base_path: str) -> tuple[str, str | None, bool]:
        fc = await gh.get_file_contents(ctx.owner, ctx.repo, base_path, ctx.base_sha)
        return path, fc.content, fc.skipped_reason == "not_found"

    jobs = []
    for f in ctx.files:
        if f.status == "added":
            out[f.path] = None
        elif f.status == "renamed" and f.previous_path:
            out[f.path] = None
            jobs.append(load(f.previous_path, f.previous_path))
        elif f.status in ("modified", "changed", "removed"):
            jobs.append(load(f.path, f.path))
    for path, content, missing in await asyncio.gather(*jobs):
        if content is not None or missing:
            out[path] = content  # unreadable (binary/too large) files keep their HEAD version
    return out


async def verifier_agent(state: KestrelGraphState) -> dict[str, Any]:
    ctx = state.diff_context
    assert ctx is not None, "verifier_agent requires diff_context"
    run = state.run_id
    s: Settings = get_settings()
    tests = state.test_cases

    if not tests:
        emit(run, AGENT, AgentEventType.NODE_STARTED, "No adversarial tests to execute")
        emit(run, AGENT, AgentEventType.NODE_COMPLETED, "0 verified bug(s): nothing to verify",
             {"verified": 0, "discarded": 0})
        return {"proofs": [], "verified_bugs": []}

    try:
        runner = sandbox_runner.get_sandbox_runner()
    except SandboxNotConfiguredError as exc:
        emit(run, AGENT, AgentEventType.NODE_STARTED, "Preparing isolated sandbox")
        emit(run, AGENT, AgentEventType.ERROR, str(exc), {"error_type": "SandboxNotConfiguredError"})
        return {"error": str(exc)}

    emit(run, AGENT, AgentEventType.NODE_STARTED,
         f"Booting an ephemeral {runner.provider.upper()} microVM to execute {len(tests)} test(s) "
         f"against {ctx.head_sha[:7]}")

    proofs: list[VerificationProof] = []
    verified: list[BugFinding] = []
    discarded = 0

    def discard(test: AdversarialTestCase, reason: str, detail: str, proof: VerificationProof) -> None:
        nonlocal discarded
        discarded += 1
        proofs.append(proof)
        emit(run, AGENT, AgentEventType.FINDING_DISCARDED, f"Discarded ({reason}): {test.title} — {detail}",
             {"test_case_id": test.id, "reason": reason, "detail": detail, "exit_code": proof.exit_code})

    try:
        async with github_mcp.get_github_client() as gh:
            snapshot, why = await gh.download_tarball(ctx.owner, ctx.repo, ctx.head_sha, s.sandbox_max_snapshot_bytes)
            async with runner.session(ctx, snapshot) as sbx:
                emit(run, AGENT, AgentEventType.NODE_PROGRESS,
                     "Sandbox ready with " + (
                         f"a full repository snapshot ({len(snapshot or b'') / 1_048_576:.1f} MB)"
                         if sbx.snapshot_mode == "tarball"
                         else f"changed + related files only (snapshot unavailable: {why})"),
                     {"snapshot_mode": sbx.snapshot_mode})

                for res in await sbx.run_setup(setup_plan(tests)):
                    ok = res.exit_code == 0
                    emit(run, AGENT, AgentEventType.NODE_PROGRESS,
                         f"Setup {'ok' if ok else f'failed (exit {res.exit_code})'}: {res.command[:120]}",
                         {"command": res.command, "exit_code": res.exit_code, "duration_ms": res.duration_ms})

                # Dependencies are installed; cut the network before any PR code executes (fail closed).
                if s.sandbox_network_isolation:
                    await sbx.isolate_network()
                    emit(run, AGENT, AgentEventType.NODE_PROGRESS,
                         "Network locked for test execution: egress and DNS blocked, privilege escalation disabled "
                         "(verified by probe)", {"network_isolated": True})
                else:
                    emit(run, AGENT, AgentEventType.NODE_PROGRESS,
                         "WARNING: network isolation disabled (SANDBOX_NETWORK_ISOLATION=false); tests run with "
                         "internet access", {"network_isolated": False})

                base_prepared = False
                for i, test in enumerate(tests, 1):
                    emit(run, AGENT, AgentEventType.NODE_PROGRESS,
                         f"[{i}/{len(tests)}] Executing {test.test_filename} ({test.category}) on HEAD",
                         {"test_case_id": test.id})
                    res = await sbx.execute(test, "head")
                    cls = _classify(test, res)
                    proof = _proof(test, res, cls, sbx.provider)

                    if not cls.is_bug_candidate:
                        reason = {"passed": "hypothesis disproven", "timeout": "timed out",
                                  "harness_error": "broken test"}.get(cls.kind, cls.kind)
                        discard(test, reason, cls.detail, proof)
                        continue

                    # Determinism: identical signature on every re-run.
                    deterministic = True
                    for _ in range(s.verifier_determinism_reruns):
                        again = _classify(test, await sbx.execute(test, "head"))
                        if again.signature != cls.signature or again.kind != cls.kind:
                            deterministic = False
                            break
                    proof = proof.model_copy(update={"deterministic": deterministic,
                                                     "reruns": s.verifier_determinism_reruns})
                    if not deterministic:
                        discard(test, "flaky", "failure signature changed between runs", proof)
                        continue

                    # Base-branch sanity check.
                    base_result: BaseResult = "not_applicable"
                    if s.verifier_base_check and _base_feasible(test, ctx):
                        try:
                            if not base_prepared:
                                await sbx.prepare_base(await _base_files(gh, ctx))
                                base_prepared = True
                            base_cls = _classify(test, await sbx.execute(test, "base"))
                            if base_cls.kind == "passed":
                                base_result = "passed"
                            elif base_cls.is_bug_candidate:
                                same = base_cls.comparison_key() == cls.comparison_key()
                                base_result = "failed_same" if same else "failed_different"
                            else:
                                base_result = "error"
                        except (SandboxError, github_mcp.GitHubError) as exc:
                            base_result = "error"
                            emit(run, AGENT, AgentEventType.NODE_PROGRESS, f"Base-branch check unavailable: {exc}")
                    proof = proof.model_copy(update={"base_result": base_result})
                    if base_result == "failed_same":
                        discard(test, "pre-existing", "fails identically on the base branch, so not introduced by "
                                "this PR", proof)
                        continue

                    proofs.append(proof)
                    line_start, line_end = _finding_lines(test, ctx, cls)
                    finding = BugFinding(
                        title=test.title or f"{test.target_symbol}: {test.category.replace('_', ' ')}",
                        description=test.hypothesis,
                        severity=test.severity,
                        file_path=test.target_file,
                        line_start=line_start,
                        line_end=line_end,
                        test_case=test,
                        proof=proof,
                    )
                    verified.append(finding)
                    emit(run, AGENT, AgentEventType.FINDING_VERIFIED,
                         f"Verified bug ({cls.kind}, {cls.exception_type}): {finding.title}",
                         {"finding": finding.model_dump(mode="json")})
    except SandboxError as exc:
        emit(run, AGENT, AgentEventType.ERROR, str(exc), {"error_type": "SandboxError"})
        return {"error": str(exc)}
    except github_mcp.GitHubError as exc:
        emit(run, AGENT, AgentEventType.ERROR, str(exc), {"error_type": type(exc).__name__})
        return {"error": str(exc)}

    emit(run, AGENT, AgentEventType.NODE_COMPLETED,
         f"{len(verified)} verified bug(s), {discarded} false positive(s) discarded",
         {"verified": len(verified), "discarded": discarded})
    return {"proofs": proofs, "verified_bugs": verified}


def _proof(test: AdversarialTestCase, res: ExecutionResult, cls: Classification, provider: Any) -> VerificationProof:
    return VerificationProof(
        test_case_id=test.id,
        passed=cls.kind == "passed",
        exit_code=res.exit_code,
        stdout=res.stdout,
        stderr=res.stderr,
        duration_ms=res.duration_ms,
        sandbox_provider=provider,
        command=res.command,
        failure_kind=cls.kind,
        exception_type=cls.exception_type,
        failure_signature=cls.signature,
    )
