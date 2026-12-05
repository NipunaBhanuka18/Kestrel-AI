"""LangGraph state for the Kestrel pipeline."""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.schemas.pr_schema import (
    AdversarialTestCase,
    BugFinding,
    DiffContext,
    PatchProposal,
    PRInput,
    VerificationProof,
)


class KestrelGraphState(BaseModel):
    """Typed state passed between every node. Nodes return partial updates (dicts of field -> value)."""

    run_id: str
    pr: PRInput
    diff_context: DiffContext | None = None
    test_cases: list[AdversarialTestCase] = Field(default_factory=list)
    proofs: list[VerificationProof] = Field(default_factory=list)
    verified_bugs: list[BugFinding] = Field(default_factory=list)
    patches: list[PatchProposal] = Field(default_factory=list)
    approved: bool | None = None
    error: str | None = Field(
        default=None, description="User-facing reason the run stopped early (e.g. PR not found)."
    )
