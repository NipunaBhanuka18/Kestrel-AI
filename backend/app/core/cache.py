"""Diff cache: avoids re-fetching and re-analyzing a PR whose HEAD has not changed.

Keyed by ``(repo_full_name, pr_number, head_sha)``. Because the key includes the head commit SHA, a
cached ``DiffContext`` can never be stale: a new push produces a new key. The TTL only bounds storage.

Two tiers:

* **L1** — in-process TTL + LRU cache (always on).
* **L2** — Supabase table ``pr_diff_cache`` (see ``migrations/001_init_kestrel.sql``), used when
  ``SUPABASE_URL`` / ``SUPABASE_SERVICE_KEY`` are set. Any L2 failure is logged and the call degrades
  to L1 only: the cache must never fail a run.
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any, Literal, NamedTuple, Protocol

from pydantic import ValidationError

from app.core.config import get_settings
from app.core.database import get_supabase
from app.schemas.pr_schema import DiffContext

logger = logging.getLogger(__name__)

CacheSource = Literal["memory", "supabase"]
TABLE = "pr_diff_cache"


class DiffCacheKey(NamedTuple):
    repo_full_name: str
    pr_number: int
    head_sha: str


class CacheBackend(Protocol):
    async def get(self, key: DiffCacheKey) -> DiffContext | None: ...
    async def set(self, key: DiffCacheKey, value: DiffContext) -> None: ...


class InMemoryTTLCache:
    """Async-compatible TTL + LRU cache. Values are stored as JSON so callers never share mutable state."""

    def __init__(self, ttl_seconds: float, max_entries: int, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl_seconds
        self._max = max_entries
        self._clock = clock
        self._data: OrderedDict[DiffCacheKey, tuple[float, str]] = OrderedDict()

    async def get(self, key: DiffCacheKey) -> DiffContext | None:
        item = self._data.get(key)
        if item is None:
            return None
        expires_at, payload = item
        if self._clock() >= expires_at:
            del self._data[key]
            return None
        self._data.move_to_end(key)
        return DiffContext.model_validate_json(payload)

    async def set(self, key: DiffCacheKey, value: DiffContext) -> None:
        self._data[key] = (self._clock() + self._ttl, value.model_dump_json())
        self._data.move_to_end(key)
        while len(self._data) > self._max:
            self._data.popitem(last=False)

    def __len__(self) -> int:
        return len(self._data)


class SupabaseDiffCache:
    """L2 cache backed by the ``pr_diff_cache`` table via the Supabase (PostgREST) client."""

    def __init__(self, client_factory: Callable[[], Awaitable[Any]], ttl_seconds: float) -> None:
        self._client_factory = client_factory
        self._ttl = ttl_seconds

    async def get(self, key: DiffCacheKey) -> DiffContext | None:
        client = await self._client_factory()
        if client is None:
            return None
        resp = await (
            client.table(TABLE)
            .select("diff_context")
            .eq("repo_full_name", key.repo_full_name)
            .eq("pr_number", key.pr_number)
            .eq("head_sha", key.head_sha)
            .gt("expires_at", datetime.now(UTC).isoformat())
            .limit(1)
            .execute()
        )
        rows: list[dict[str, Any]] = resp.data or []
        return DiffContext.model_validate(rows[0]["diff_context"]) if rows else None

    async def set(self, key: DiffCacheKey, value: DiffContext) -> None:
        client = await self._client_factory()
        if client is None:
            return
        now = datetime.now(UTC)
        row = {
            "repo_full_name": key.repo_full_name,
            "pr_number": key.pr_number,
            "head_sha": key.head_sha,
            "base_sha": value.base_sha,
            "diff_context": value.model_dump(mode="json"),
            "updated_at": now.isoformat(),
            "expires_at": (now + timedelta(seconds=self._ttl)).isoformat(),
        }
        await client.table(TABLE).upsert(row, on_conflict="repo_full_name,pr_number,head_sha").execute()


class DiffCache:
    """Two-tier facade. ``get`` returns the context and which tier served it."""

    def __init__(self, memory: InMemoryTTLCache, remote: CacheBackend | None = None) -> None:
        self.memory = memory
        self.remote = remote

    @property
    def backend_name(self) -> str:
        return "memory+supabase" if self.remote else "memory"

    async def get(self, key: DiffCacheKey) -> tuple[DiffContext, CacheSource] | None:
        hit = await self.memory.get(key)
        if hit is not None:
            return hit, "memory"
        if self.remote is None:
            return None
        try:
            hit = await self.remote.get(key)
        except (ValidationError, Exception) as exc:  # noqa: BLE001 - corrupt rows or outages must never fail a run
            logger.warning("Diff cache L2 read failed for %s: %s", key, exc)
            return None
        if hit is None:
            return None
        await self.memory.set(key, hit)
        return hit, "supabase"

    async def set(self, key: DiffCacheKey, value: DiffContext) -> None:
        await self.memory.set(key, value)
        if self.remote is None:
            return
        try:
            await self.remote.set(key, value)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Diff cache L2 write failed for %s: %s", key, exc)


@lru_cache
def get_diff_cache() -> DiffCache:
    s = get_settings()
    memory = InMemoryTTLCache(s.diff_cache_ttl_seconds, s.diff_cache_max_entries)
    remote = SupabaseDiffCache(get_supabase, s.diff_cache_ttl_seconds) if s.supabase_enabled else None
    return DiffCache(memory, remote)
