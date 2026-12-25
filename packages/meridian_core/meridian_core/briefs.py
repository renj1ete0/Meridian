"""Briefs: a question researched until a date, then drafted (tasks B-276, B-277, ADR 0028).

A brief is a `reports` row with a topic and a deadline. Starting one makes a topic from the
question, queues its searches and boosts it until the deadline. On the deadline the topic goes
to maintenance and a draft is written through the ``drafting`` route from what the corpus then
holds, opening with the coverage it was written over. Nothing here deletes (§2.5). See
docs/features/briefs.md.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import steering
from .areas import tokens
from .chat import NodeRef, build_prompt, check_answer, nodes_for
from .gaps import staleness
from .logging import get_logger
from .models import Notification, QueueTask, Report, Source, TopicConfig
from .provider import ProviderError, ask
from .routing import NoAgentAvailable
from .search import MODEL_READS, SearchHit, search
from .stats import kept_sources

log = get_logger(__name__)

#: The routing task type (§11.3: "strongest, long context, infrequent").
TASK_TYPE = "drafting"
#: Who the steering log names: a person started the brief, and the date they chose ends it.
ACTOR = "user"

TOPIC_PREFIX = "brief-"
TOPIC_WORDS = 5
MAX_TOPIC = 60
_TOPIC_NAME = re.compile(rf"[a-z0-9][a-z0-9-]{{1,{MAX_TOPIC - 1}}}")

MIN_QUESTION = 10
MAX_QUESTION = 1_000
MIN_DAYS = 1
MAX_DAYS = 60

#: Searches queued for a brief, at most, and words in each default one.
MAX_QUERIES = 6
QUERY_WORDS = 8
#: Above the topic's floor until the deadline, as a boost offered from Gaps is (§10).
BOOST_FACTOR = 2.0
#: A new topic's bounds, as Admin's Add topic starts one.
FLOOR = 0.05
CEILING = 0.60

#: Passages counted for the pre-flight; the count says when it reached this.
COVERAGE_LIMIT = 200
#: Passages the draft reads, and at most this many from one document.
DRAFT_PASSAGES = 24
DRAFT_PER_SOURCE = 2
#: What a draft may run to, reasoning included, and how long a local model is given to write
#: it. Measured on 24 passages, a local reasoning model used 2,690–9,925 tokens (`B-284`).
DRAFT_MAX_TOKENS = 16_000
DRAFT_TIMEOUT_S = 900.0

#: The statuses in which a brief still has work to do.
OPEN = ("researching", "queued")

SYSTEM = (
    "You write a short research brief for the person who built this corpus, answering "
    "their question only from the numbered passages and listed nodes you are given. "
    "Write Markdown with these sections: '## What the evidence supports', "
    "'## Where the sources disagree', '## What is missing'. Cite every claim: a passage "
    "as [n], a node as {Nn} where you name it. Say plainly where the evidence is thin, "
    "old or one-sided; the coverage note above the passages tells you where it is. Do not "
    "use knowledge from outside the passages, and do not recommend more than the evidence "
    "carries."
)

Embed = Callable[[str], Awaitable[Sequence[float] | None]]


class BriefRefused(ValueError):
    """A brief that is not started or changed, with the reason in words."""


# ---------------------------------------------------------------------------
# Words — pure
# ---------------------------------------------------------------------------


def question_words(question: str) -> list[str]:
    """The question's content words, in order, each once."""
    return list(dict.fromkeys(tokens(question)))


def topic_for(question: str, taken: set[str]) -> str:
    """A topic name for the question: its first content words, unused by any topic."""
    words = [re.sub(r"[^a-z0-9-]", "", w) for w in question_words(question)]
    stem = "-".join(w for w in words[:TOPIC_WORDS] if w) or "question"
    base = (TOPIC_PREFIX + stem)[:MAX_TOPIC].rstrip("-")
    name, n = base, 2
    while name in taken:
        suffix = f"-{n}"
        name = base[: MAX_TOPIC - len(suffix)].rstrip("-") + suffix
        n += 1
    return name


def default_queries(question: str) -> list[str]:
    """Searches for the question: overlapping runs of its content words, at most three."""
    words = question_words(question)
    if not words:
        return []
    step = QUERY_WORDS // 2
    out: list[str] = []
    for start in range(0, len(words), step):
        out.append(" ".join(words[start : start + QUERY_WORDS]))
        if start + QUERY_WORDS >= len(words) or len(out) == 3:
            break
    return out


