"""Pydantic v2 models shared across agents, tools, and the API layer."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator

# Accepts http(s), optional www., trailing sub-pages (/files, /commits/<sha>), query strings and fragments.
# Owner: GitHub login rules (alphanumeric + single hyphens, max 39). Repo: [A-Za-z0-9._-], max 100.
_PR_URL_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/"
    r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38})/"
    r"(?P<repo>[A-Za-z0-9._-]{1,100})/pull/"
    r"(?P<number>[1-9]\d{0,9})"
    r"(?:/[A-Za-z0-9._/-]*)?(?:[?#].*)?$"
)


def parse_pr_url(url: str) -> tuple[str, str, int]:
    """Parse a GitHub PR URL into ``(owner, repo, number)``. Raises ``ValueError`` if invalid."""
    m = _PR_URL_RE.match(url.strip())
    if m is None or m["repo"] in {".", ".."}:
        raise ValueError("pr_url must look like https://github.com/<owner>/<repo>/pull/<number>")
    repo = m["repo"].removesuffix(".git")
    return m["owner"], repo, int(m["number"])


def _new_id() -> str:
    return uuid4().hex[:12]


def _now() -> datetime:
    return datetime.now(UTC)


class StrictModel(BaseModel):
    # NOTE: no str_strip_whitespace — file contents and patches must be preserved byte-for-byte,
    # otherwise line numbers used by the AST analyzer would shift.
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------


class PRInput(StrictModel):
    """A request to analyze a GitHub pull request. ``pr_url`` is normalized to its canonical form."""

    pr_url: str = Field(..., examples=["https://github.com/acme/api/pull/42"])

    @field_validator("pr_url")
    @classmethod
    def _validate_pr_url(cls, v: str) -> str:
        owner, repo, number = parse_pr_url(v)
        return f"https://github.com/{owner}/{repo}/pull/{number}"

    def _match(self) -> re.Match[str]:
        m = _PR_URL_RE.match(self.pr_url)
        assert m is not None  # guaranteed by validator
        return m

    @computed_field  # type: ignore[prop-decorator]
    @property
    def owner(self) -> str:
        return self._match()["owner"]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def repo(self) -> str:
        return self._match()["repo"]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def number(self) -> int:
        return int(self._match()["number"])

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.repo}"


# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------

Language = Literal["python", "javascript", "typescript", "other"]

FileStatus = Literal["added", "modified", "removed", "renamed", "copied", "changed", "unchanged"]


class LineRange(StrictModel):
    """Inclusive 1-based line range in the HEAD version of a file."""

    start: int = Field(ge=1)
    end: int = Field(ge=1)


class ChangedFile(StrictModel):
    path: str
    previous_path: str | None = None
    status: FileStatus = "modified"
    language: Language = "other"
    additions: int = Field(default=0, ge=0)
    deletions: int = Field(default=0, ge=0)
    patch: str = ""
    raw_url: str | None = None
    changed_lines: list[LineRange] = Field(
        default_factory=list, description="HEAD-side lines added or adjacent to deletions."
    )
    full_content: str | None = Field(default=None, description="File content at head_sha.")
    base_content: str | None = Field(default=None, description="File content at base_sha (opt-in).")
    content_skipped_reason: str | None = Field(
        default=None, description="Why full_content is absent: binary, too_large, removed, limit, ..."
    )


SymbolKind = Literal["function", "method", "class"]


class ModifiedSymbol(StrictModel):
    """A function, method, or class whose body overlaps the PR's changed lines."""

    file_path: str
    name: str
    qualified_name: str = Field(..., description="e.g. 'Cart.apply_discount'")
    kind: SymbolKind
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    changed_lines: list[LineRange] = Field(default_factory=list)


RelatedReason = Literal["test", "imported_module", "caller"]


class RelatedFile(StrictModel):
    """A file outside the diff that helps downstream agents understand the blast radius."""

    path: str
    reason: RelatedReason
    language: Language = "other"
    referenced_symbols: list[str] = Field(default_factory=list)
    content: str
    truncated: bool = False


class DiffContext(StrictModel):
    """Output of ContextAgent: PR metadata, diff, modified symbols, and impact context."""

    owner: str
    repo: str
    number: int
    title: str
    body: str | None = None
    state: str = "open"
    author: str
    base_ref: str
    base_sha: str
    head_ref: str
    head_sha: str
    language: Language = "other"
    files: list[ChangedFile] = Field(default_factory=list)
    modified_symbols: list[ModifiedSymbol] = Field(default_factory=list)
    related_files: list[RelatedFile] = Field(default_factory=list)

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.repo}"


# ---------------------------------------------------------------------------
# Adversarial tests & verification
# ---------------------------------------------------------------------------


