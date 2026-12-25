"""Briefs without a database: names, searches, deadlines, coverage (tasks B-276, B-277)."""

from __future__ import annotations

import dataclasses
import datetime as dt

import pytest

from meridian_core import briefs
from meridian_core.ageing import HALF_LIFE_DAYS
from meridian_core.models import Report
from meridian_core.routing import TARGET_TIER
from meridian_core.schemas.briefs import BriefCoverageRead, BriefDraftRead
from meridian_core.search import SearchHit

NOW = dt.datetime(2026, 12, 13, 9, tzinfo=dt.UTC)
TODAY = NOW.date()
QUESTION = "Does shade change how far older residents will walk to a bus stop?"


def hit(source_id: int, *, tier="press", published=None, labels=None, chunk=None) -> SearchHit:
    return SearchHit(
        chunk_id=chunk if chunk is not None else source_id * 100,
        source_id=source_id,
        text="t",
        page_or_offset=None,
        chunk_index=0,
        url=f"https://s{source_id}.test/",
        title=None,
        source_tier=tier,
        publication_date=published,
        language="en",
        topic_labels=labels,
        passage_topics=None,
        page_unit=None,
        media_type=None,
        duplicate_of=None,
        score=1.0,
        lexical_rank=None,
        vector_rank=1,
    )


# -- drift ----------------------------------------------------------------------------


def test_drafting_is_a_routed_task_type():
    assert briefs.TASK_TYPE in TARGET_TIER


def test_coverage_on_the_wire_is_the_dataclass_plus_the_suggestions():
    fields = {f.name for f in dataclasses.fields(briefs.Coverage)}
    assert set(BriefCoverageRead.model_fields) == fields | {"topic", "queries", "drafter"}


def test_a_draft_read_names_only_report_columns():
    columns = set(Report.__table__.columns.keys())
    assert set(BriefDraftRead.model_fields) - {"progress"} <= columns


def test_the_prompt_asks_for_the_sections_the_output_mock_shows():
    for section in ("What the evidence supports", "Where the sources disagree", "What is missing"):
        assert section in briefs.SYSTEM


# -- topic names and searches ---------------------------------------------------------


def test_a_topic_is_named_from_the_questions_content_words():
    name = briefs.topic_for(QUESTION, set())
    assert name.startswith(briefs.TOPIC_PREFIX)
    assert "does" not in name.split("-") and "how" not in name.split("-")
    assert name == "brief-shade-change-far-older-residents"


def test_a_taken_name_gets_a_number_and_stays_within_the_limit():
    long_q = " ".join(["infrastructureprogramme"] * 8)
    first = briefs.topic_for(long_q, set())
    taken = {first}
    for _ in range(12):
        taken.add(briefs.topic_for(long_q, taken))
    assert len(taken) == 13
    assert all(len(t) <= briefs.MAX_TOPIC and not t.endswith("-") for t in taken)


def test_a_question_of_stopwords_still_gets_a_name():
    assert briefs.topic_for("what is it?", set()) == "brief-question"


