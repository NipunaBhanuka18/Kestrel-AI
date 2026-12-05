"""BreakerAgent — generates concrete, runnable adversarial tests (stubbed; no LLM yet)."""

from __future__ import annotations

from typing import Any, Final

from app.agents.events import emit, simulate_work
from app.graph.state import KestrelGraphState
from app.schemas.pr_schema import AdversarialTestCase, AgentEventType, TestCategory

AGENT: Final = "breaker_agent"


async def breaker_agent(state: KestrelGraphState) -> dict[str, Any]:
    ctx = state.diff_context
    assert ctx is not None, "breaker_agent requires diff_context"
    emit(state.run_id, AGENT, AgentEventType.NODE_STARTED,
         "Analyzing diff for edge cases, null states, type mismatches, and logic flaws")
    await simulate_work()

    target = ctx.files[0].path if ctx.files else "unknown.py"
    # TODO: replace with a structured-output LLM call (traced via Langfuse).
    tests = [
        AdversarialTestCase(
            target_file=target,
            target_symbol="apply_discount",
            category=TestCategory.NULL_STATE,
            hypothesis="apply_discount crashes when no discount code is supplied (code=None).",
            test_code=(
                "def test_apply_discount_none_code():\n"
                "    order = Order(total=Decimal('100'))\n"
                "    assert apply_discount(order, None) == Decimal('100')\n"
            ),
        ),
        AdversarialTestCase(
            target_file=target,
            target_symbol="apply_discount",
            category=TestCategory.LOGIC_FLAW,
            hypothesis="A discount rate > 100% produces a negative order total.",
            test_code=(
                "def test_apply_discount_never_negative():\n"
                "    order = Order(total=Decimal('100'))\n"
                "    assert apply_discount(order, 'VIP') >= Decimal('0')\n"
            ),
        ),
        AdversarialTestCase(
            target_file=target,
            target_symbol="apply_discount",
            category=TestCategory.EDGE_CASE,
            hypothesis="Lower-case codes may not match the upper-case discount table.",
            test_code=(
                "def test_apply_discount_case_insensitive():\n"
                "    order = Order(total=Decimal('100'))\n"
                "    assert apply_discount(order, 'spring10') == Decimal('90.00')\n"
            ),
        ),
    ]
    for t in tests:
        emit(state.run_id, AGENT, AgentEventType.NODE_PROGRESS,
             f"[{t.category}] {t.hypothesis}", {"test_case_id": t.id, "category": t.category})
        await simulate_work(0.4)

    emit(state.run_id, AGENT, AgentEventType.NODE_COMPLETED,
         f"Generated {len(tests)} adversarial test(s)", {"count": len(tests)})
    return {"test_cases": tests}
