"""Briefs against Postgres (tasks B-276, B-277, ADR 0028).

The model is replaced, as in the Ask tests: what needs a database is the topic a brief makes,
the steering it writes, the searches it queues, what its window gathers, and the states a
draft moves through when a model answers, refuses, or is away.
"""

from __future__ import annotations

import datetime as dt
import uuid

import httpx
import pytest
from sqlalchemy import delete, func, select

from api.main import create_app
from meridian_core import briefs
from meridian_core.chunks import ChunkWrite, replace_chunks
from meridian_core.db import dispose_engines
from meridian_core.models import (
    Notification,
    QueueTask,
    Report,
    Source,
    SteeringLog,
    TopicConfig,
)
from meridian_core.provider import Completion, ProviderError
from meridian_core.sources import upsert_source

pytestmark = pytest.mark.usefixtures("require_db")

NOW = dt.datetime(2026, 12, 13, 9, tzinfo=dt.UTC)
WEEK = NOW + dt.timedelta(days=7)


@pytest.fixture
def word() -> str:
    return f"zq{uuid.uuid4().hex[:10]}"


@pytest.fixture
async def sess(session_for):
    s = await session_for("rw")
    yield s
    await s.rollback()


def question(word: str) -> str:
    return f"Does the {word} scheme cut speeds?"


async def passages(
    sess, word: str, n: int = 3, *, tier: str = "government", trust: str = "cleared", said: str = ""
) -> list[int]:
    ids = []
    for i in range(n):
        source, _ = await upsert_source(
            sess,
            f"https://b{uuid.uuid4().hex[:8]}.test/{i}",
            checksum=f"sha256:{uuid.uuid4().hex}",
            trust_state=trust,
        )
        source.source_tier = tier
        await replace_chunks(
            sess,
            source.source_id,
            [ChunkWrite(text=f"The {word} scheme cut speeds in trial {i}. {said}", chunk_index=0)],
        )
        ids.append(source.source_id)
    await sess.flush()
    return ids


async def begin(sess, word: str, **over) -> Report:
    q = question(word)
    snapshot = await briefs.coverage(sess, q, embed=None, today=NOW.date())
    args = dict(
        question=q, until=WEEK, queries=None, topic=None, requested_by="tester", snapshot=snapshot
    )
    args.update(over)
    return await briefs.start(sess, now=NOW, **args)


@pytest.fixture
def model(monkeypatch):
    """Stands in for the drafting model: records the prompt, returns a scripted answer."""
    seen: list[dict] = []

    def install(*answers: str | Exception):
        queue = list(answers) or ["It cut speeds [1]."]

        async def fake(sess, task_type, *, prompt, system, max_tokens, timeout_s):
            seen.append({"task_type": task_type, "prompt": prompt, "system": system})
            answer = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(answer, Exception):
                raise answer
            return Completion(
                text=answer, agent_id="strata", model="strata-test", input_tokens=5, output_tokens=7
            )

        monkeypatch.setattr(briefs, "ask", fake)
        return seen

    return install


# -- starting ------------------------------------------------------------------------------


async def test_starting_makes_a_topic_boosted_until_the_date_and_queues_its_searches(
    sess, word
) -> None:
    await passages(sess, word, 2)
    report = await begin(sess, word)

    topic = await sess.get(TopicConfig, report.topic)
    assert topic.status == "active" and topic.description == question(word)
    assert topic.boost_factor == briefs.BOOST_FACTOR and topic.boost_expires_at == WEEK
    assert report.status == "researching" and report.research_until == WEEK
    assert report.coverage_snapshot["at_start"]["sources"] == 2

    queued = list(await sess.scalars(select(QueueTask).where(QueueTask.topic == report.topic)))
    assert [q.url_or_query for q in queued] == report.coverage_snapshot["queries"]
    assert all(q.seed_source == "user" and q.task_type == "query" for q in queued)
    reasons = list(
        await sess.scalars(select(SteeringLog.reason).where(SteeringLog.topic == report.topic))
    )
    assert any(f"brief {report.job_id}" in r for r in reasons), "steering without its reason"


async def test_a_search_already_queued_is_not_queued_twice(sess, word) -> None:
    first = await begin(sess, word, queries=[f"{word} speeds"])
    second = await begin(
        sess, word, queries=[f"{word} speeds", f"{word} schools"], topic=f"brief-{word}-2"
    )
    assert first.coverage_snapshot["queued"] == 1
    assert second.coverage_snapshot["queued"] == 1


async def test_a_named_topic_that_exists_is_refused(sess, word) -> None:
    report = await begin(sess, word)
    with pytest.raises(briefs.BriefRefused, match="already a topic"):
        await begin(sess, word, topic=report.topic)


