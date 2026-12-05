"""Langfuse tracing setup. Returns None when keys are not configured so local dev runs offline."""

from __future__ import annotations

import logging
from functools import lru_cache
from typing import TYPE_CHECKING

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
