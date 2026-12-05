"""GitHub PR traversal client.

Target design: talk to the GitHub MCP server for repo/PR traversal, falling back to the GitHub
REST API via httpx. For now methods return deterministic stub data so the pipeline runs offline.
"""

from __future__ import annotations

from typing import Protocol

import httpx

from app.core.config import Settings, get_settings
from app.schemas.pr_schema import ChangedFile, DiffContext, PatchProposal, PRInput


class GitHubClient(Protocol):
    async def fetch_diff_context(self, pr: PRInput) -> DiffContext: ...
    async def fetch_file(self, pr: PRInput, path: str, ref: str) -> str: ...
    async def post_patch_comment(self, pr: PRInput, patch: PatchProposal) -> str: ...


_STUB_PATCH = """\
@@ -12,7 +12,9 @@ def apply_discount(order: Order, code: str | None) -> Decimal:
-    rate = DISCOUNTS[code.upper()]
-    return order.total * (1 - rate)
+    if not code:
+        return order.total
+    rate = DISCOUNTS.get(code.upper(), Decimal("0"))
+    return max(order.total * (1 - rate), Decimal("0"))
"""

_STUB_SOURCE = """\
from decimal import Decimal

DISCOUNTS: dict[str, Decimal] = {"SPRING10": Decimal("0.10"), "VIP": Decimal("1.20")}


def apply_discount(order, code):
    rate = DISCOUNTS[code.upper()]
    return order.total * (1 - rate)
"""


class GitHubMCPClient:
    """Async GitHub client. Stub implementation — replace bodies with MCP/REST calls."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()

    def _http(self) -> httpx.AsyncClient:
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self._settings.github_token:
            headers["Authorization"] = f"Bearer {self._settings.github_token.get_secret_value()}"
        return httpx.AsyncClient(base_url=self._settings.github_api_url, headers=headers, timeout=30)

    async def fetch_diff_context(self, pr: PRInput) -> DiffContext:
        # TODO: GET /repos/{owner}/{repo}/pulls/{number} + /files via MCP or REST.
        return DiffContext(
            owner=pr.owner,
            repo=pr.repo,
            number=pr.number,
            title="feat(billing): support discount codes at checkout",
            author="octocat",
            base_ref="main",
            head_ref="feat/discount-codes",
            head_sha="3f2a9c1d8e7b6a5f4e3d2c1b0a9f8e7d6c5b4a3f",
            language="python",
            files=[
                ChangedFile(
                    path="billing/discounts.py",
                    status="modified",
                    additions=14,
                    deletions=3,
                    patch=_STUB_PATCH,
                    full_content=_STUB_SOURCE,
                )
            ],
        )

    async def fetch_file(self, pr: PRInput, path: str, ref: str) -> str:
        # TODO: GET /repos/{owner}/{repo}/contents/{path}?ref={ref}
        return _STUB_SOURCE

    async def post_patch_comment(self, pr: PRInput, patch: PatchProposal) -> str:
        # TODO: POST review comment with suggestion block. Returns the comment URL.
        return f"{pr.pr_url}#kestrel-patch-{patch.id}"


def get_github_client() -> GitHubClient:
    return GitHubMCPClient()