class TestCategory(StrEnum):
    EDGE_CASE = "edge_case"
    NULL_STATE = "null_state"
    TYPE_MISMATCH = "type_mismatch"
    LOGIC_FLAW = "logic_flaw"
    CONCURRENCY = "concurrency"


class Severity(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class AdversarialTestCase(StrictModel):
    """A concrete, runnable test generated by BreakerAgent."""

    __test__ = False  # stop pytest from trying to collect this class

    id: str = Field(default_factory=_new_id)
    title: str = Field(default="", description="Short bug title, e.g. 'apply_discount crashes on None code'.")
    target_file: str
    target_symbol: str
    category: TestCategory
    severity: Severity = Field(default=Severity.MEDIUM, description="Breaker's estimate if the hypothesis holds.")
    hypothesis: str = Field(..., description="What the breaker expects to go wrong.")
    language: str = "python"
    test_filename: str = Field(default="test_kestrel_adversarial.py", description="Repo-root-relative file name.")
    test_code: str
    setup_commands: list[str] = Field(default_factory=list, description="Allow-listed dependency installs.")
    run_command: str = Field(default="", description="Command Kestrel executes (normalized per language).")


FailureKind = Literal["passed", "assertion", "crash", "harness_error", "timeout"]
"""passed: exit 0. assertion: the test's oracle failed. crash: uncaught exception raised in product code.
harness_error: the generated test itself is broken (syntax/import/collection/misuse). timeout: inconclusive."""

BaseResult = Literal["passed", "failed_same", "failed_different", "not_applicable", "error"]


class VerificationProof(StrictModel):
    """Raw sandbox execution result for one adversarial test."""

    test_case_id: str
    passed: bool
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = Field(ge=0)
    sandbox_provider: Literal["e2b", "docker", "simulated"] = "simulated"
    executed_at: datetime = Field(default_factory=_now)
    command: str = Field(default="", description="Exact command executed in the sandbox.")
    failure_kind: FailureKind | None = Field(
        default=None, description="Classifier verdict; only assertion/crash can become a BugFinding."
    )
    exception_type: str | None = None
    failure_signature: str | None = Field(default=None, description="(exception type, top product frame).")
    deterministic: bool | None = Field(default=None, description="Same signature on every re-run.")
    reruns: int = Field(default=0, ge=0)
    base_result: BaseResult | None = Field(
        default=None, description="Outcome of the same test against the PR's base branch."
    )


class BugFinding(StrictModel):
    """A deterministically verified bug: its adversarial test FAILED in the sandbox."""

    id: str = Field(default_factory=_new_id)
    title: str
    description: str
    severity: Severity
    file_path: str
    line_start: int | None = None
    line_end: int | None = None
    test_case: AdversarialTestCase
    proof: VerificationProof

    @field_validator("proof")
    @classmethod
    def _proof_must_fail(cls, v: VerificationProof) -> VerificationProof:
        if v.passed:
            raise ValueError("A BugFinding requires a failing test — passing tests are discarded.")
        if v.failure_kind is not None and v.failure_kind not in ("assertion", "crash"):
            raise ValueError(f"A {v.failure_kind!r} result cannot be promoted to a BugFinding.")
        return v


class PatchStatus(StrEnum):
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    POSTED = "posted"


class PatchProposal(StrictModel):
    """Minimal git diff fixing one verified bug. Requires HITL approval before posting."""

    id: str = Field(default_factory=_new_id)
    finding_id: str
    summary: str
    diff: str
    status: PatchStatus = PatchStatus.PENDING_APPROVAL


# ---------------------------------------------------------------------------
# Streaming events
# ---------------------------------------------------------------------------


AgentName = Literal["context_agent", "breaker_agent", "verifier_agent", "patch_agent", "pipeline"]


class AgentEventType(StrEnum):
    NODE_STARTED = "node_started"
    NODE_PROGRESS = "node_progress"
    NODE_COMPLETED = "node_completed"
    NODE_SKIPPED = "node_skipped"
    FINDING_VERIFIED = "finding_verified"
    FINDING_DISCARDED = "finding_discarded"
    PATCH_PROPOSED = "patch_proposed"
    AWAITING_APPROVAL = "awaiting_approval"
    PIPELINE_COMPLETED = "pipeline_completed"
    ERROR = "error"


class AgentEvent(StrictModel):
    """One Server-Sent Event emitted while the pipeline runs."""

    run_id: str
    agent: AgentName
    type: AgentEventType
    message: str
    data: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime = Field(default_factory=_now)


class ApprovalDecision(StrictModel):
    """Human-in-the-loop decision submitted to resume a paused run."""

    approved: bool
    patch_ids: list[str] | None = Field(
        default=None, description="Subset of patches to post; None means all proposed patches."
    )