def clean_queries(queries: Sequence[str]) -> list[str]:
    """Whitespace normalised, empties and repeats dropped; refused past :data:`MAX_QUERIES`."""
    out = list(dict.fromkeys(q for q in (" ".join(q.split()) for q in queries) if q))
    if len(out) > MAX_QUERIES:
        raise BriefRefused(f"At most {MAX_QUERIES} searches for one brief; {len(out)} given.")
    return out


def clean_question(question: str) -> str:
    question = " ".join((question or "").split())
    if not MIN_QUESTION <= len(question) <= MAX_QUESTION:
        raise BriefRefused(
            f"A brief's question needs between {MIN_QUESTION} and {MAX_QUESTION} characters."
        )
    if not question_words(question):
        raise BriefRefused("The question has no words to search for.")
    return question


def check_deadline(until: dt.datetime, *, now: dt.datetime) -> dt.datetime:
    """A deadline between a day and :data:`MAX_DAYS` days away."""
    if until.tzinfo is None:
        raise BriefRefused("The date needs a time zone.")
    if until < now + dt.timedelta(days=MIN_DAYS):
        raise BriefRefused(f"Research needs at least {MIN_DAYS} day; pick a later date.")
    if until > now + dt.timedelta(days=MAX_DAYS):
        raise BriefRefused(f"At most {MAX_DAYS} days of research; pick an earlier date.")
    return until


# ---------------------------------------------------------------------------
# Coverage
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Coverage:
    """What the corpus holds on a question: the pre-flight, and the note a draft opens with."""

    passages: int
    #: The search stopped at :data:`COVERAGE_LIMIT`; there may be more.
    capped: bool
    sources: int
    by_tier: dict[str, int]
    newest_by_tier: dict[str, str]
    #: The tier, date and factor that make the evidence stale (`P7-06`), or None.
    stale: dict | None
    #: Existing topics the matching sources are labelled with, most sources first.
    overlaps: list[tuple[str, int]]
    #: No query vector: words only, so the counts are low.
    degraded: bool

    def as_json(self) -> dict:
        return {
            **dataclasses.asdict(self),
            "overlaps": [[t, n] for t, n in self.overlaps],
        }


def summarise(
    hits: Sequence[SearchHit],
    *,
    limit: int,
    degraded: bool,
    today: dt.date,
    exclude_topic: str | None = None,
) -> Coverage:
    """Coverage from search hits. Pure: counted per source, not per passage."""
    seen: dict[int, SearchHit] = {}
    for hit in hits:
        seen.setdefault(hit.source_id, hit)
    by_tier = Counter(h.source_tier for h in seen.values())
    newest: dict[str, dt.date] = {}
    for h in seen.values():
        if h.publication_date is not None and (
            h.source_tier not in newest or h.publication_date > newest[h.source_tier]
        ):
            newest[h.source_tier] = h.publication_date
    stale = staleness(newest, today=today)
    labels = Counter(
        t for h in seen.values() for t in set(h.topic_labels or ()) if t != exclude_topic
    )
    return Coverage(
        passages=len(hits),
        capped=len(hits) >= limit,
        sources=len(seen),
        by_tier=dict(sorted(by_tier.items(), key=lambda kv: (-kv[1], kv[0]))),
        newest_by_tier={t: d.isoformat() for t, d in sorted(newest.items())},
        stale=None
        if stale is None
        else {
            "tier": stale.tier,
            "newest": stale.newest.isoformat(),
            "factor": round(stale.factor, 3),
            "half_life_days": stale.half_life_days,
        },
        overlaps=sorted(labels.items(), key=lambda kv: (-kv[1], kv[0]))[:5],
        degraded=degraded,
    )


async def coverage(
    sess: AsyncSession,
    question: str,
    *,
    embed: Embed | None,
    today: dt.date,
    exclude_topic: str | None = None,
) -> Coverage:
    """The pre-flight: what search finds for the question now, before anything is crawled."""
    vector = await embed(question) if embed is not None else None
    result = await search(sess, question, query_vector=vector, limit=COVERAGE_LIMIT)
    return summarise(
        result.hits,
        limit=COVERAGE_LIMIT,
        degraded=vector is None,
        today=today,
        exclude_topic=exclude_topic,
    )


