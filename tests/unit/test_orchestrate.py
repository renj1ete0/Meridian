"""The synthesis cycle's own bookkeeping (task `P4-09`, §11.10).

What can be decided without a database: whether every stage is accounted for,
and whether the journal says something a person can read. The parts that matter
— that a dry run writes nothing, that a stopped run stays resumable — need a
transaction, and are in `tests/integration/test_orchestrate.py`.
"""

from __future__ import annotations

import asyncio

import pytest

from meridian_core.runs import FINAL_STAGE, STAGES
from worker import orchestrate
from worker.orchestrate import BUILT_BY, RUNNERS, Journal, cycle


def test_every_stage_is_either_built_or_says_who_builds_it() -> None:
    """A stage in neither table would log as "needs nothing".

    Which reads as a stage that ran and found nothing to do — the opposite of
    the truth, and indistinguishable from it in a log nobody is watching.
    """
    unexplained = set(STAGES) - set(BUILT_BY) - set(RUNNERS) - {FINAL_STAGE}

    assert not unexplained, f"stages with neither a runner nor a task named: {sorted(unexplained)}"


def test_no_stage_is_both_built_and_unbuilt() -> None:
    """One table says "this is done" and the other says "this is not". A stage
    in both would report whichever the code happened to consult first, and
    `P4-16` moved three stages from one to the other."""
    assert not set(BUILT_BY) & set(RUNNERS)


def test_the_final_stage_is_not_work() -> None:
    # `done` is a state, not a step. Listing it would make the cycle try to
    # perform it and then look for something after it.
    assert FINAL_STAGE not in BUILT_BY


def test_a_dry_journal_says_nothing_was_written() -> None:
    journal = Journal(dry_run=True)
    journal.note("pull", "read 12 chunks")

    rendered = journal.render()

    assert "nothing was written" in rendered
    assert "pull" in rendered


def test_a_real_journal_does_not_claim_a_dry_run() -> None:
    journal = Journal(dry_run=False)
    journal.note("pull", "read 12 chunks")

    assert "nothing was written" not in journal.render()


def test_an_empty_journal_says_so_rather_than_printing_a_bare_heading() -> None:
    # A heading with nothing under it reads as truncated output.
    assert "(nothing)" in Journal().render()


def test_a_recorded_call_shows_its_arguments() -> None:
    """The point of `--dry-run` is §11.10's "print tool calls" — a tool name
    with no arguments does not tell you what it would have done."""
    journal = Journal(dry_run=True)

    journal.call("add_edge", subject=1, predicate="located_in", object=2)

    rendered = journal.render()
    assert "add_edge" in rendered
    assert "predicate='located_in'" in rendered


def test_entries_keep_the_order_they_happened_in() -> None:
    journal = Journal()
    journal.note("pull", "first")
    journal.call("add_edge", subject=1)
    journal.note("tag", "last")

    assert [line.split()[0] for line in journal.render().splitlines()[1:]] == [
        "pull",
        "call",
        "tag",
    ]


async def test_an_unknown_stop_stage_is_refused_before_anything_starts() -> None:
    """Refused up front, not after a run has been created.

    A typo in `--stop-after` that was noticed halfway through would leave a
    started run behind, and the unique index would then refuse the next one.
    """
    with pytest.raises(ValueError, match="not a stage"):
        await cycle(None, journal=Journal(), now=None, stop_after="taging")


# --------------------------------------------------------------------------
# The daemon's schedule (task `P4-17`, §6.3)
# --------------------------------------------------------------------------
#
# §6.3: "Cron-triggered daily, optionally early-triggered when unprocessed
# novel chunk count crosses a threshold." Both halves matter and they fail
# differently — a missing timer means a quiet corpus is never reasoned over at
# all, and a missing early trigger means a day's crawl waits for the clock
# while the backlog it should have consumed keeps growing.


async def no_briefs(**_) -> dict[str, int]:
    return {}


async def drive_serve(
    monkeypatch, *, waiting: int, polls: int = 1, ups=None, briefs=no_briefs, **kwargs
) -> tuple[int, int]:
    """Run `serve` for a fixed number of polls; report (polls, runs).

    The stop event is set from inside the backlog query, which is the first
    thing each iteration does — so `polls` is exactly the number of times round
    the loop, with no timing in the test at all. An earlier version patched
    `asyncio.wait_for` to make the sleep instant and hung, which is the usual
    reward for being clever about a loop.
    """
    polled: list[int] = []
    ran: list[int] = []
    stopping = asyncio.Event()

    async def counted() -> int:
        polled.append(1)
        if len(polled) >= polls:
            stopping.set()
        return waiting

    async def orchestrated(**_) -> Journal:
        ran.append(1)
        return Journal()

    looks = iter(ups or [])

    async def local_up() -> dict[str, bool]:
        return next(looks, {})

    monkeypatch.setattr(orchestrate, "waiting_chunks", counted)
    monkeypatch.setattr(orchestrate, "local_models_up", local_up)
    monkeypatch.setattr(orchestrate, "run_orchestrator", orchestrated)
    monkeypatch.setattr(orchestrate, "draft_due_briefs", briefs)
    monkeypatch.setattr(orchestrate, "beat", lambda *a, **k: None)

    await orchestrate.serve(stop=stopping, poll_s=0, **kwargs)
    return len(polled), len(ran)