async def test_a_topic_name_that_is_not_a_slug_is_refused(sess, word) -> None:
    with pytest.raises(briefs.BriefRefused, match="lower-case"):
        await begin(sess, word, topic="Not A Slug")


# -- progress --------------------------------------------------------------------------------


async def test_progress_counts_labelled_sources_and_those_added_since_the_start(sess, word) -> None:
    before = await passages(sess, word, 2)
    report = await begin(sess, word)
    for source_id in before:
        (await sess.get(Source, source_id)).topic_labels = [report.topic]
    after = await passages(sess, f"{word}x", 1, tier="press")
    (await sess.get(Source, after[0])).topic_labels = [report.topic, "other"]
    # created_at is the database's clock; the brief started at NOW, in the test's past.
    report.created_at = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
    for source_id in before:
        (await sess.get(Source, source_id)).created_at = report.created_at - dt.timedelta(days=1)
    await sess.flush()

    found = await briefs.progress(sess, report)
    assert found["sources"] == 3 and found["added"] == 1
    assert found["by_tier"] == {"government": 2, "press": 1}
    assert found["added_by_tier"] == {"press": 1}


# -- drafting -------------------------------------------------------------------------------


async def test_a_brief_is_due_on_its_date_and_not_before(sess, word) -> None:
    report = await begin(sess, word)
    assert report not in await briefs.due(sess, now=NOW)
    assert report in await briefs.due(sess, now=WEEK)


async def test_drafting_ends_the_research_and_stores_a_checked_draft(sess, word, model) -> None:
    await passages(sess, word, 3)
    seen = model("The scheme cut speeds [1], as {N99} and [99] claim.")
    report = await begin(sess, word)

    assert await briefs.draft(sess, report, embed=None, now=WEEK) == "done"

    topic = await sess.get(TopicConfig, report.topic)
    assert topic.status == "maintenance" and topic.boost_factor is None
    assert seen[0]["task_type"] == "drafting"
    assert seen[0]["prompt"].startswith("**Coverage note.**")
    assert report.status == "done" and report.completed_at == WEEK
    assert report.draft.startswith("**Coverage note.**")
    assert "[99]" not in report.draft and "{N99}" not in report.draft, "an invented marker survived"
    assert [c["n"] for c in report.citations] == [1]
    assert report.produced_by == "strata" and report.output_tokens == 7
    assert report.coverage_snapshot["at_draft"]["sources"] == 3
    titles = list(
        await sess.scalars(
            select(Notification.title).where(
                Notification.payload["report_id"].as_integer() == report.job_id
            )
        )
    )
    assert titles == [f"Brief ready: {question(word)}"]


async def test_a_draft_is_written_from_screened_passages_only(sess, word, model) -> None:
    """`B-280`, §11.8: drafting puts passages into a prompt, so it reads cleared only."""
    from meridian_core.models.mixins import TRUST_STATE
    from meridian_core.trust import READABLE_STATES

    unread = [s for s in TRUST_STATE.enums if s not in READABLE_STATES]
    assert unread, "every trust state is readable — this probe would be vacuous"
    await passages(sess, word, 1, said="cleared-marker")
    for state in unread:
        await passages(sess, word, 2, trust=state, said=f"{state}-marker")
    seen = model("It cut speeds [1].")
    report = await begin(sess, word)

    assert await briefs.draft(sess, report, embed=None, now=WEEK) == "done"

    prompt = seen[0]["prompt"]
    assert "cleared-marker" in prompt, "the cleared passage was not retrieved"
    for state in unread:
        assert f"{state}-marker" not in prompt, f"a {state} passage reached the drafting model"
    cited = {c["source_id"] for c in report.citations if "source_id" in c}
    readable = set(
        await sess.scalars(select(Source.source_id).where(Source.trust_state.in_(READABLE_STATES)))
    )
    assert cited <= readable, "a citation names a source that was not cleared"


async def test_a_model_that_is_away_leaves_the_brief_waiting_and_says_so_once(
    sess, word, model
) -> None:
    await passages(sess, word, 1)
    model(ProviderError("the GPU machine is asleep"), ProviderError("still asleep"), "Done [1].")
    report = await begin(sess, word)

    assert await briefs.draft(sess, report, embed=None, now=WEEK) == "waiting"
    assert report.status == "queued" and "asleep" in report.error
    assert report in await briefs.due(sess, now=WEEK), "a waiting brief must be tried again"
    assert await briefs.draft(sess, report, embed=None, now=WEEK) == "waiting"
    assert await briefs.draft(sess, report, embed=None, now=WEEK) == "done"
    assert report.error is None

    kinds = list(
        await sess.scalars(
            select(Notification.notification_type)
            .where(Notification.payload["report_id"].as_integer() == report.job_id)
            .order_by(Notification.notification_id)
        )
    )
    assert kinds == ["alert", "job_complete"], "the bell should say 'waiting' once, then 'ready'"


