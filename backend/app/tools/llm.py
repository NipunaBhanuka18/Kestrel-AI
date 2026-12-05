"""LLM access for the BreakerAgent.

Google Gemini is the primary engine (1M+ token context). The agent depends only on the
:class:`BreakerLLM` protocol, so another provider can be swapped in without touching agent code.

Output is constrained twice:

1. Gemini's native **JSON-schema structured output** is bound to :class:`BreakerPlan`.
2. Whatever comes back is validated by Pydantic. If the provider-side parse fails, the raw text is
   validated strictly as JSON; anything that still does not match the schema is rejected.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, Field, ValidationError

from app.core.config import Settings, get_settings
from app.core.observability import get_langchain_callbacks


class LLMNotConfiguredError(Exception):
    """No API key for the configured LLM provider."""


class LLMGenerationError(Exception):
    """The LLM call failed or returned output that does not match the schema."""


# ---------------------------------------------------------------------------
# LLM-facing schema (descriptions are part of the prompt)
# ---------------------------------------------------------------------------


class BreakerTestSpec(BaseModel):
    title: str = Field(description="Short bug title naming the symbol, e.g. 'parse_date crashes on empty string'.")
    target_file: str = Field(description="Repo-relative path of the CHANGED file under test (must be in the diff).")
    target_symbol: str = Field(description="Function/method/class under test, e.g. 'Cart.applyCode'.")
    category: Literal["edge_case", "null_state", "type_mismatch", "logic_flaw", "concurrency"]
    severity: Literal["low", "medium", "high", "critical"] = Field(
        description="Impact if the hypothesis is true."
    )
    hypothesis: str = Field(
        description="One falsifiable claim: the exact input, the expected correct behavior and why it is "
        "expected (cite code, docstring, types, or callers), and what you predict actually happens."
    )
    test_filename: str = Field(
        description="File name only, no directories. Python: test_kestrel_<topic>.py. "
        "JavaScript: kestrel_<topic>.test.mjs. TypeScript: kestrel_<topic>.test.ts."
    )
    test_code: str = Field(
        description="Complete, self-contained test file. Exactly ONE test. Imports the target from the repo "
        "root (the test file is placed in the repository root). Must PASS if the code is correct and FAIL "
        "only if the hypothesis is true."
    )
    setup_commands: list[str] = Field(
        description="Usually empty. Only 'pip install <pkg>' or 'npm install <pkg>' for third-party "
        "packages the target module imports."
    )
    run_command: str = Field(description="Command to run the test from the repository root.")


class BreakerPlan(BaseModel):
    analysis: str = Field(description="2-4 sentences: the riskiest behavior changes in this PR and why.")
    tests: list[BreakerTestSpec] = Field(description="1 to 5 adversarial tests, most likely bug first.")


@dataclass(frozen=True)
class BreakerResult:
    plan: BreakerPlan
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None


class BreakerLLM(Protocol):
    model_name: str

    async def generate_tests(self, system_prompt: str, user_prompt: str) -> BreakerResult: ...


# ---------------------------------------------------------------------------
# Gemini implementation
# ---------------------------------------------------------------------------

_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)


def _message_text(message: Any) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # Gemini may return content parts
        return "".join(p if isinstance(p, str) else str(p.get("text", "")) for p in content if p)
    return str(content)


def parse_plan_strict(text: str) -> BreakerPlan:
    """Validate raw model text as a BreakerPlan (tolerates a surrounding ```json fence, nothing else)."""
    m = _FENCE_RE.match(text)
    return BreakerPlan.model_validate_json(m.group(1) if m else text)


class GeminiBreakerLLM:
    """Gemini via LangChain with JSON-schema structured output. ``chat_model`` is injectable for tests."""

    def __init__(self, settings: Settings | None = None, *, chat_model: Any | None = None) -> None:
        s = settings or get_settings()
        self.model_name = s.gemini_model
        if chat_model is None:
            if s.gemini_api_key is None:
                raise LLMNotConfiguredError(
                    "Gemini is not configured: set GEMINI_API_KEY (or GOOGLE_API_KEY) in backend/.env "
                    "and restart the backend."
                )
            from langchain_google_genai import ChatGoogleGenerativeAI

            kwargs: dict[str, Any] = {}
            if s.gemini_temperature is not None:
                kwargs["temperature"] = s.gemini_temperature
            chat_model = ChatGoogleGenerativeAI(
                model=s.gemini_model,
                google_api_key=s.gemini_api_key,
                timeout=s.gemini_timeout_seconds,
                max_retries=2,
                **kwargs,
            )
        self._structured = chat_model.with_structured_output(BreakerPlan, method="json_schema", include_raw=True)

    async def generate_tests(self, system_prompt: str, user_prompt: str) -> BreakerResult:
        messages: list[BaseMessage] = [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)]
        config: RunnableConfig = {"run_name": "kestrel.breaker_agent", "callbacks": get_langchain_callbacks()}
        try:
            out = await self._structured.ainvoke(messages, config=config)
        except Exception as exc:  # network, quota, safety block, provider errors
            raise LLMGenerationError(f"Gemini request failed ({type(exc).__name__}): {str(exc)[:300]}") from exc

        raw = out.get("raw") if isinstance(out, dict) else None
        parsed = out.get("parsed") if isinstance(out, dict) else out
        if not isinstance(parsed, BreakerPlan):
            text = _message_text(raw)
            try:
                parsed = parse_plan_strict(text)
            except ValidationError as exc:
                raise LLMGenerationError(
                    f"Gemini returned output that does not match the test schema ({exc.error_count()} "
                    "validation error(s)); no tests were generated."
                ) from exc

        usage = getattr(raw, "usage_metadata", None) or {}
        return BreakerResult(
            plan=parsed,
            model=self.model_name,
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
        )


def get_breaker_llm() -> BreakerLLM:
    """Raises :class:`LLMNotConfiguredError` when no key is set."""
    return GeminiBreakerLLM()
