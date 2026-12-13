"""Briefs on the wire (tasks B-276, B-277, ADR 0028). See docs/features/briefs.md."""

from __future__ import annotations

import datetime as dt

from pydantic import BaseModel, ConfigDict, Field

from .enums import ReportStatus


class BriefQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=2_000)


class BriefDrafter(BaseModel):
    """The agent the `drafting` route would ask first, as the form's Drafting step names it."""

    agent_id: str
    cost_tier: str | None
    #: ``opportunistic``: on a machine that sleeps, so a draft may wait for it.
    availability: str


class BriefCoverageRead(BaseModel):
    """The pre-flight: what the corpus holds now, and what starting would set up."""

    passages: int
    capped: bool
    sources: int
    by_tier: dict[str, int]
    newest_by_tier: dict[str, str]
    stale: dict | None
    overlaps: list[tuple[str, int]]
    degraded: bool
    #: Suggested, editable before starting.
    topic: str
    queries: list[str]
    #: None: no enabled agent declares `drafting`; a brief would wait.
    drafter: BriefDrafter | None


class BriefStart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=2_000)
    until: dt.datetime
    #: None: the suggested searches. An empty list is refused.
    queries: list[str] | None = None
    topic: str | None = Field(default=None, max_length=60)


class BriefExtend(BaseModel):
    model_config = ConfigDict(extra="forbid")

    until: dt.datetime


class BriefProgress(BaseModel):
    sources: int
    added: int
    by_tier: dict[str, int]
    added_by_tier: dict[str, int]
    stale_tier: str | None
    stale_newest: str | None


class BriefRead(BaseModel):
    """One brief, with what its research window has gathered."""

    model_config = ConfigDict(from_attributes=True)

    job_id: int
    question: str | None
    topic: str | None
    status: ReportStatus
    research_until: dt.datetime | None
    requested_by: str | None
    created_at: dt.datetime | None
    completed_at: dt.datetime | None
    error: str | None
    coverage_snapshot: dict | None
    produced_by: str | None
    model: str | None
    progress: BriefProgress | None = None


class BriefDraftRead(BriefRead):
    draft: str | None
    citations: list | None
    nodes: list | None
    input_tokens: int | None
    output_tokens: int | None


class BriefsRead(BaseModel):
    briefs: list[BriefRead]