def coverage_note(c: Coverage) -> str:
    """The paragraph a draft opens with: written here, not by the model, so it is exact."""
    if not c.passages:
        return (
            "**Coverage note.** Search found no passages on this question. Nothing below "
            "rests on the corpus."
        )
    tiers = " · ".join(f"{_tier_words(t)} {n}" for t, n in c.by_tier.items())
    more = "+" if c.capped else ""
    parts = [
        f"**Coverage note.** Written from {c.passages}{more} matching passages in "
        f"{c.sources} sources ({tiers})."
    ]
    if c.stale:
        parts.append(
            f"The newest {_tier_words(c.stale['tier'])} source is from {c.stale['newest']}, "
            f"past the {round(c.stale['half_life_days'] / 365, 1):g}-year half-life for its "
            "kind: treat what follows as possibly out of date."
        )
    strong = c.by_tier.get("peer_reviewed", 0) + c.by_tier.get("government", 0)
    if strong < 3:
        parts.append(
            f"Only {strong} of the sources are peer-reviewed or government: the evidence will "
            "not carry a recommendation on its own."
        )
    if c.degraded:
        parts.append("Search ran on words alone; passages worded differently were missed.")
    return " ".join(parts)


def _tier_words(tier: str) -> str:
    return tier.replace("_", "-")


# ---------------------------------------------------------------------------
# Starting, changing and reading a brief
# ---------------------------------------------------------------------------


async def start(
    sess: AsyncSession,
    *,
    question: str,
    until: dt.datetime,
    queries: Sequence[str] | None,
    topic: str | None,
    requested_by: str | None,
    snapshot: Coverage,
    now: dt.datetime,
) -> Report:
    """Make the topic, queue its searches, boost it until ``until``. Flushes; caller commits.

    Raises `BriefRefused` for a brief that is not started, `steering.InfeasibleWeights`
    when the topic's floor cannot fit beside the others.
    """
    question = clean_question(question)
    until = check_deadline(until, now=now)
    queries = clean_queries(default_queries(question) if queries is None else queries)
    if not queries:
        raise BriefRefused("A brief needs at least one search.")
    taken = set(await sess.scalars(select(TopicConfig.topic)))
    if topic is None:
        topic = topic_for(question, taken)
    else:
        topic = topic.strip()
        if not _TOPIC_NAME.fullmatch(topic):
            raise BriefRefused("A topic name is lower-case letters, digits and hyphens.")
        if topic in taken:
            raise BriefRefused(f"There is already a topic {topic!r}.")

    try:
        await steering.add_topic(
            sess,
            topic,
            floor=FLOOR,
            ceiling=CEILING,
            actor=ACTOR,
            reason="made for a brief",
            now=now,
            description=question,
        )
    except ValueError as exc:
        raise BriefRefused(str(exc)) from exc
    report = Report(
        scope={"kind": "question"},
        question=question,
        coverage_snapshot={"at_start": snapshot.as_json(), "queries": queries},
        status="researching",
        topic=topic,
        research_until=until,
        requested_by=requested_by,
        created_at=now,
    )
    sess.add(report)
    await sess.flush()

    why = f"brief {report.job_id}"
    await steering.set_boost(
        sess,
        topic,
        factor=BOOST_FACTOR,
        expires_at=until,
        actor=ACTOR,
        reason=f"{why}: until its date",
        now=now,
    )
    queued = await _queue_searches(sess, topic, queries, reason=why, now=now)
    report.coverage_snapshot = {**report.coverage_snapshot, "queued": queued}
    await sess.flush()
    log.info("brief started", extra={"job_id": report.job_id, "topic": topic, "queued": queued})
    return report


async def _queue_searches(
    sess: AsyncSession, topic: str, queries: Sequence[str], *, reason: str, now: dt.datetime
) -> int:
    """Queue each search not already queued, logged as a person's seed would be."""
    from .gaps import SEED_FIELD, SEED_PRIORITY
    from .queueing import enqueue

    queued = 0
    for words in queries:
        if await sess.scalar(select(QueueTask.task_id).where(QueueTask.url_or_query == words)):
            continue
        task = await enqueue(
            sess, words, topic=topic, seed_source=ACTOR, task_type="query", priority=SEED_PRIORITY
        )
        await steering.record(
            sess,
            actor=ACTOR,
            topic=topic,
            field=SEED_FIELD,
            old=None,
            new=words,
            reason=f"{reason} (queue task {task.task_id})",
            now=now,
        )
        queued += 1
    return queued


