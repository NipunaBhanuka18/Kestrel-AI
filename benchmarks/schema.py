"""Typed schema for Kestrel's regression benchmark: the frozen manifest and the result artifact.

The manifest is ground truth. Every case pins a real GitHub pull request by number *and* by the exact
``base_sha`` / ``head_sha`` GitHub reports for it, so a run can detect when it analyzed something other than
the frozen commit pair (``sha_drift``) instead of silently scoring a different diff.

A case may instead point at a **local git fixture** (``local_fixture_dir``, relative to the manifest's
directory). Its ``repo_url`` is then only a stable identifier: the harness serves the pull request from the
local repository and never contacts GitHub, so the run is offline on the ingestion side and fully reproducible.

This module is pure (Pydantic only, no ``app`` imports) so it can be loaded by tests and tooling without the
backend's settings or network clients.
"""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
CASE_ID_RE = re.compile(r"^PR-\d{3}$")
REPO_URL_RE = re.compile(r"^https://github\.com/[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
# "<repo-relative path>::<qualified.name>", e.g. "rich/markup.py::escape" or "src/a.py::Cls.method"
# Relative POSIX path below the manifest directory, e.g. "fixtures/PR-001". No "..", no absolute paths.
FIXTURE_DIR_RE = re.compile(r"^(?!.*(?:^|/)\.\.?(?:/|$))[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")
TARGET_SYMBOL_RE = re.compile(r"^[A-Za-z0-9_./-]+\.py::[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


class Verdict(StrEnum):
    REGRESSION = "REGRESSION"
    CLEAN = "CLEAN"


class DefectCategory(StrEnum):
    NULL_BOUNDARY = "null_boundary"
    OFF_BY_ONE = "off_by_one"
    TYPE_COERCION = "type_coercion"
    EXCEPTION_HANDLING = "exception_handling"
    STATE_INVARIANT = "state_invariant"
    LOGIC_ERROR = "logic_error"
    API_CONTRACT = "api_contract"
    CLEAN_REFACTOR = "clean_refactor"
    CLEAN_FIX = "clean_fix"

    @property
    def is_clean(self) -> bool:
        return self in (DefectCategory.CLEAN_REFACTOR, DefectCategory.CLEAN_FIX)


class BenchmarkCase(_Strict):
    """One frozen pull request with a ground-truth verdict."""

    case_id: str = Field(description="Stable identifier, PR-001 .. PR-999.")
    repo_url: str = Field(description="https://github.com/<owner>/<repo> (public).")
    pr_number: int = Field(ge=1)
    base_sha: str = Field(description="PR base commit as reported by the GitHub API (40-char hex).")
    head_sha: str = Field(description="PR head commit as reported by the GitHub API (40-char hex).")
    expected_verdict: Verdict
    target_symbol: str = Field(description="'<path>::<qualified.name>' of the code the regression lives in "
                                           "(for CLEAN cases: the primary symbol the PR changes).")
    defect_category: DefectCategory
    description: str = Field(min_length=20, description="Concise ground-truth summary with the evidence.")
    evidence: list[str] = Field(default_factory=list,
                                description="URLs proving the label (issue / fix PR / fix commit).")
    local_fixture_dir: str | None = Field(
        default=None,
        description="Local git repository serving this PR, relative to the manifest's directory. When set, "
                    "repo_url is an identifier only and the run makes no GitHub calls.")

    @field_validator("case_id")
    @classmethod
    def _case_id(cls, v: str) -> str:
        if not CASE_ID_RE.match(v):
            raise ValueError("case_id must look like PR-001")
        return v

    @field_validator("repo_url")
    @classmethod
    def _repo_url(cls, v: str) -> str:
        v = v.rstrip("/").removesuffix(".git")
        if not REPO_URL_RE.match(v):
            raise ValueError("repo_url must look like https://github.com/<owner>/<repo>")
        return v

    @field_validator("base_sha", "head_sha")
    @classmethod
    def _sha(cls, v: str) -> str:
        if not SHA_RE.match(v):
            raise ValueError("SHAs must be full 40-character lowercase hex commit ids")
        return v

    @field_validator("local_fixture_dir")
    @classmethod
    def _fixture_dir(cls, v: str | None) -> str | None:
        if v is not None and not FIXTURE_DIR_RE.match(v):
            raise ValueError("local_fixture_dir must be a relative POSIX path without '.' or '..' segments")
        return v

    @field_validator("target_symbol")
    @classmethod
    def _target(cls, v: str) -> str:
        if not TARGET_SYMBOL_RE.match(v):
            raise ValueError("target_symbol must look like 'path/to/module.py::Qualified.name'")
        return v

    @model_validator(mode="after")
    def _consistent(self) -> BenchmarkCase:
        if self.base_sha == self.head_sha:
            raise ValueError("base_sha and head_sha must differ")
        if self.defect_category.is_clean != (self.expected_verdict is Verdict.CLEAN):
            raise ValueError("clean_* categories are required for CLEAN cases and forbidden for REGRESSION cases")
        return self

    @property
    def pr_url(self) -> str:
        return f"{self.repo_url}/pull/{self.pr_number}"

    @property
    def is_local(self) -> bool:
        return self.local_fixture_dir is not None

    @property
    def target_file(self) -> str:
        return self.target_symbol.split("::", 1)[0]

    @property
    def target_qualname(self) -> str:
        return self.target_symbol.split("::", 1)[1]


class BenchmarkManifest(_Strict):
    """A frozen, versioned dataset of benchmark cases."""

    name: str
    version: str
    frozen_at: str = Field(description="ISO date the SHAs were verified against GitHub.")
    description: str = ""
    cases: list[BenchmarkCase] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique(self) -> BenchmarkManifest:
        ids = [c.case_id for c in self.cases]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate case_id in manifest")
        prs = [(c.repo_url.lower(), c.pr_number) for c in self.cases]
        if len(prs) != len(set(prs)):
            raise ValueError("the same pull request appears twice in the manifest")
        return self

    def select(self, case_ids: list[str] | None = None, limit: int | None = None) -> list[BenchmarkCase]:
        """Cases in manifest order, optionally filtered by id (unknown ids raise) and truncated."""
        cases = self.cases
        if case_ids:
            known = {c.case_id for c in cases}
            unknown = [i for i in case_ids if i not in known]
            if unknown:
                raise KeyError(f"unknown case id(s): {', '.join(unknown)}")
            wanted = set(case_ids)
            cases = [c for c in cases if c.case_id in wanted]
        if limit is not None:
            cases = cases[: max(limit, 0)]
        return cases


# ---------------------------------------------------------------------------
# Pipeline outcome (what the harness observed) and per-case result
# ---------------------------------------------------------------------------

ActualVerdict = Literal["REGRESSION", "CLEAN", "INCONCLUSIVE"]


class Classification(StrEnum):
    TP = "TP"
    FP = "FP"
    TN = "TN"
    FN = "FN"
    INCONCLUSIVE = "INCONCLUSIVE"


class FindingSummary(_Strict):
    """A verified finding, reduced to what the benchmark scores (no stdout/stderr bulk)."""

    title: str
    target_file: str
    target_symbol: str
    category: str
    failure_kind: str | None = None
    exception_type: str | None = None
    base_result: str | None = None
    line_start: int | None = None
    line_end: int | None = None


class TraceEvent(_Strict):
    """One AgentEvent, trimmed for the artifact."""

    t: float = Field(description="Seconds since the case started.")
    agent: str
    type: str
    message: str


class PipelineOutcome(_Strict):
    """Raw observations from one end-to-end pipeline run. Produced by a pipeline adapter."""

    run_id: str
    error: str | None = None
    observed_base_sha: str | None = None
    observed_head_sha: str | None = None
    hypotheses_generated: int = Field(default=0, ge=0, description="Tests the LLM proposed (before normalization).")
    tests_synthesized: int = Field(default=0, ge=0, description="Tests that survived normalization.")
    tests_executed: int = Field(default=0, ge=0, description="Tests with a sandbox verification proof.")
    decisive_executions: int = Field(default=0, ge=0,
                                     description="Executions that passed or failed in product code "
                                                 "(not timeouts / broken tests).")
    findings: list[FindingSummary] = Field(default_factory=list)
    discard_reasons: dict[str, int] = Field(default_factory=dict)
    model: str | None = None
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    sandbox_seconds: float = Field(default=0.0, ge=0)
    node_seconds: dict[str, float] = Field(default_factory=dict)
    events: list[TraceEvent] = Field(default_factory=list)


class TraceMetadata(_Strict):
    run_id: str | None = None
    pr_url: str
    local_fixture: bool = False
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    sandbox_seconds: float = 0.0
    node_seconds: dict[str, float] = Field(default_factory=dict)
    observed_base_sha: str | None = None
    observed_head_sha: str | None = None
    sha_match: bool | None = None
    discard_reasons: dict[str, int] = Field(default_factory=dict)
    error: str | None = None
    attempts: int = Field(default=1, ge=1, description="Runs of this case (>1 only after transient provider errors).")
    retried_errors: list[str] = Field(default_factory=list)
    events: list[TraceEvent] = Field(default_factory=list)


class CaseResult(_Strict):
    case_id: str
    repo_url: str
    pr_number: int
    defect_category: DefectCategory
    target_symbol: str
    expected_verdict: Verdict
    actual_verdict: ActualVerdict
    classification: Classification
    inconclusive_reason: str | None = None
    hypotheses_generated: int = 0
    tests_synthesized: int = 0
    tests_executed: int = 0
    verified_findings: int = 0
    findings: list[FindingSummary] = Field(default_factory=list)
    matched_target_symbol: bool | None = Field(
        default=None, description="Whether a verified finding localizes to target_symbol; None when the run "
                                  "reported no finding.")
    latency_seconds: float = Field(ge=0)
    estimated_cost_usd: float = Field(ge=0)
    trace: TraceMetadata


# ---------------------------------------------------------------------------
# Aggregate report
# ---------------------------------------------------------------------------


class Pricing(_Strict):
    """Unit prices used for ``estimated_cost_usd``. Recorded in the artifact so costs are reproducible."""

    llm_input_usd_per_mtok: float = Field(ge=0)
    llm_output_usd_per_mtok: float = Field(ge=0)
    sandbox_usd_per_second: float = Field(ge=0)

    def cost(self, input_tokens: int, output_tokens: int, sandbox_seconds: float) -> float:
        return (input_tokens * self.llm_input_usd_per_mtok / 1e6
                + output_tokens * self.llm_output_usd_per_mtok / 1e6
                + sandbox_seconds * self.sandbox_usd_per_second)


class BenchmarkMetrics(_Strict):
    total: int
    tp: int
    fp: int
    tn: int
    fn: int
    inconclusive: int
    precision: float | None
    recall: float | None
    f1: float | None
    false_positive_rate: float | None
    inconclusive_rate: float | None
    localization_accuracy: float | None
    localization_matched: int
    median_latency_seconds: float | None
    total_cost_usd: float
    mean_cost_usd: float | None


class BenchmarkReport(_Strict):
    tag: str
    created_at: datetime
    manifest_name: str
    manifest_version: str
    manifest_sha256: str
    kestrel_commit: str | None = None
    model: str | None = None
    pricing: Pricing
    selection: dict[str, str | int | list[str] | None] = Field(default_factory=dict)
    metrics: BenchmarkMetrics
    results: list[CaseResult]
