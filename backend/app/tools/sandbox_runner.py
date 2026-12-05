"""Isolated sandbox execution for adversarial tests.

Target design: E2B (`e2b_code_interpreter.AsyncSandbox`) when E2B_API_KEY is set, Docker fallback
otherwise. The current implementation simulates execution deterministically so the pipeline runs
end-to-end without external services.
"""

from __future__ import annotations

import time
from typing import Protocol

from app.core.config import Settings, get_settings
from app.schemas.pr_schema import AdversarialTestCase, DiffContext, TestCategory, VerificationProof


class SandboxRunner(Protocol):
    async def run_test(
        self, test_case: AdversarialTestCase, context: DiffContext
    ) -> VerificationProof: ...


# Categories the simulated sandbox treats as reproducing a real failure.
_SIMULATED_FAILING = {TestCategory.NULL_STATE, TestCategory.LOGIC_FLAW}


class E2BSandboxRunner:
    """Executes tests in an E2B sandbox (stubbed)."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()

    async def run_test(
        self, test_case: AdversarialTestCase, context: DiffContext
    ) -> VerificationProof:
        # TODO: real implementation —
        #   async with AsyncSandbox(api_key=...) as sbx:
        #       checkout context.head_sha, write test file, run pytest, collect output.
        start = time.perf_counter()
        fails = test_case.category in _SIMULATED_FAILING
        stdout = f"collected 1 item\n\n{test_case.id}.py::test_{test_case.target_symbol} "
        if fails:
            stdout += "FAILED\n"
            stderr = _simulated_traceback(test_case)
        else:
            stdout += "PASSED\n"
            stderr = ""
        return VerificationProof(
            test_case_id=test_case.id,
            passed=not fails,
            exit_code=1 if fails else 0,
            stdout=stdout,
            stderr=stderr,
            duration_ms=int((time.perf_counter() - start) * 1000) + 412,
            sandbox_provider="simulated",
        )


def _simulated_traceback(test_case: AdversarialTestCase) -> str:
    if test_case.category is TestCategory.NULL_STATE:
        return (
            "Traceback (most recent call last):\n"
            f'  File "{test_case.target_file}", line 7, in {test_case.target_symbol}\n'
            "    rate = DISCOUNTS[code.upper()]\n"
            "AttributeError: 'NoneType' object has no attribute 'upper'\n"
        )
    return (
        f"AssertionError: assert Decimal('-20.00') >= Decimal('0')\n"
        f"  where Decimal('-20.00') = {test_case.target_symbol}(Order(total=Decimal('100')), 'VIP')\n"
    )


def get_sandbox_runner() -> SandboxRunner:
    return E2BSandboxRunner()
