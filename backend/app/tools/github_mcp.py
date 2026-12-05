"""GitHub PR ingestion.

The client exposes **MCP-shaped tools** named after the official GitHub MCP server
(`get_pull_request`, `get_pull_request_files`, `get_file_contents`, `get_repository_tree`) with typed
Pydantic results, and executes them directly against the GitHub REST API v3 via ``httpx.AsyncClient``.
That keeps Kestrel working out of the box without an external MCP server, while keeping a drop-in seam
for an MCP transport later.

Authentication is optional: with ``GITHUB_TOKEN`` requests are authenticated (5,000 req/h); without it,
public repositories work under the unauthenticated limit (60 req/h). Failures are raised as domain
exceptions (:class:`GitHubError` subclasses) whose messages are safe to show to end users.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import posixpath
import time
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, Self
from urllib.parse import quote

import httpx

from app.core.config import Settings, get_settings
from app.schemas.github import FileContent, PullRequestFile, PullRequestMeta, RepoTree, TreeEntry
from app.schemas.pr_schema import ChangedFile, PatchProposal, PRInput
from app.tools.ast_analyzer import changed_line_ranges, detect_language

logger = logging.getLogger(__name__)

_FILES_PER_PAGE = 100
_MAX_FILE_PAGES = 30  # GitHub caps the PR files endpoint at 3,000 files
_MAX_INLINE_RETRY_AFTER = 5.0  # seconds we are willing to wait in-request for a rate limit to clear
_BINARY_EXTS = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".pdf", ".zip", ".gz", ".tgz", ".tar",
     ".jar", ".woff", ".woff2", ".ttf", ".otf", ".eot", ".mp3", ".mp4", ".mov", ".so", ".dll", ".exe",
     ".pyc", ".class", ".wasm", ".bin"}
)


# ---------------------------------------------------------------------------
# Domain errors
# ---------------------------------------------------------------------------


class GitHubError(Exception):
    """Base GitHub failure. ``str(exc)`` is a user-facing explanation."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class GitHubNotFoundError(GitHubError):
    """404: resource missing, or a private repository the caller cannot see."""


class GitHubAuthError(GitHubError):
    """401 invalid token, or 403 forbidden (no access to a private repo / insufficient scopes)."""


class GitHubRateLimitError(GitHubError):
    """Primary or secondary rate limit exceeded (403/429)."""

    def __init__(self, message: str, *, status_code: int, retry_after: float | None) -> None:
        super().__init__(message, status_code=status_code)
        self.retry_after = retry_after