def test_default_searches_overlap_and_stop_at_three():
    words = " ".join(f"word{chr(97 + i)}" for i in range(20))
    queries = briefs.default_queries(words)
    assert len(queries) == 3
    assert all(len(q.split()) <= briefs.QUERY_WORDS for q in queries)
    assert queries[0].split()[briefs.QUERY_WORDS // 2] == queries[1].split()[0]


def test_a_short_question_is_one_search():
    assert briefs.default_queries(QUESTION) == ["shade change far older residents walk bus stop"]


def test_searches_are_cleaned_and_capped():
    assert briefs.clean_queries(["  a  b ", "a b", "", "c"]) == ["a b", "c"]
    with pytest.raises(briefs.BriefRefused, match="At most"):
        briefs.clean_queries([f"q{i}" for i in range(briefs.MAX_QUERIES + 1)])


@pytest.mark.parametrize("question", ["short", "x" * (briefs.MAX_QUESTION + 1), "what is it then?"])
def test_a_question_without_enough_to_search_is_refused(question):
    with pytest.raises(briefs.BriefRefused):
        briefs.clean_question(question)


# -- deadlines --------------------------------------------------------------------------


def test_a_deadline_between_a_day_and_the_limit_is_accepted():
    for days in (briefs.MIN_DAYS, briefs.MAX_DAYS):
        until = NOW + dt.timedelta(days=days)
        assert briefs.check_deadline(until, now=NOW) == until


@pytest.mark.parametrize(
    "until",
    [
        NOW + dt.timedelta(hours=23),
        NOW + dt.timedelta(days=briefs.MAX_DAYS, seconds=1),
        (NOW + dt.timedelta(days=3)).replace(tzinfo=None),
    ],
)
def test_a_deadline_too_soon_too_late_or_without_a_zone_is_refused(until):
    with pytest.raises(briefs.BriefRefused):
        briefs.check_deadline(until, now=NOW)


# -- coverage ---------------------------------------------------------------------------


def test_coverage_counts_sources_not_passages():
    hits = [hit(1, chunk=1), hit(1, chunk=2), hit(2, tier="government")]
    c = briefs.summarise(hits, limit=200, degraded=False, today=TODAY)
    assert (c.passages, c.sources) == (3, 2)
    assert c.by_tier == {"government": 1, "press": 1}
    assert not c.capped


def test_coverage_says_when_the_search_stopped_at_its_limit():
    c = briefs.summarise([hit(i) for i in range(5)], limit=5, degraded=False, today=TODAY)
    assert c.capped


def test_coverage_staleness_follows_the_half_life_rule():
    old_press = TODAY - dt.timedelta(days=HALF_LIFE_DAYS["press"] + 1)
    stale = briefs.summarise([hit(1, published=old_press)], limit=9, degraded=False, today=TODAY)
    assert stale.stale["tier"] == "press"
    papers = [hit(1, tier="peer_reviewed", published=dt.date(1990, 1, 1))]
    assert briefs.summarise(papers, limit=9, degraded=False, today=TODAY).stale is None


def test_the_newest_date_per_tier_is_the_latest_of_its_sources():
    hits = [hit(1, published=dt.date(2020, 1, 1)), hit(2, published=dt.date(2024, 5, 1)), hit(3)]
    c = briefs.summarise(hits, limit=9, degraded=False, today=TODAY)
    assert c.newest_by_tier == {"press": "2024-05-01"}


def test_overlaps_leave_out_the_briefs_own_topic_and_rank_by_sources():
    hits = [
        hit(1, labels=["walk", "mine"]),
        hit(2, labels=["walk", "heat"]),
        hit(3, labels=["heat", "walk"]),
        hit(4, labels=["bus"]),
    ]
    c = briefs.summarise(hits, limit=9, degraded=False, today=TODAY, exclude_topic="mine")
    assert c.overlaps == [("walk", 3), ("heat", 2), ("bus", 1)]


def test_the_note_says_nothing_was_found_rather_than_counting_zero():
    note = briefs.coverage_note(briefs.summarise([], limit=9, degraded=False, today=TODAY))
    assert "no passages" in note


def test_the_note_names_staleness_weak_tiers_a_cap_and_words_only():
    old = TODAY - dt.timedelta(days=2 * 365)
    c = briefs.summarise(
        [hit(i, published=old) for i in range(3)], limit=3, degraded=True, today=TODAY
    )
    note = briefs.coverage_note(c)
    assert "3+ matching passages in 3 sources (press 3)" in note
    assert "1-year half-life" in note
    assert "Only 0 of the sources" in note
    assert "words alone" in note


def test_the_note_is_quiet_about_what_is_fine():
    hits = [hit(i, tier="government", published=TODAY) for i in range(3)]
    note = briefs.coverage_note(briefs.summarise(hits, limit=9, degraded=False, today=TODAY))
    assert "half-life" not in note and "Only" not in note and "words alone" not in note


def test_the_draft_prompt_puts_the_note_before_the_fenced_passages():
    prompt = briefs.build_draft_prompt("q?", "NOTE", [hit(1)], [])
    assert prompt.index("NOTE") < prompt.index("[1]") < prompt.index("Question: q?")


#: The most output tokens a local reasoning model used, measured on real prompts (`B-284`,
#: docs/features/synthesis.md#calling-a-model). A budget under these returns an empty answer.
MEASURED_WORST = {"drafting": 9_925, "chat": 2_269}


def test_the_budgets_leave_room_for_a_model_that_reasons() -> None:
    """At 4,000 tokens five drafts in six came back empty: the model was still thinking.

    Half again over the worst seen, since one more passage or a harder question reasons longer.
    """
    from meridian_core import briefs, chat

    budgets = {"drafting": briefs.DRAFT_MAX_TOKENS, "chat": chat.ANSWER_MAX_TOKENS}
    for task, worst in MEASURED_WORST.items():
        assert budgets[task] >= 1.5 * worst, f"{task}: {budgets[task]} leaves no room past {worst}"
