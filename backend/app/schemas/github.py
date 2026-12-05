"""Typed outputs of the GitHub ingestion tools (mirroring GitHub MCP server tool results)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from app.schemas.pr_schema import FileStatus, StrictModel


class PullRequestMeta(StrictModel):
    """Result of the `get_pull_request` tool."""

    owner: str
    repo: str
    number: int
    title: str
    body: str | None = None
    state: str
    author: str
    base_ref: str
    base_sha: str
    head_ref: str
    head_sha: str
    html_url: str


class PullRequestFile(StrictModel):
    """One entry of the `get_pull_request_files` tool."""

    filename: str
    previous_filename: str | None = None
    status: FileStatus
    additions: int = Field(ge=0)
    deletions: int = Field(ge=0)
    patch: str | None = None  # absent for binary files and very large diffs
    raw_url: str | None = None


SkipReason = Literal["binary", "too_large", "not_found", "not_a_file", "decode_error", "removed", "limit"]


class FileContent(StrictModel):
    """Result of the `get_file_contents` tool. Exactly one of `content` / `skipped_reason` is set."""

    path: str
    ref: str
    size: int = Field(ge=0)
    content: str | None = None
    skipped_reason: SkipReason | None = None


class TreeEntry(StrictModel):
    path: str
    size: int = Field(default=0, ge=0)


class RepoTree(StrictModel):
    """Result of the `get_repository_tree` tool (blobs only)."""

    sha: str
    entries: list[TreeEntry] = Field(default_factory=list)
    truncated: bool = False
