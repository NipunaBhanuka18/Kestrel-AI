"""A :class:`GitHubMCPClient` that serves one pull request from a local git fixture.

The benchmark adapter swaps it in for ``github_mcp.get_github_client`` on local cases, so the context agent and
the verifier run their normal ingestion code (``fetch_changed_files``, related-file discovery, base-file
reversion, the HEAD tarball) against local data. No request leaves the machine on the GitHub side; the LLM and
the sandbox are still the real ones.

Requires the backend on ``sys.path``.
"""

from __future__ import annotations

import asyncio
import posixpath
from pathlib import Path
from types import TracebackType
from typing import Self

from app.schemas.pr_schema import FileStatus

from app.core.config import get_settings
from app.schemas.github import FileContent, PullRequestFile, PullRequestMeta, RepoTree, TreeEntry
from app.schemas.pr_schema import PatchProposal, PRInput
from app.tools.github_mcp import _BINARY_EXTS, GitHubMCPClient, GitHubNotFoundError
from benchmarks.local_repo import FixtureError, git, read_pr

_STATUS: dict[str, FileStatus] = {"A": "added", "M": "modified", "D": "removed", "R": "renamed", "C": "copied", "T": "changed"}


class LocalGitClient(GitHubMCPClient):
    """GitHub-shaped, read-only view of one local fixture repository."""

    def __init__(self, repo_dir: Path, owner: str, repo: str, number: int) -> None:  # noqa: D107
        # Deliberately no super().__init__(): no HTTP client, no token.
        self._s = get_settings()
        self._sem = asyncio.Semaphore(self._s.github_fetch_concurrency)
        self.authenticated = False
        self._dir, self._owner, self._repo, self._number = repo_dir, owner, repo, number

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                        tb: TracebackType | None) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def _git(self, *args: str, check: bool = True) -> bytes:
        return await asyncio.to_thread(git, self._dir, *args, check=check)

    def _check(self, owner: str, repo: str, number: int | None = None) -> None:
        if (owner.lower(), repo.lower()) != (self._owner.lower(), self._repo.lower()) or (
                number is not None and number != self._number):
            raise GitHubNotFoundError(f"{owner}/{repo}#{number} is not served by local fixture {self._dir.name}",
                                      status_code=404)

    # -- MCP-shaped tools ---------------------------------------------------

    async def get_pull_request(self, owner: str, repo: str, number: int) -> PullRequestMeta:
        self._check(owner, repo, number)
        try:
            pr = await asyncio.to_thread(read_pr, self._dir)
        except FixtureError as exc:
            raise GitHubNotFoundError(str(exc), status_code=404) from exc
        return PullRequestMeta(
            owner=self._owner, repo=self._repo, number=self._number, title=pr.title, body=pr.body or None,
            state="open", author=pr.author, base_ref=pr.base_ref, base_sha=pr.base_sha, head_ref=pr.head_ref,
            head_sha=pr.head_sha, html_url=f"https://github.com/{self._owner}/{self._repo}/pull/{self._number}",
        )

    async def get_pull_request_files(self, owner: str, repo: str, number: int) -> list[PullRequestFile]:
        self._check(owner, repo, number)
        pr = await asyncio.to_thread(read_pr, self._dir)
        rng = (pr.base_sha, pr.head_sha)
        status_lines = (await self._git("diff", "--name-status", "-M", *rng)).decode().splitlines()
        # --no-renames keeps numstat keyed by plain paths (renames would print "old => new").
        numstat: dict[str, tuple[int, int]] = {}
        for line in (await self._git("diff", "--numstat", "--no-renames", *rng)).decode().splitlines():
            added, deleted, name = line.split("\t", 2)
            numstat[name] = (int(added) if added.isdigit() else 0, int(deleted) if deleted.isdigit() else 0)
        files = []
        for line in status_lines:
            parts = line.split("\t")
            code, paths = parts[0][0], parts[1:]
            path, previous = paths[-1], (paths[0] if len(paths) == 2 else None)
            diff_paths = [p for p in (previous, path) if p]
            raw = (await self._git("diff", "-M", "--no-color", "-U3", *rng, "--", *diff_paths)).decode(
                "utf-8", "replace")
            hunk_start = raw.find("\n@@")
            patch = raw[hunk_start + 1:].rstrip("\n") if hunk_start != -1 else None
            adds, dels = numstat.get(path, (0, 0))
            files.append(PullRequestFile(filename=path, previous_filename=previous,
                                         status=_STATUS.get(code, "modified"), additions=adds, deletions=dels,
                                         patch=patch, raw_url=None))
        return files

    async def get_file_contents(self, owner: str, repo: str, path: str, ref: str) -> FileContent:
        self._check(owner, repo)
        max_bytes = self._s.github_max_file_bytes
        if posixpath.splitext(path)[1].lower() in _BINARY_EXTS:
            return FileContent(path=path, ref=ref, size=0, skipped_reason="binary")
        kind = (await self._git("cat-file", "-t", f"{ref}:{path}", check=False)).decode().strip()
        if not kind:
            return FileContent(path=path, ref=ref, size=0, skipped_reason="not_found")
        if kind != "blob":
            return FileContent(path=path, ref=ref, size=0, skipped_reason="not_a_file")
        raw = await self._git("cat-file", "blob", f"{ref}:{path}")
        if len(raw) > max_bytes:
            return FileContent(path=path, ref=ref, size=len(raw), skipped_reason="too_large")
        if b"\x00" in raw[:8192]:
            return FileContent(path=path, ref=ref, size=len(raw), skipped_reason="binary")
        try:
            return FileContent(path=path, ref=ref, size=len(raw), content=raw.decode("utf-8"))
        except UnicodeDecodeError:
            return FileContent(path=path, ref=ref, size=len(raw), skipped_reason="binary")

    async def get_repository_tree(self, owner: str, repo: str, sha: str) -> RepoTree:
        self._check(owner, repo)
        out = (await self._git("ls-tree", "-r", "-l", sha)).decode("utf-8", "replace")
        entries = []
        for line in out.splitlines():
            meta, path = line.split("\t", 1)
            _mode, kind, _obj, size = meta.split()
            if kind == "blob":
                entries.append(TreeEntry(path=path, size=int(size) if size.isdigit() else 0))
        return RepoTree(sha=sha, entries=entries, truncated=False)

    async def download_tarball(self, owner: str, repo: str, ref: str, max_bytes: int) -> tuple[bytes | None, str]:
        """``git archive`` with a single top-level directory, matching GitHub's tarball layout."""
        try:
            self._check(owner, repo)
            data = await self._git("archive", "--format=tar.gz", f"--prefix={self._owner}-{self._repo}-{ref[:7]}/",
                                   ref)
        except (FixtureError, GitHubNotFoundError) as exc:
            return None, f"local archive failed ({exc})"
        if len(data) > max_bytes:
            return None, f"snapshot larger than {max_bytes // (1024 * 1024)} MB"
        return data, "ok"

    async def post_patch_comment(self, pr: PRInput, patch: PatchProposal) -> str:
        raise GitHubNotFoundError("local fixtures never post to GitHub", status_code=404)
