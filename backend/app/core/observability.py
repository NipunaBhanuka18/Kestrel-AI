"""Langfuse tracing setup. Returns None when keys are not configured so local dev runs offline."""

from __future__ import annotations

import logging
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from app.core.config import get_settings

if TYPE_CHECKING:
    from langfuse import Langfuse

logger = logging.getLogger(__name__)


@lru_cache
def get_langfuse() -> Langfuse | None:
    settings = get_settings()
    if not settings.langfuse_enabled:
        logger.info("Langfuse keys not set — tracing disabled.")
        return None

    from langfuse import Langfuse

    assert settings.langfuse_public_key and settings.langfuse_secret_key
    return Langfuse(
        public_key=settings.langfuse_public_key.get_secret_value(),
        secret_key=settings.langfuse_secret_key.get_secret_value(),
        host=settings.langfuse_host,
    )


def get_langchain_callbacks() -> list[Any]:
    """LangChain callback handlers for tracing LLM calls. Empty when Langfuse is not configured.

    Each handler traces prompts, completions, token usage, cost, and latency for one invocation.
    """
    settings = get_settings()
    if not settings.langfuse_enabled or get_langfuse() is None:
        return []
    try:
        from langfuse.langchain import CallbackHandler
    except ImportError:  # pragma: no cover - langfuse without the langchain extra
        logger.warning("langfuse.langchain unavailable; LLM calls will not be traced.")
        return []
    assert settings.langfuse_public_key is not None
    return [CallbackHandler(public_key=settings.langfuse_public_key.get_secret_value())]
