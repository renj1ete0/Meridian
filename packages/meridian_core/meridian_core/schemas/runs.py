"""DTOs for run state, enrichment jobs, reports, and notifications.

Mirrors ``meridian_core.models.runs`` (§11.10, §6.6, §11.13).
"""

from __future__ import annotations

import datetime as dt

from pydantic import BaseModel, ConfigDict, Field

from .common import CreateBase, QualityTier
from .enums import EnrichmentType, JobStatus, NotificationType, ReportStatus, RunStage, RunStatus


class RunCreate(CreateBase):
    """Deliberately minimal.

    A run is resumable orchestrator state (models/ runs.py module docstring, §6.3) advanced
    stage-by-stage by the orchestrator itself — stage, counters, and completion are not caller input
    at creation time.
    """

    started_at: dt.datetime | None = None
    agent_id: str | None = None


class RunRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    run_id: int
    started_at: dt.datetime | None
    completed_at: dt.datetime | None
    stage: RunStage | None
    status: RunStatus
    last_chunk_id: int | None
    agent_id: str | None
    tokens_used: int
    cost_usd: float | None
    edges_added: int
    tags_added: int
    seeds_emitted: int
    error: str | None
    #: Exposed so a reader can tell a run that is working from one that died
    #: holding the row — from outside, both are `status="running"`.
    heartbeat_at: dt.datetime | None


class EnrichmentItemCreate(CreateBase):
    """Deferred, expensive, and explicitly triggered — never automatic (§6.6)."""

    item_type: EnrichmentType
    target_id: int
    requested_by: str | None = None
    requested_at: dt.datetime | None = None


class EnrichmentItemRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    item_id: int
    item_type: EnrichmentType
    target_id: int
    status: JobStatus
    requested_by: str | None
    requested_at: dt.datetime | None
    completed_at: dt.datetime | None
    error: str | None
    created_at: dt.datetime


class ReportCreate(CreateBase):
    """A report request as submitted by a caller.

    ``coverage_snapshot`` is captured by the server at submit time (§11.13), not supplied here.
    """

    scope: dict | None = None
    question: str | None = None


class ReportRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    job_id: int
    scope: dict | None
    question: str | None
    coverage_snapshot: dict | None
    status: ReportStatus
    output_path: str | None
    topic: str | None
    research_until: dt.datetime | None
    requested_by: str | None
    draft: str | None
    citations: list | None
    nodes: list | None
    input_tokens: int | None
    output_tokens: int | None
    produced_by: str | None
    model: str | None
    quality_tier: QualityTier | None
    created_at: dt.datetime | None
    completed_at: dt.datetime | None
    error: str | None


class NotificationCreate(CreateBase):
    notification_type: NotificationType
    title: str = Field(min_length=1)
    body: str | None = None
    payload: dict | None = None
    surface: str | None = None


class NotificationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    notification_id: int
    notification_type: NotificationType
    title: str
    body: str | None
    payload: dict | None
    surface: str | None
    read_at: dt.datetime | None
    created_at: dt.datetime


class NotificationItemRead(NotificationRead):
    """A notification as the bell lists it: its row, and what became of what it asks.

    Separate from :class:`NotificationRead`, which mirrors the table column for column;
    `settled` is read from other tables when the list is (`B-182`).
    """

    #: A proposal's status once it is no longer pending, "merged" once a possible duplicate
    #: was merged. None while it still waits, or for a notification that asks nothing.
    settled: str | None = None