async def test_with_nothing_to_read_the_draft_still_says_so(sess, model) -> None:
    model("Nothing answers this.")
    report = await begin(sess, f"zq{uuid.uuid4().hex}")
    assert await briefs.draft(sess, report, embed=None, now=WEEK) == "empty"
    assert "no passages" in report.draft


# -- changing a brief --------------------------------------------------------------------


async def test_draft_now_ends_the_window_and_makes_it_due(sess, word) -> None:
    report = await begin(sess, word)
    later = NOW + dt.timedelta(hours=2)
    await briefs.draft_now(sess, report, now=later)
    assert report.status == "queued" and report.research_until == later
    assert (await sess.get(TopicConfig, report.topic)).status == "maintenance"
    assert report in await briefs.due(sess, now=later)
    with pytest.raises(briefs.BriefRefused):
        await briefs.draft_now(sess, report, now=later)


async def test_extending_moves_the_date_and_the_boost(sess, word) -> None:
    report = await begin(sess, word)
    later = WEEK + dt.timedelta(days=7)
    await briefs.extend(sess, report, until=later, now=NOW)
    assert report.research_until == later
    assert (await sess.get(TopicConfig, report.topic)).boost_expires_at == later
    with pytest.raises(briefs.BriefRefused, match="later date"):
        await briefs.extend(sess, report, until=WEEK, now=NOW)


async def test_stopping_keeps_what_was_found_and_retires_the_topic(sess, word) -> None:
    report = await begin(sess, word)
    queued = await sess.scalar(
        select(func.count()).select_from(QueueTask).where(QueueTask.topic == report.topic)
    )
    await briefs.stop(sess, report, now=NOW)
    assert report.status == "stopped" and report.draft is None
    assert (await sess.get(TopicConfig, report.topic)).status == "maintenance"
    assert queued == await sess.scalar(
        select(func.count()).select_from(QueueTask).where(QueueTask.topic == report.topic)
    ), "stopping must not delete what was queued (§2.5)"
    assert report not in await briefs.due(sess, now=WEEK)
    with pytest.raises(briefs.BriefRefused):
        await briefs.stop(sess, report, now=NOW)


# -- through the API --------------------------------------------------------------------


@pytest.fixture
async def client(monkeypatch):
    monkeypatch.setenv("MERIDIAN_ADMIN_ALLOW_ANONYMOUS", "true")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://api.test"
    ) as c:
        yield c
    await dispose_engines()


async def _forget(session_for, topic: str) -> None:
    sess = await session_for("rw")
    await sess.execute(delete(Notification).where(Notification.title.contains(topic)))
    await sess.execute(delete(Report).where(Report.topic == topic))
    await sess.execute(delete(QueueTask).where(QueueTask.topic == topic))
    await sess.execute(delete(SteeringLog).where(SteeringLog.topic == topic))
    await sess.execute(delete(TopicConfig).where(TopicConfig.topic == topic))
    await sess.commit()


async def test_preflight_start_read_and_change_through_the_api(client, session_for, word) -> None:
    q = question(word)
    pre = await client.post("/api/admin/briefs/coverage", json={"question": q})
    assert pre.status_code == 200, pre.text
    body = pre.json()
    assert body["topic"].startswith("brief-") and body["queries"]
    assert "drafter" in body  # None unless an enabled agent declares drafting

    until = (dt.datetime.now(dt.UTC) + dt.timedelta(days=3)).isoformat()
    started = await client.post("/api/admin/briefs", json={"question": q, "until": until})
    assert started.status_code == 201, started.text
    brief = started.json()
    try:
        assert brief["status"] == "researching" and brief["progress"]["sources"] == 0
        listed = (await client.get("/api/explore/briefs")).json()["briefs"]
        assert brief["job_id"] in [b["job_id"] for b in listed]
        one = await client.get(f"/api/explore/briefs/{brief['job_id']}")
        assert one.status_code == 200 and one.json()["draft"] is None

        now = await client.post(f"/api/admin/briefs/{brief['job_id']}/draft-now")
        assert now.status_code == 200 and now.json()["status"] == "queued"
        again = await client.post(f"/api/admin/briefs/{brief['job_id']}/draft-now")
        assert again.status_code == 409
        assert (await client.get("/api/explore/briefs/-1")).status_code == 404
    finally:
        await _forget(session_for, brief["topic"])


async def test_a_refused_brief_changes_nothing(client, session_for, word) -> None:
    q = question(word)
    soon = (dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)).isoformat()
    response = await client.post("/api/admin/briefs", json={"question": q, "until": soon})
    assert response.status_code == 422 and "at least" in response.json()["detail"]
    sess = await session_for("rw")
    assert not await sess.scalar(
        select(func.count()).select_from(TopicConfig).where(TopicConfig.description == q)
    ), "a refused brief left a topic behind"