class GitHubUnavailableError(GitHubError):
    """Network failure or repeated 5xx responses."""


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class GitHubMCPClient:
    """Async GitHub client. Use as ``async with GitHubMCPClient() as gh: ...``."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        retry_base_delay: float = 0.5,
    ) -> None:
        self._s = settings or get_settings()
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "kestrel-pr-verifier",
        }
        token = self._s.github_token.get_secret_value() if self._s.github_token else None
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.authenticated = bool(token)
        self._retry_base_delay = retry_base_delay
        self._sem = asyncio.Semaphore(self._s.github_fetch_concurrency)
        self._http = httpx.AsyncClient(
            base_url=self._s.github_api_url,
            headers=headers,
            timeout=self._s.github_request_timeout_seconds,
            transport=transport,
            follow_redirects=True,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    # -- MCP-shaped tools ---------------------------------------------------

    async def get_pull_request(self, owner: str, repo: str, number: int) -> PullRequestMeta:
        resource = f"Pull request {owner}/{repo}#{number}"
        data = (await self._get(f"/repos/{owner}/{repo}/pulls/{number}", resource=resource)).json()
        return PullRequestMeta(
            owner=owner,
            repo=repo,
            number=number,
            title=data.get("title") or "",
            body=data.get("body"),
            state="merged" if data.get("merged") else data.get("state", "open"),
            author=(data.get("user") or {}).get("login", "ghost"),
            base_ref=data["base"]["ref"],
            base_sha=data["base"]["sha"],
            head_ref=data["head"]["ref"],
            head_sha=data["head"]["sha"],
            html_url=data.get("html_url") or f"https://github.com/{owner}/{repo}/pull/{number}",
        )

    async def get_pull_request_files(self, owner: str, repo: str, number: int) -> list[PullRequestFile]:
        resource = f"Files of pull request {owner}/{repo}#{number}"
        files: list[PullRequestFile] = []
        for page in range(1, _MAX_FILE_PAGES + 1):
            resp = await self._get(
                f"/repos/{owner}/{repo}/pulls/{number}/files",
                params={"per_page": _FILES_PER_PAGE, "page": page},
                resource=resource,
            )
            batch: list[dict[str, Any]] = resp.json()
            files += [
                PullRequestFile(
                    filename=f["filename"],
                    previous_filename=f.get("previous_filename"),
                    status=f.get("status", "modified"),
                    additions=f.get("additions", 0),
                    deletions=f.get("deletions", 0),
                    patch=f.get("patch"),
                    raw_url=f.get("raw_url"),
                )
                for f in batch
            ]
            if len(batch) < _FILES_PER_PAGE:
                break
        return files

    async def get_file_contents(self, owner: str, repo: str, path: str, ref: str) -> FileContent:
        """Decoded UTF-8 text at ``ref``; binary, oversized, or missing files are skipped, not raised."""
        max_bytes = self._s.github_max_file_bytes
        if posixpath.splitext(path)[1].lower() in _BINARY_EXTS:
            return FileContent(path=path, ref=ref, size=0, skipped_reason="binary")
        try:
            async with self._sem:
                resp = await self._get(
                    f"/repos/{owner}/{repo}/contents/{quote(path, safe='/')}",
                    params={"ref": ref},
                    resource=f"File {path} at {ref[:7]}",
                )
        except GitHubNotFoundError:
            return FileContent(path=path, ref=ref, size=0, skipped_reason="not_found")

        data = resp.json()
        if not isinstance(data, dict) or data.get("type") != "file":
            return FileContent(path=path, ref=ref, size=0, skipped_reason="not_a_file")
        size = int(data.get("size") or 0)
        if size > max_bytes or data.get("encoding") == "none":
            return FileContent(path=path, ref=ref, size=size, skipped_reason="too_large")
        try:
            raw = base64.b64decode(data.get("content") or "")
        except (binascii.Error, ValueError):
            return FileContent(path=path, ref=ref, size=size, skipped_reason="decode_error")
        if len(raw) > max_bytes:
            return FileContent(path=path, ref=ref, size=len(raw), skipped_reason="too_large")
        if b"\x00" in raw[:8192]:
            return FileContent(path=path, ref=ref, size=len(raw), skipped_reason="binary")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return FileContent(path=path, ref=ref, size=len(raw), skipped_reason="binary")
        return FileContent(path=path, ref=ref, size=len(raw), content=text)

    async def get_repository_tree(self, owner: str, repo: str, sha: str) -> RepoTree:
        resp = await self._get(
            f"/repos/{owner}/{repo}/git/trees/{sha}",
            params={"recursive": "1"},
            resource=f"Repository tree of {owner}/{repo} at {sha[:7]}",
        )
        data = resp.json()
        entries = [
            TreeEntry(path=e["path"], size=int(e.get("size") or 0))
            for e in data.get("tree", [])
            if e.get("type") == "blob"
        ]
        return RepoTree(sha=data.get("sha", sha), entries=entries, truncated=bool(data.get("truncated")))

    # -- High-level ingestion -------------------------------------------------

    async def fetch_changed_files(
        self, meta: PullRequestMeta, *, include_base_content: bool = False
    ) -> list[ChangedFile]:
        """PR files with HEAD content (and optionally BASE content) and parsed changed-line ranges.

        Content is fetched for up to ``github_max_content_files`` non-removed files, code files first,
        largest change first; the rest are marked ``content_skipped_reason="limit"``.
        """
        raw_files = await self.get_pull_request_files(meta.owner, meta.repo, meta.number)
        files = [
            ChangedFile(
                path=f.filename,
                previous_path=f.previous_filename,
                status=f.status,
                language=detect_language(f.filename),
                additions=f.additions,
                deletions=f.deletions,
                patch=f.patch or "",
                raw_url=f.raw_url,
                changed_lines=changed_line_ranges(f.patch),
                content_skipped_reason="removed" if f.status == "removed" else None,
            )
            for f in raw_files
        ]
        fetchable = sorted(
            (i for i, f in enumerate(files) if f.status != "removed"),
            key=lambda i: (files[i].language == "other", -(files[i].additions + files[i].deletions)),
        )
        selected = fetchable[: self._s.github_max_content_files]
        for i in fetchable[self._s.github_max_content_files :]:
            files[i] = files[i].model_copy(update={"content_skipped_reason": "limit"})

        async def load(i: int) -> None:
            f = files[i]
            head = await self.get_file_contents(meta.owner, meta.repo, f.path, meta.head_sha)
            update: dict[str, Any] = {"full_content": head.content, "content_skipped_reason": head.skipped_reason}
            if include_base_content and f.status in ("modified", "renamed", "changed") and head.content:
                base = await self.get_file_contents(
                    meta.owner, meta.repo, f.previous_path or f.path, meta.base_sha
                )
                update["base_content"] = base.content
            files[i] = f.model_copy(update=update)

        await asyncio.gather(*(load(i) for i in selected))
        return files

    async def download_tarball(self, owner: str, repo: str, ref: str, max_bytes: int) -> tuple[bytes | None, str]:
        """Repository snapshot (gzipped tar) at ``ref``, streamed with a size cap.

        Downloaded by the backend so credentials never enter the sandbox. Returns ``(bytes, "ok")`` or
        ``(None, reason)``; never raises for size/availability problems (the caller falls back to files).
        """
        url = f"/repos/{owner}/{repo}/tarball/{ref}"
        try:
            async with self._http.stream("GET", url) as resp:
                if resp.status_code >= 400:
                    return None, f"HTTP {resp.status_code}"
                declared = resp.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    return None, f"snapshot larger than {max_bytes // (1024 * 1024)} MB"
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf += chunk
                    if len(buf) > max_bytes:
                        return None, f"snapshot larger than {max_bytes // (1024 * 1024)} MB"
                return bytes(buf), "ok"
        except httpx.HTTPError as exc:
            return None, f"download failed ({type(exc).__name__})"

    async def post_patch_comment(self, pr: PRInput, patch: PatchProposal) -> str:
        # TODO(Phase 3): POST a PR review with suggestion blocks. Returns the comment URL.
        return f"{pr.pr_url}#kestrel-patch-{patch.id}"

    # -- HTTP plumbing ----------------------------------------------------------

    async def _get(self, url: str, *, resource: str, params: dict[str, Any] | None = None) -> httpx.Response:
        attempt = 0
        while True:
            try:
                resp = await self._http.get(url, params=params)
            except httpx.TransportError as exc:
                if attempt < self._s.github_max_retries:
                    await self._backoff(attempt)
                    attempt += 1
                    continue
                raise GitHubUnavailableError(
                    f"Could not reach the GitHub API ({exc.__class__.__name__}). Check your network and try again."
                ) from exc

            if resp.status_code < 400:
                return resp
            if resp.status_code in (500, 502, 503, 504) and attempt < self._s.github_max_retries:
                await self._backoff(attempt)
                attempt += 1
                continue
            if _is_rate_limited(resp):
                retry_after = _retry_after_seconds(resp)
                if (
                    retry_after is not None
                    and retry_after <= _MAX_INLINE_RETRY_AFTER
                    and attempt < self._s.github_max_retries
                ):
                    await asyncio.sleep(retry_after)
                    attempt += 1
                    continue
                raise self._rate_limit_error(resp, retry_after)
            raise self._map_error(resp, resource)

    async def _backoff(self, attempt: int) -> None:
        if self._retry_base_delay > 0:
            await asyncio.sleep(self._retry_base_delay * (2**attempt))

    def _rate_limit_error(self, resp: httpx.Response, retry_after: float | None) -> GitHubRateLimitError:
        when = ""
        if retry_after is not None:
            reset = datetime.fromtimestamp(time.time() + retry_after, UTC)
            when = f" Try again after {reset:%H:%M:%S} UTC."
        hint = (
            ""
            if self.authenticated
            else " Set GITHUB_TOKEN to raise the limit from 60 to 5,000 requests per hour."
        )
        return GitHubRateLimitError(
            f"GitHub API rate limit exceeded.{when}{hint}", status_code=resp.status_code, retry_after=retry_after
        )

    def _map_error(self, resp: httpx.Response, resource: str) -> GitHubError:
        detail = _message(resp)
        code = resp.status_code
        if code == 404:
            hint = (
                " Check that GITHUB_TOKEN has access to this repository."
                if self.authenticated
                else " If the repository is private, set GITHUB_TOKEN to a token with read access to it."
            )
            return GitHubNotFoundError(f"{resource} was not found.{hint}", status_code=404)
        if code == 401:
            return GitHubAuthError(
                "GitHub rejected GITHUB_TOKEN (401 Unauthorized). It may be invalid or expired.", status_code=401
            )
        if code == 403:
            return GitHubAuthError(
                f"Access to {resource} is forbidden (403). The token may lack access to this private repository"
                f" or the required scopes.{f' GitHub said: {detail}' if detail else ''}",
                status_code=403,
            )
        return GitHubError(
            f"GitHub API error {code} for {resource}.{f' GitHub said: {detail}' if detail else ''}",
            status_code=code,
        )


def _message(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return ""
    return str(data.get("message", "")) if isinstance(data, dict) else ""


def _is_rate_limited(resp: httpx.Response) -> bool:
    if resp.status_code == 429:
        return True
    if resp.status_code != 403:
        return False
    return resp.headers.get("x-ratelimit-remaining") == "0" or "rate limit" in _message(resp).lower()


def _retry_after_seconds(resp: httpx.Response) -> float | None:
    header = resp.headers.get("retry-after")
    if header and header.isdigit():
        return float(header)
    reset = resp.headers.get("x-ratelimit-reset")
    if reset and reset.isdigit():
        return max(float(reset) - time.time(), 0.0)
    return None


def get_github_client() -> GitHubMCPClient:
    return GitHubMCPClient()
