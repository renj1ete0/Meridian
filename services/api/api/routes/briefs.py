"""Briefs (tasks B-276, B-277, ADR 0028): read on Explore, started and changed on Admin.

Starting one makes a topic and steers the crawl, so it needs the permission that steers.
Drafting is the orchestrator's (``worker.orchestrate``), never a request's.
See docs/features/briefs.md.
"""

from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

from meridian_core import briefs, steering
from meridian_core.logging import get_logger
from meridian_core.models import Report, TopicConfig
from meridian_core.permissions import EXPLORE_READ
from meridian_core.routing import chain_for
from meridian_core.schemas.briefs import (
    BriefCoverageRead,
    BriefDrafter,
    BriefDraftRead,
    BriefExtend,
    BriefProgress,
    BriefQuestion,
    BriefRead,
    BriefsRead,
    BriefStart,
)

from ..deps import CanSteer, ReadSession, WriteSession, require
from ..search_service import embed_query

log = get_logger(__name__)

explore_router = APIRouter(
    prefix="/api/explore/briefs", tags=["explore"], dependencies=[Depends(require(EXPLORE_READ))]
)
admin_router = APIRouter(prefix="/api/admin/briefs", tags=["admin"])


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _refused(exc: Exception) -> HTTPException:
    return HTTPException(status_code=422, detail=str(exc))


async def _read(sess, report: Report, model=BriefRead):
    out = model.model_validate(report)
    out.progress = BriefProgress(**await briefs.progress(sess, report))
    return out


async def _brief(sess, job_id: int) -> Report:
    try:
        return await briefs.get(sess, job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@explore_router.get("", response_model=BriefsRead)
async def list_briefs(sess: ReadSession) -> BriefsRead:
    """Every brief: open ones first, then newest."""
    return BriefsRead(briefs=[await _read(sess, r) for r in await briefs.listing(sess)])


@explore_router.get("/{job_id}", response_model=BriefDraftRead)
async def read_brief(job_id: int, sess: ReadSession) -> BriefDraftRead:
    return await _read(sess, await _brief(sess, job_id), BriefDraftRead)


@admin_router.post("/coverage", response_model=BriefCoverageRead)
async def brief_coverage(body: BriefQuestion, _: CanSteer, sess: WriteSession) -> BriefCoverageRead:
    """The pre-flight. Writes nothing."""
    try:
        question = briefs.clean_question(body.question)
    except briefs.BriefRefused as exc:
        raise _refused(exc) from exc
    found = await briefs.coverage(sess, question, embed=embed_query, today=_now().date())
    taken = set(await sess.scalars(select(TopicConfig.topic)))
    chain = await chain_for(sess, briefs.TASK_TYPE)
    first = chain[0] if chain else None
    return BriefCoverageRead(
        **found.as_json(),
        topic=briefs.topic_for(question, taken),
        queries=briefs.default_queries(question),
        drafter=None
        if first is None
        else BriefDrafter(
            agent_id=first.agent_id,
            cost_tier=first.cost_tier,
            availability=first.availability,
        ),
    )


@admin_router.post("", response_model=BriefRead, status_code=201)
async def start_brief(body: BriefStart, caller: CanSteer, sess: WriteSession) -> BriefRead:
    """Make the topic, queue its searches, boost it until the date."""
    now = _now()
    try:
        question = briefs.clean_question(body.question)
        snapshot = await briefs.coverage(sess, question, embed=embed_query, today=now.date())
        report = await briefs.start(
            sess,
            question=question,
            until=body.until,
            queries=body.queries,
            topic=body.topic,
            requested_by=caller.subject,
            snapshot=snapshot,
            now=now,
        )
    except (briefs.BriefRefused, steering.InfeasibleWeights) as exc:
        await sess.rollback()
        raise _refused(exc) from exc
    await sess.commit()
    log.info("brief started", extra={"job_id": report.job_id})
    return await _read(sess, report)


async def _change(sess, job_id: int, change) -> BriefRead:
    report = await _brief(sess, job_id)
    try:
        await change(report)
    except briefs.BriefRefused as exc:
        await sess.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await sess.commit()
    return await _read(sess, report)


@admin_router.post("/{job_id}/draft-now", response_model=BriefRead)
async def draft_brief_now(job_id: int, _: CanSteer, sess: WriteSession) -> BriefRead:
    """End the research window; the orchestrator drafts at its next wake."""
    return await _change(sess, job_id, lambda r: briefs.draft_now(sess, r, now=_now()))


@admin_router.post("/{job_id}/extend", response_model=BriefRead)
async def extend_brief(
    job_id: int, body: BriefExtend, _: CanSteer, sess: WriteSession
) -> BriefRead:
    now = _now()
    return await _change(sess, job_id, lambda r: briefs.extend(sess, r, until=body.until, now=now))


@admin_router.post("/{job_id}/stop", response_model=BriefRead)
async def stop_brief(job_id: int, _: CanSteer, sess: WriteSession) -> BriefRead:
    """No draft. What was crawled stays; the topic goes to maintenance."""
    return await _change(sess, job_id, lambda r: briefs.stop(sess, r, now=_now()))