async def test_briefs_are_drafted_on_every_wake(monkeypatch) -> None:
    """`B-277`: a brief's date is noticed within one poll, not at the next synthesis run."""
    looked: list[int] = []

    async def counting(**_) -> dict[str, int]:
        looked.append(1)
        return {"done": 1}

    polls, ran = await drive_serve(
        monkeypatch, waiting=0, polls=3, early_at=10_000, briefs=counting
    )
    assert len(looked) == polls == 3
    assert ran == 1, "drafting a brief must not itself start synthesis"


async def test_a_brief_that_fails_does_not_stop_synthesis(monkeypatch) -> None:
    async def broken(**_) -> dict[str, int]:
        raise RuntimeError("database went away")

    polls, ran = await drive_serve(monkeypatch, waiting=0, polls=2, briefs=broken)
    assert (polls, ran) == (2, 1)


async def test_the_first_cycle_happens_at_startup(monkeypatch) -> None:
    """Not a day later. A container that came up after a crash would otherwise
    do nothing until the next scheduled slot, and the state it came up in is
    exactly the one worth reasoning over."""
    polls, ran = await drive_serve(monkeypatch, waiting=0, early_at=10_000)

    assert (polls, ran) == (1, 1)


async def test_a_large_backlog_runs_before_the_timer(monkeypatch) -> None:
    """§6.3's early trigger. The second poll comes long before the daily
    interval and runs anyway, because the backlog crossed the threshold."""
    polls, ran = await drive_serve(
        monkeypatch, waiting=5_000, early_at=500, polls=2, interval_s=86_400
    )

    assert (polls, ran) == (2, 2)


async def test_a_small_backlog_waits_for_the_timer(monkeypatch) -> None:
    """The other half of the threshold. A run over a handful of passages
    spends a frontier model's attention to learn very little, which is the
    expense the registry exists to avoid."""
    polls, ran = await drive_serve(monkeypatch, waiting=3, early_at=500, polls=3, interval_s=86_400)

    assert (polls, ran) == (3, 1), "only the startup run should have happened"


# §11.7: "every 5 min: poll /health; ready + work queued → drain queue" (`B-227`).


async def test_a_local_model_coming_up_drains_a_small_backlog(monkeypatch) -> None:
    """The GPU machine was off at the daily slot; the run happens when it is back."""
    polls, ran = await drive_serve(
        monkeypatch,
        waiting=3,
        early_at=500,
        polls=3,
        interval_s=86_400,
        ups=[{"local": False}, {"local": False}, {"local": True}],
    )
    assert (polls, ran) == (3, 2)


@pytest.mark.parametrize(
    ("waiting", "ups", "why"),
    [
        (0, [{"local": False}, {"local": True}], "nothing waits"),
        (3, [{"local": True}, {"local": True}], "up at the first look: nothing came up"),
        (3, [{}, {"local": True}], "first seen up, never seen down"),
        (3, [{"local": True}, {"local": False}], "went down, not up"),
    ],
)
async def test_a_local_model_triggers_a_run_only_by_coming_up_with_work(
    monkeypatch, waiting, ups, why
) -> None:
    """Staying up must not run synthesis every five minutes, nor coming up to nothing."""
    polls, ran = await drive_serve(
        monkeypatch, waiting=waiting, early_at=500, polls=2, interval_s=86_400, ups=ups
    )
    assert (polls, ran) == (2, 1), why


async def test_with_a_local_model_to_watch_the_daemon_looks_every_five_minutes(
    monkeypatch,
) -> None:
    waits: list[float] = []
    stopping = asyncio.Event()

    async def counted() -> int:
        return 0

    async def fake_wait_for(awaitable, timeout):
        waits.append(timeout)
        awaitable.close()
        if len(waits) >= 2:
            stopping.set()
        raise TimeoutError

    looks = iter([{"local": False}, {}])

    async def local_up() -> dict[str, bool]:
        return next(looks)

    async def orchestrated(**_) -> Journal:
        return Journal()

    monkeypatch.setattr(orchestrate, "waiting_chunks", counted)
    monkeypatch.setattr(orchestrate, "local_models_up", local_up)
    monkeypatch.setattr(orchestrate, "run_orchestrator", orchestrated)
    monkeypatch.setattr(orchestrate, "draft_due_briefs", no_briefs)
    monkeypatch.setattr(orchestrate, "beat", lambda *a, **k: None)
    monkeypatch.setattr(orchestrate.asyncio, "wait_for", fake_wait_for)

    await orchestrate.serve(stop=stopping, poll_s=900, local_poll_s=300)

    assert waits == [300, 900], "the wait did not follow whether a local model is watched"
