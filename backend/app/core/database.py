"""Supabase async client (Postgres + pgvector). Lazily created; None when not configured."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.config import get_settings

if TYPE_CHECKING:
    from supabase import AsyncClient

_client: AsyncClient | None = None


async def get_supabase() -> AsyncClient | None:
    global _client
    settings = get_settings()
    if not settings.supabase_enabled:
        return None
    if _client is None:
        from supabase import acreate_client

        assert settings.supabase_url and settings.supabase_service_key
        _client = await acreate_client(
            settings.supabase_url, settings.supabase_service_key.get_secret_value()
        )
    return _client