async def get(sess: AsyncSession, job_id: int) -> Report:
    report = await sess.get(Report, job_id)
    if report is None or report.topic is None:
        raise LookupError(f"no brief {job_id}")
    return report


async def listing(sess: AsyncSession, *, limit: int = 50) -> list[Report]:
    """Briefs, open ones first, then newest first."""
    return list(
        await sess.scalars(
            select(Report)
            .where(Report.topic.is_not(None))
            .order_by(Report.status.not_in(OPEN), Report.created_at.desc(), Report.job_id.desc())
            .limit(limit)
        )
    )


async def progress(sess: AsyncSession, report: Report) -> dict:
    """What the research window has gathered: sources labelled with the brief's topic.

    ``added`` counts those that entered the corpus after the brief started; the rest were
    there already and the new topic's labels found them.
    """
    labelled = (Source.topic_labels.contains([report.topic]), *kept_sources())
    started = report.created_at
    rows = await sess.execute(
        select(
            Source.source_tier,
            func.count(),
            func.count().filter(Source.created_at >= started),
            func.max(Source.publication_date),
        )
        .where(*labelled)
        .group_by(Source.source_tier)
    )
    by_tier: dict[str, int] = {}
    added_by_tier: dict[str, int] = {}
    newest: dict[str, dt.date] = {}
    for tier, n, added, latest in rows:
        by_tier[tier] = n
        if added:
            added_by_tier[tier] = added
        if latest is not None:
            newest[tier] = latest
    today = (report.completed_at or dt.datetime.now(dt.UTC)).date()
    stale = staleness(newest, today=today)
    return {
        "sources": sum(by_tier.values()),
        "added": sum(added_by_tier.values()),
        "by_tier": by_tier,
        "added_by_tier": added_by_tier,
        "stale_tier": None if stale is None else stale.tier,
        "stale_newest": None if stale is None else stale.newest.isoformat(),
    }


async def _end_research(sess: AsyncSession, report: Report, *, reason: str, now: dt.datetime):
    """The topic leaves the draw: maintenance, its boost cleared. Still a filter in Find."""
    row = await sess.get(TopicConfig, report.topic)
    if row is not None and row.status == steering.DRAWING:
        await steering.set_status(
            sess, report.topic, "maintenance", actor=ACTOR, reason=reason, now=now
        )
    if row is not None and row.boost_factor is not None:
        await steering.set_boost(
            sess, report.topic, factor=None, expires_at=None, actor=ACTOR, reason=reason, now=now
        )


async def draft_now(sess: AsyncSession, report: Report, *, now: dt.datetime) -> Report:
    """End the research window now; the next wake drafts."""
    if report.status != "researching":
        raise BriefRefused(f"This brief is {report.status}; only one still researching can.")
    report.research_until = now
    await _end_research(sess, report, reason=f"brief {report.job_id}: drafted early", now=now)
    report.status = "queued"
    await sess.flush()
    return report


async def extend(
    sess: AsyncSession, report: Report, *, until: dt.datetime, now: dt.datetime
) -> Report:
    """Move the deadline later, and the boost with it."""
    if report.status != "researching":
        raise BriefRefused(f"This brief is {report.status}; only one still researching can.")
    if until <= report.research_until:
        raise BriefRefused("Extending needs a later date than the current one.")
    until = check_deadline(until, now=now)
    report.research_until = until
    await steering.set_boost(
        sess,
        report.topic,
        factor=BOOST_FACTOR,
        expires_at=until,
        actor=ACTOR,
        reason=f"brief {report.job_id}: extended",
        now=now,
    )
    await sess.flush()
    return report


async def stop(sess: AsyncSession, report: Report, *, now: dt.datetime) -> Report:
    """Stop without a draft. What was crawled stays; the topic goes to maintenance."""
    if report.status not in OPEN:
        raise BriefRefused(f"This brief is {report.status}; there is nothing to stop.")
    await _end_research(sess, report, reason=f"brief {report.job_id}: stopped", now=now)
    report.status = "stopped"
    report.completed_at = now
    await sess.flush()
    return report


# ---------------------------------------------------------------------------
# Drafting on the date (`B-277`)
# ---------------------------------------------------------------------------


async def due(sess: AsyncSession, *, now: dt.datetime) -> list[Report]:
    """Briefs past their date, and those already queued waiting for a model."""
    return list(
        await sess.scalars(
            select(Report)
            .where(
                Report.topic.is_not(None),
                or_(
                    (Report.status == "researching") & (Report.research_until <= now),
                    Report.status == "queued",
                ),
            )
            .order_by(Report.research_until, Report.job_id)
        )
    )


def build_draft_prompt(
    question: str, note: str, hits: Sequence[SearchHit], nodes: Sequence[NodeRef]
) -> str:
    """Ask's fenced prompt, with the coverage note ahead of the data."""
    return f"{note}\n\n{build_prompt(question, hits, nodes, [])}"


async def draft(sess: AsyncSession, report: Report, *, embed: Embed | None, now: dt.datetime):
    """Draft one due brief. Returns ``done``, ``waiting`` or ``empty``. Flushes; caller commits.

    A model that cannot answer is not a failure: the brief stays queued with the reason in
    ``error``, the bell says so once, and the next wake tries again.
    """
    if report.status == "researching":
        await _end_research(sess, report, reason=f"brief {report.job_id}: its date", now=now)
        report.status = "queued"
        await sess.flush()

    vector = await embed(report.question) if embed is not None else None
    found = await search(
        sess,
        report.question,
        query_vector=vector,
        # Screened passages only: this is a path into a prompt (`B-280`).
        filters=MODEL_READS,
        limit=DRAFT_PASSAGES,
        max_per_source=DRAFT_PER_SOURCE,
    )
    hits = found.hits[:DRAFT_PASSAGES]
    broad = await search(sess, report.question, query_vector=vector, limit=COVERAGE_LIMIT)
    now_coverage = summarise(
        broad.hits,
        limit=COVERAGE_LIMIT,
        degraded=vector is None,
        today=now.date(),
        exclude_topic=report.topic,
    )
    note = coverage_note(now_coverage)
    nodes = await nodes_for(sess, hits, [])

    was_waiting = report.error is not None
    try:
        completion = await ask(
            sess,
            TASK_TYPE,
            prompt=build_draft_prompt(report.question, note, hits, nodes),
            system=SYSTEM,
            max_tokens=DRAFT_MAX_TOKENS,
            timeout_s=DRAFT_TIMEOUT_S,
        )
    except (NoAgentAvailable, ProviderError) as exc:
        report.error = f"Waiting for a model to draft: {exc}"
        if not was_waiting:
            sess.add(
                Notification(
                    notification_type="alert",
                    title=f"Brief waiting for a model: {_title(report)}",
                    body=(
                        "Its research window has ended; the draft is written when a model "
                        f"for `{TASK_TYPE}` answers. {exc}"
                    ),
                    payload={"report_id": report.job_id},
                    surface="explore",
                )
            )
        await sess.flush()
        log.info("brief waiting", extra={"job_id": report.job_id, "reason": str(exc)})
        return "waiting"

    text, citations, node_rows = check_answer(completion.text, hits, nodes)
    report.draft = f"{note}\n\n{text}".strip()
    report.citations = citations
    report.nodes = node_rows
    report.produced_by = completion.agent_id
    report.model = completion.model
    report.input_tokens = completion.input_tokens
    report.output_tokens = completion.output_tokens
    report.coverage_snapshot = {
        **(report.coverage_snapshot or {}),
        "at_draft": now_coverage.as_json(),
    }
    report.status = "done"
    report.error = None
    report.completed_at = now
    sess.add(
        Notification(
            notification_type="job_complete",
            title=f"Brief ready: {_title(report)}",
            body=f"{len(citations)} passages cited, from {now_coverage.sources} sources found.",
            payload={"report_id": report.job_id},
            surface="explore",
        )
    )
    await sess.flush()
    log.info(
        "brief drafted",
        extra={"job_id": report.job_id, "citations": len(citations), "passages": len(hits)},
    )
    return "done" if hits else "empty"


def _title(report: Report) -> str:
    q = report.question or ""
    return q if len(q) <= 80 else q[:79].rstrip() + "…"
