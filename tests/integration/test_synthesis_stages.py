"""The three stages that reason, against a real Postgres (task `P4-16`, §6.3,
§11.8, §11.12).

The model is a double. Everything else is real — the same session, the same
write tools, the same guards, the same high-water mark — because the failures
worth catching here are the ones that only exist when those are real: a mark
that moved over chunks nothing reasoned about, provenance written from the
wrong agent, a refused write taking a run down with it.

Each test names the answer the model gave, because that is the variable. The
answers are the ones real models actually produce: a good one, a truncated
one, an apology, and one citing a passage that was never sent.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid

import pytest
from sqlalchemy import delete, select, update

from meridian_core.chunks import ChunkWrite, replace_chunks
from meridian_core.models import (
    Agent,
    AttributeDefinition,
    AttributeEvent,
    AttributeValue,
    BudgetConfig,
    Chunk,
    Edge,
    Entity,
    Notification,
    ResolutionMatch,
    Run,
    Source,
)
from meridian_core.proposals import answer_items
from meridian_core.provider import Completion, ProviderError
from meridian_core.routing import NoAgentAvailable
from meridian_core.runs import begin_or_resume, unfinished
from meridian_core.sources import upsert_source
from meridian_core.stubs import set_stub
from worker import orchestrate
from worker.orchestrate import Batch, Journal, step

pytestmark = pytest.mark.usefixtures("require_db")

NOW = dt.datetime(2026, 9, 21, 9, 0, tzinfo=dt.UTC)
AGENT = "test-extractor"


def answer(*items: dict) -> str:
    return json.dumps(list(items))


def relation(subject: str, obj: str, **extra) -> dict:
    return {
        "subject": {"name": subject, "node_type": "organisation"},
        "object": {"name": obj, "node_type": "intervention"},
        "relation": "evaluates",
        "citations": [1],
        **extra,
    }


class FakeModel:
    """Two scripted answers and a count of how many times it was asked.

    The count is the assertion in the dry-run test, and it is the only way to
    make that claim: a dry run rolls its transaction back, so "nothing was
    written" is true whether or not the money was spent.
    """

    def __init__(self, *, extract: str = "[]", tag: str = "[]", fails: Exception | None = None):
        self.answers = {"relation_extraction": extract, "tag_attributes": tag}
        self.fails = fails
        self.calls: list[str] = []
        self.schemas: dict[str, dict | None] = {}

    async def __call__(self, sess, run, task_type, **kwargs):
        self.calls.append(task_type)
        self.schemas[task_type] = kwargs.get("schema")
        if self.fails is not None:
            raise self.fails
        return Completion(
            text=self.answers[task_type],
            agent_id=AGENT,
            model="test-model-1",
            input_tokens=100,
            output_tokens=50,
        )


@pytest.fixture
def marker() -> str:
    return f"syn{uuid.uuid4().hex[:8]}"


@pytest.fixture
async def corpus(session_for, marker: str):
    """A source with three chunks, an enabled agent, a budget and one attribute.

    Committed because the stages flush against the same session and the run row
    outlives the transaction; removed afterwards, because the dev database is a
    real corpus somebody else is measuring.
    """
    sess = await session_for("rw")
    await sess.rollback()

    stranded = await unfinished(sess)
    held = None
    if stranded is not None:
        held = (stranded.run_id, stranded.status, stranded.error)
        stranded.status, stranded.error = "failed", "set aside by the test suite"

    source, _ = await upsert_source(
        sess,
        f"https://{marker}.test/report",
        checksum=f"sha256:{uuid.uuid4().hex}",
        source_tier="government",
        title="A report",
        # Screening cleared it: synthesis reads nothing else (`B-280`).
        trust_state="cleared",
    )
    await replace_chunks(
        sess,
        source.source_id,
        [ChunkWrite(text=f"{marker} passage {n}.", chunk_index=n) for n in range(3)],
    )
    await sess.flush()
    # Ids, not rows. `commit()` expires every attribute on these objects, and
    # the next read of one would be lazy IO outside the async context — which
    # surfaces as `MissingGreenlet` and says nothing about the cause.
    source_id = source.source_id
    ids = list(
        await sess.scalars(
            select(Chunk.chunk_id).where(Chunk.source_id == source_id).order_by(Chunk.chunk_id)
        )
    )

    agent = await sess.get(Agent, AGENT)
    if agent is None:
        agent = Agent(agent_id=AGENT, provider="anthropic", model="test-model-1")
        sess.add(agent)
    agent.task_types = ["relation_extraction", "tag_attributes"]
    agent.quality_tier = 4
    agent.enabled = True

    budget = await sess.get(BudgetConfig, 1)
    # Whether this fixture *created* the row matters at teardown: an earlier
    # version restored a pre-existing cap and silently kept a row it had made
    # itself, leaving the dev database with a half-configured budget that a
    # later test then failed on. A fixture that creates shared configuration
    # has to remove it again.
    budget_created = budget is None
    previous_budget = None
    if budget_created:
        sess.add(BudgetConfig(budget_id=1, max_tokens_per_run=1_000_000, max_seeds_per_run=10))
    else:
        previous_budget = budget.max_tokens_per_run
        budget.max_tokens_per_run = budget.max_tokens_per_run or 1_000_000

    attribute = AttributeDefinition(name=f"{marker}-density", scope="global", status="active")
    sess.add(attribute)
    await sess.commit()

    yield sess, ids, marker

    await sess.rollback()
    await sess.execute(delete(ResolutionMatch).where(ResolutionMatch.mention.like(f"{marker}%")))
    entity_ids = list(
        await sess.scalars(select(Entity.entity_id).where(Entity.canonical_name.like(f"{marker}%")))
    )
    if entity_ids:
        await sess.execute(delete(AttributeValue).where(AttributeValue.entity_id.in_(entity_ids)))
        await sess.execute(
            delete(Edge).where(Edge.from_node.in_(entity_ids) | Edge.to_node.in_(entity_ids))
        )
        await sess.execute(delete(Entity).where(Entity.entity_id.in_(entity_ids)))
    await sess.execute(delete(Notification).where(Notification.title.like(f"%{marker}%")))
    await sess.execute(
        delete(AttributeDefinition).where(AttributeDefinition.name.like(f"{marker}%"))
    )
    await sess.execute(delete(Chunk).where(Chunk.source_id == source_id))
    await sess.execute(delete(Source).where(Source.source_id == source_id))
    await sess.execute(delete(Run).where(Run.agent_id == AGENT))
    await sess.execute(delete(Agent).where(Agent.agent_id == AGENT))
    if budget_created:
        await sess.execute(delete(BudgetConfig).where(BudgetConfig.budget_id == 1))
    elif previous_budget is not None:
        row = await sess.get(BudgetConfig, 1)
        row.max_tokens_per_run = previous_budget
    if held is not None:
        run_id, status, error = held
        row = await sess.get(Run, run_id)
        if row is not None:
            row.status, row.error = status, error
    await sess.commit()


async def drive(sess, ids, model: FakeModel, monkeypatch, *, dry_run: bool = False):
    """Walk pull → extract → tag over exactly the chunks this test made.

    The mark is set one below the first of them rather than left unset: a fresh
    run asks about the whole corpus, and the dev database is a real one, so an
    unset mark would batch somebody else's chunks and the citation numbers
    would point at them.
    """
    monkeypatch.setattr(orchestrate, "complete", model)
    journal = Journal(dry_run=dry_run)
    run, _ = await begin_or_resume(sess, agent_id=AGENT, now=NOW)
    run.last_chunk_id = ids[0] - 1
    await sess.flush()

    batch = Batch()
    for _ in ("pull", "extract", "tag"):
        await step(sess, run, journal=journal, now=NOW, batch=batch)
    return run, journal, batch


# --------------------------------------------------------------------------
# The path that works
# --------------------------------------------------------------------------


async def test_a_good_answer_becomes_an_edge_with_its_citations(corpus, monkeypatch) -> None:
    sess, ids, marker = corpus
    model = FakeModel(extract=answer(relation(f"{marker} Agency", f"{marker} Scheme")))

    run, journal, _ = await drive(sess, ids, model, monkeypatch)

    edge = (
        await sess.scalars(
            select(Edge)
            .join(Entity, Edge.from_node == Entity.entity_id)
            .where(Entity.canonical_name == f"{marker} Agency")
        )
    ).one()
    assert edge.relation_type == "evaluates"
    assert edge.supporting_chunk_ids == [ids[0]], (
        "citation [1] is the first passage sent, not the first chunk in the corpus"
    )
    assert run.edges_added == 1
    assert "add_edge" in journal.render()


async def test_each_stage_hands_the_model_its_answer_schema_for_this_batch(
    corpus, monkeypatch
) -> None:
    """`B-247`: the schema is built for the batch that was sent (citations up to its size)
    and, for tagging, for the attributes active in the database, not a list in code."""
    sess, ids, _ = corpus
    model = FakeModel(extract=answer(relation("A", "B")))

    await drive(sess, ids, model, monkeypatch)

    edges = answer_items(model.schemas["relation_extraction"])
    assert edges["properties"]["citations"]["items"]["maximum"] == len(ids)
    active = set(
        await sess.scalars(
            select(AttributeDefinition.name).where(AttributeDefinition.status == "active")
        )
    )
    tags = answer_items(model.schemas["tag_attributes"])
    assert set(tags["properties"]["attribute"]["enum"]) == active


async def test_the_edge_records_the_agent_that_produced_it(corpus, monkeypatch) -> None:
    """§11.12: every derived row records which model produced it, or quality
    cannot be improved retroactively and the downgrade guard has nothing to
    compare."""
    sess, ids, marker = corpus
    model = FakeModel(extract=answer(relation(f"{marker} Agency", f"{marker} Scheme")))

    await drive(sess, ids, model, monkeypatch)

    edge = (
        await sess.scalars(
            select(Edge)
            .join(Entity, Edge.from_node == Entity.entity_id)
            .where(Entity.canonical_name == f"{marker} Agency")
        )
    ).one()
    assert (edge.produced_by, edge.model, edge.quality_tier) == (AGENT, "test-model-1", 4)


async def test_both_ends_of_the_edge_became_nodes(corpus, monkeypatch) -> None:
    """The model names mentions; the server decides which nodes they are. An
    edge whose ends were never resolved is the thing `add_edge` refuses."""
    sess, ids, marker = corpus
    model = FakeModel(extract=answer(relation(f"{marker} Agency", f"{marker} Scheme")))

    await drive(sess, ids, model, monkeypatch)

    names = set(
        await sess.scalars(
            select(Entity.canonical_name).where(Entity.canonical_name.like(f"{marker}%"))
        )
    )
    assert names == {f"{marker} Agency", f"{marker} Scheme"}


async def test_the_same_claim_twice_corroborates_rather_than_duplicating(
    corpus, monkeypatch
) -> None:
    """Two passages stating one relation is one edge with two citations. The
    alternative makes every count downstream a count of extraction passes."""
    sess, ids, marker = corpus
    both = answer(
        relation(f"{marker} Agency", f"{marker} Scheme"),
        {**relation(f"{marker} Agency", f"{marker} Scheme"), "citations": [2]},
    )

    run, _, _ = await drive(sess, ids, FakeModel(extract=both), monkeypatch)

    edges = list(
        await sess.scalars(
            select(Edge)
            .join(Entity, Edge.from_node == Entity.entity_id)
            .where(Entity.canonical_name == f"{marker} Agency")
        )
    )
    assert len(edges) == 1
    assert edges[0].supporting_chunk_ids == [ids[0], ids[1]]
    assert run.edges_added == 1, "corroboration is not a new edge"


async def test_a_name_resolved_to_an_existing_node_is_recorded_with_its_run(
    corpus, monkeypatch
) -> None:
    """`B-273`: the second claim's names join the nodes the first founded, and each join is
    recorded for the graph audit with the run and the agent that named it."""
    sess, ids, marker = corpus
    both = answer(
        relation(f"{marker} Agency", f"{marker} Scheme"),
        {**relation(f"{marker} Agency", f"{marker} Scheme"), "citations": [2]},
    )

    run, _, _ = await drive(sess, ids, FakeModel(extract=both), monkeypatch)

    matches = list(
        await sess.scalars(
            select(ResolutionMatch)
            .where(ResolutionMatch.mention.like(f"{marker}%"))
            .order_by(ResolutionMatch.match_id)
        )
    )
    assert [m.mention for m in matches] == [f"{marker} Agency", f"{marker} Scheme"]
    assert {m.run_id for m in matches} == {run.run_id}
    assert {(m.produced_by, m.model, m.quality_tier) for m in matches} == {
        (AGENT, "test-model-1", 4)
    }
    assert all(m.supporting_chunk_ids == [ids[1]] for m in matches)
    assert all(m.node_chunk_ids == [ids[0]] for m in matches)


async def test_a_tag_lands_on_the_entity_extraction_created(corpus, monkeypatch) -> None:
    sess, ids, marker = corpus
    model = FakeModel(
        extract=answer(relation(f"{marker} Agency", f"{marker} Scheme")),
        tag=answer(
            {
                "entity": {"name": f"{marker} Agency", "node_type": "organisation"},
                "attribute": f"{marker}-density",
                "value": "high",
                "citations": [1],
            }
        ),
    )

    run, _, _ = await drive(sess, ids, model, monkeypatch)

    value = (
        await sess.scalars(
            select(AttributeValue)
            .join(Entity, AttributeValue.entity_id == Entity.entity_id)
            .where(Entity.canonical_name == f"{marker} Agency")
        )
    ).one()
    assert value.value == "high"
    assert run.tags_added == 1


async def test_a_tag_off_the_schema_is_kept_as_evidence_and_judged_not_tagged(
    corpus, monkeypatch
) -> None:
    """`P7-01`: a model naming an attribute the schema lacks proposes it. The value is kept,
    with provenance, on a `proposed` definition; the gate refuses it on one source; and the
    run counts no tag, because nothing was tagged."""
    sess, ids, marker = corpus
    model = FakeModel(
        tag=answer(
            {
                "entity": {"name": f"{marker} Agency", "node_type": "organisation"},
                "attribute": f"{marker} Canopy",
                "value": "dense",
                "citations": [1],
            }
        ),
    )

    run, journal, _ = await drive(sess, ids, model, monkeypatch)

    definition = (
        await sess.scalars(
            select(AttributeDefinition).where(AttributeDefinition.name == f"{marker}_canopy")
        )
    ).one()
    assert definition.status == "proposed"
    value = (
        await sess.scalars(
            select(AttributeValue).where(AttributeValue.attribute_id == definition.attribute_id)
        )
    ).one()
    assert (value.value, value.produced_by, value.supporting_chunk_ids) == (
        "dense",
        AGENT,
        [ids[0]],
    )
    assert run.tags_added == 0
    events = list(
        await sess.scalars(
            select(AttributeEvent.kind)
            .where(AttributeEvent.attribute_id == definition.attribute_id)
            .order_by(AttributeEvent.event_id)
        )
    )
    assert events == ["proposed", "refused"]
    assert "evidence from 1 of 3 independent sources" in journal.render()


async def test_the_tagging_prompt_carries_the_wordings_already_in_use(corpus, monkeypatch) -> None:
    """`B-170`: a value tagged once is offered back, most used first, numbers left out."""
    sess, ids, marker = corpus
    attribute = (
        await sess.scalars(
            select(AttributeDefinition).where(AttributeDefinition.name == f"{marker}-density")
        )
    ).one()
    entities = [
        Entity(
            canonical_name=f"{marker} place {n}", node_type="place", supporting_chunk_ids=[ids[0]]
        )
        for n in range(4)
    ]
    sess.add_all(entities)
    await sess.flush()
    for entity, value, numeric in zip(
        entities, ["high", "high", "low", None], [None, None, None, 4.5], strict=True
    ):
        sess.add(
            AttributeValue(
                entity_id=entity.entity_id,
                attribute_id=attribute.attribute_id,
                value=value,
                value_numeric=numeric,
                supporting_chunk_ids=[ids[0]],
            )
        )
    await sess.commit()

    found = await orchestrate.values_in_use(sess)
    assert found[f"{marker}-density"] == ["high", "low"]
    assert all(name != f"{marker}-density" or None not in v for name, v in found.items())

    attribute.status = "retired"
    await sess.commit()
    assert f"{marker}-density" not in await orchestrate.values_in_use(sess), (
        "a retired attribute is not offered"
    )
    attribute.status = "active"
    await sess.commit()

    seen: list[str] = []

    class Recording(FakeModel):
        async def __call__(self, sess, run, task_type, **kwargs):
            seen.append(kwargs["system"])
            return await super().__call__(sess, run, task_type, **kwargs)

    await drive(sess, ids, Recording(), monkeypatch)
    assert any('in use: "high", "low"' in prompt for prompt in seen)


REFERENCE_LIST = "\n".join(
    f"Author{n}, A. B. ({2000 + n}). A study of things. Journal of Studies, {n}, 1–9."
    for n in range(5)
)


@pytest.mark.parametrize("where", [1, 2], ids=["in the middle", "at the end"])
async def test_a_reference_list_is_left_out_and_the_mark_moves_over_it(
    corpus, monkeypatch, where
) -> None:
    """`B-171`: a model asked for claims was reading bibliographies, a batch at a time."""
    sess, ids, marker = corpus
    await sess.execute(
        update(Chunk).where(Chunk.chunk_id == ids[where]).values(text=REFERENCE_LIST)
    )
    await sess.commit()

    run, journal, batch = await drive(sess, ids, FakeModel(), monkeypatch)

    kept = [p.chunk_id for p in batch.passages if p.chunk_id in ids]
    assert kept == [i for n, i in enumerate(ids) if n != where]
    assert "1 reference-list passages left out" in journal.render()
    assert run.last_chunk_id >= ids[-1], "the mark covers what was left out, at the end too"


# --------------------------------------------------------------------------
# The mark, which is what makes a run resumable
# --------------------------------------------------------------------------


async def test_the_mark_moves_only_after_the_last_stage_that_read_the_batch(
    corpus, monkeypatch
) -> None:
    """`extract` and `tag` read the same batch, so it has been reasoned over
    only when the second one is done. A mark that moved after `extract` would
    abandon the batch if tagging then failed."""
    sess, ids, marker = corpus
    monkeypatch.setattr(orchestrate, "complete", FakeModel(extract=answer(relation("A", "B"))))
    journal = Journal()
    run, _ = await begin_or_resume(sess, agent_id=AGENT, now=NOW)
    run.last_chunk_id = ids[0] - 1
    await sess.flush()
    batch = Batch()

    await step(sess, run, journal=journal, now=NOW, batch=batch)  # pull
    assert run.last_chunk_id == ids[0] - 1
    await step(sess, run, journal=journal, now=NOW, batch=batch)  # extract
    assert run.last_chunk_id == ids[0] - 1, "extract must not claim the batch"
    await step(sess, run, journal=journal, now=NOW, batch=batch)  # tag

    assert run.last_chunk_id == ids[-1]


async def test_a_batch_the_model_found_nothing_in_still_advances(corpus, monkeypatch) -> None:
    """An empty answer is an answer. A run that refused to advance over it
    would re-read the same passages every cycle for ever."""
    sess, ids, _ = corpus

    run, _, _ = await drive(sess, ids, FakeModel(extract="[]", tag="[]"), monkeypatch)

    assert run.last_chunk_id == ids[-1]
    assert run.edges_added == 0


async def test_a_deferred_run_leaves_the_mark_where_it_was(corpus, monkeypatch) -> None:
    """§13.4: a provider outage defers rather than crashes, and the batch it
    could not reason over must be pulled again next time."""
    sess, ids, _ = corpus
    model = FakeModel(fails=ProviderError("every agent refused"))
    monkeypatch.setattr(orchestrate, "complete", model)
    journal = Journal()
    run, _ = await begin_or_resume(sess, agent_id=AGENT, now=NOW)
    run.last_chunk_id = ids[0] - 1
    await sess.flush()
    batch = Batch()

    await step(sess, run, journal=journal, now=NOW, batch=batch)
    with pytest.raises(orchestrate.Deferred):
        await step(sess, run, journal=journal, now=NOW, batch=batch)

    assert run.last_chunk_id == ids[0] - 1
    assert run.status == "deferred"
    assert "deferred" in journal.render()


async def test_a_registry_with_no_agent_defers_rather_than_failing(corpus, monkeypatch) -> None:
    sess, ids, _ = corpus
    monkeypatch.setattr(
        orchestrate, "complete", FakeModel(fails=NoAgentAvailable("nothing declares it"))
    )
    journal = Journal()
    run, _ = await begin_or_resume(sess, agent_id=AGENT, now=NOW)
    run.last_chunk_id = ids[0] - 1
    await sess.flush()
    batch = Batch()
    await step(sess, run, journal=journal, now=NOW, batch=batch)

    with pytest.raises(orchestrate.Deferred):
        await step(sess, run, journal=journal, now=NOW, batch=batch)

    assert run.status == "deferred"


# --------------------------------------------------------------------------
# Answers that are wrong, and the run that carries on anyway
# --------------------------------------------------------------------------


async def test_a_citation_outside_the_batch_writes_nothing_and_keeps_going(
    corpus, monkeypatch
) -> None:
    """A model citing passage nine of a batch of three has stopped describing
    what it was given. The edge is dropped; the run is not."""
    sess, ids, marker = corpus
    model = FakeModel(
        extract=answer(
            {**relation(f"{marker} Agency", f"{marker} Scheme"), "citations": [9]},
            {**relation(f"{marker} Other", f"{marker} Scheme"), "citations": [2]},
        )
    )

    run, journal, _ = await drive(sess, ids, model, monkeypatch)

    names = set(
        await sess.scalars(
            select(Entity.canonical_name).where(Entity.canonical_name.like(f"{marker}%"))
        )
    )
    assert f"{marker} Agency" not in names, "an unverifiable citation writes nothing at all"
    assert f"{marker} Other" in names, "its neighbour was fine and must survive"
    assert "was not in this batch" in journal.render()
    assert run.edges_added == 1


async def test_an_apology_is_recorded_and_the_run_finishes(corpus, monkeypatch) -> None:
    sess, ids, _ = corpus
    model = FakeModel(extract="I'm sorry, I can't help with that.")

    run, journal, _ = await drive(sess, ids, model, monkeypatch)

    assert run.edges_added == 0
    assert "no JSON in the answer" in journal.render()
    assert run.status == "running", "an unusable answer is not a failed run"


async def test_a_refused_write_does_not_end_the_batch(corpus, monkeypatch) -> None:
    """`tag_entity` refuses an attribute that is not active (§7.3). The refusal
    is the system working, and the next proposal must still be tried."""
    sess, ids, marker = corpus
    model = FakeModel(
        extract=answer(relation(f"{marker} Agency", f"{marker} Scheme")),
        tag=answer(
            {
                "entity": {"name": f"{marker} Agency", "node_type": "organisation"},
                "attribute": "an-attribute-nobody-defined",
                "value": "high",
                "citations": [1],
            },
            {
                "entity": {"name": f"{marker} Agency", "node_type": "organisation"},
                "attribute": f"{marker}-density",
                "value": "high",
                "citations": [1],
            },
        ),
    )

    run, journal, _ = await drive(sess, ids, model, monkeypatch)

    assert run.tags_added == 1
    assert "refused" in journal.render()


# --------------------------------------------------------------------------
# The dry run
# --------------------------------------------------------------------------


async def test_a_dry_run_does_not_call_the_model_at_all(corpus, monkeypatch) -> None:
    """The claim `--dry-run` cannot make by rolling back: a call that happened
    spent real money, and the record of having spent it is rolled back with
    everything else, so the ledger would understate the run."""
    sess, ids, marker = corpus
    model = FakeModel(extract=answer(relation(f"{marker} Agency", f"{marker} Scheme")))

    run, journal, _ = await drive(sess, ids, model, monkeypatch, dry_run=True)

    assert model.calls == []
    assert run.edges_added == 0
    assert run.last_chunk_id == ids[0] - 1
    assert "no model is called on a dry run" in journal.render()


async def test_a_dry_run_still_says_what_it_would_have_sent(corpus, monkeypatch) -> None:
    sess, ids, _ = corpus

    _, journal, batch = await drive(sess, ids, FakeModel(), monkeypatch, dry_run=True)

    assert len(batch.passages) == 3
    assert "would send 3 passages" in journal.render()


# --------------------------------------------------------------------------
# What `pull` leaves out
# --------------------------------------------------------------------------


async def test_a_superseded_chunk_is_not_reasoned_over(corpus, monkeypatch) -> None:
    """`P1-32` supersedes rather than deletes, so the text is still here — it
    is just no longer what the page says, and spending tokens to conclude
    something about a withdrawn passage is the worst kind of waste."""
    sess, ids, _ = corpus
    (await sess.get(Chunk, ids[1])).superseded_at = NOW
    await sess.flush()

    _, _, batch = await drive(sess, ids, FakeModel(), monkeypatch, dry_run=True)

    assert [passage.chunk_id for passage in batch.passages] == [ids[0], ids[2]]


async def test_a_known_duplicate_is_not_reasoned_over(corpus, monkeypatch) -> None:
    """The novelty gate already judged it the same text as something the corpus
    holds (§6.1). Reasoning over it again reaches the same conclusion and pays
    for it twice."""
    sess, ids, _ = corpus
    (await sess.get(Chunk, ids[2])).duplicate_of = ids[0]
    await sess.flush()

    _, _, batch = await drive(sess, ids, FakeModel(), monkeypatch, dry_run=True)

    assert [passage.chunk_id for passage in batch.passages] == [ids[0], ids[1]]


async def test_a_junk_source_is_not_reasoned_over(corpus, monkeypatch) -> None:
    """`P2-21`: search and the map already leave junk out, and `--demote-offtopic`
    relies on that being true everywhere a reader or a model meets the corpus.
    A passage from a source the corpus has decided is not evidence must not
    become an edge — the next id after the good ones is the one that would."""
    sess, ids, marker = corpus
    junk, _ = await upsert_source(
        sess,
        f"https://{marker}.test/junk",
        checksum=f"sha256:{uuid.uuid4().hex}",
        retention_tier="junk",
    )
    await replace_chunks(
        sess, junk.source_id, [ChunkWrite(text=f"{marker} junk passage.", chunk_index=0)]
    )
    await sess.flush()
    junk_ids = list(
        await sess.scalars(select(Chunk.chunk_id).where(Chunk.source_id == junk.source_id))
    )
    assert junk_ids and junk_ids[0] > ids[-1]
    # Committed, so nothing a stage rolls back can make the junk passage
    # vanish before `pull` looks — which would pass this test for free.
    await sess.commit()

    try:
        _, _, batch = await drive(sess, ids, FakeModel(), monkeypatch, dry_run=True)
    finally:
        # The fixture removes its own source's chunks and nothing else.
        await sess.rollback()
        await sess.execute(delete(Source).where(Source.url == f"https://{marker}.test/junk"))
        await sess.commit()

    pulled = [passage.chunk_id for passage in batch.passages]
    assert pulled[: len(ids)] == ids
    assert not set(junk_ids) & set(pulled)


async def test_only_screened_sources_are_reasoned_over(corpus, monkeypatch) -> None:
    """`B-280`, §11.8: pull hands passages to a model, so it reads cleared sources only.

    Every other trust state, `unscreened` included, is left out: a page nobody examined is
    not cleared. Each state's source comes after the good ones, where it would be pulled.
    """
    from meridian_core.models.mixins import TRUST_STATE
    from meridian_core.trust import READABLE_STATES

    sess, ids, marker = corpus
    unread = [s for s in TRUST_STATE.enums if s not in READABLE_STATES]
    assert unread, "every trust state is readable — this probe would be vacuous"
    urls = [f"https://{marker}.test/{state}" for state in unread]
    held: list[int] = []
    for url, state in zip(urls, unread, strict=True):
        source, _ = await upsert_source(
            sess, url, checksum=f"sha256:{uuid.uuid4().hex}", trust_state=state
        )
        await replace_chunks(
            sess, source.source_id, [ChunkWrite(text=f"{marker} {state}.", chunk_index=0)]
        )
        await sess.flush()
        held += list(
            await sess.scalars(select(Chunk.chunk_id).where(Chunk.source_id == source.source_id))
        )
    assert held and min(held) > ids[-1]
    await sess.commit()

    try:
        _, _, batch = await drive(sess, ids, FakeModel(), monkeypatch, dry_run=True)
    finally:
        await sess.rollback()
        await sess.execute(delete(Source).where(Source.url.in_(urls)))
        await sess.commit()

    pulled = [passage.chunk_id for passage in batch.passages]
    assert pulled[: len(ids)] == ids, "the cleared passages were not pulled"
    assert not set(held) & set(pulled), "a passage screening has not cleared was pulled"


async def test_a_paywall_stub_is_not_reasoned_over(corpus, monkeypatch) -> None:
    """`B-256`: a stub holds a walled article's headline and teaser. An edge from it would
    cite an article nobody read. A stub whose mark is cleared (the article arrived) is
    read again, so the filter is the mark and not the URL or the text."""
    sess, ids, marker = corpus
    urls = [f"https://{marker}.test/walled", f"https://{marker}.test/freed"]
    sources = []
    for url in urls:
        source, _ = await upsert_source(
            sess, url, checksum=f"sha256:{uuid.uuid4().hex}", trust_state="cleared"
        )
        set_stub(source, {"reason": "paywall", "rule": "isAccessibleForFree", "from": "page"})
        await replace_chunks(
            sess, source.source_id, [ChunkWrite(text=f"{marker} headline.", chunk_index=0)]
        )
        sources.append(source)
    set_stub(sources[1], None)
    await sess.flush()
    walled, freed = [
        list(await sess.scalars(select(Chunk.chunk_id).where(Chunk.source_id == s.source_id)))
        for s in sources
    ]
    assert walled and freed and min(walled + freed) > ids[-1]
    await sess.commit()

    try:
        _, _, batch = await drive(sess, ids, FakeModel(), monkeypatch, dry_run=True)
    finally:
        await sess.rollback()
        await sess.execute(delete(Source).where(Source.url.in_(urls)))
        await sess.commit()

    pulled = [passage.chunk_id for passage in batch.passages]
    assert pulled[: len(ids)] == ids
    assert not set(walled) & set(pulled)
    assert set(freed) <= set(pulled)


# --------------------------------------------------------------------------
# The relay agent: a real `complete`, with a directory for a model (`P4-18`)
# --------------------------------------------------------------------------


async def test_a_relay_agent_defers_then_writes_what_it_was_told(
    corpus, monkeypatch, tmp_path
) -> None:
    """The whole exchange through the real provider chain, budget and guards.

    Asked once, the relay leaves the prompt and the stage defers, writing
    nothing and leaving the mark alone. Answered, the same batch asks the same
    question, finds the answer, and the edge is written with the relay row's
    model as its provenance — the thing that makes a session-produced edge
    distinguishable from an API-produced one for ever after.
    """
    sess, ids, marker = corpus
    monkeypatch.setenv("MERIDIAN_RELAY_DIR", str(tmp_path))
    agent = await sess.get(Agent, AGENT)
    agent.provider, agent.model = "relay", "claude-opus-5-5"
    await sess.flush()

    journal = Journal(dry_run=False)
    run, _ = await begin_or_resume(sess, agent_id=AGENT, now=NOW)
    run.last_chunk_id = ids[0] - 1
    await sess.flush()
    batch = Batch()
    await step(sess, run, journal=journal, now=NOW, batch=batch)  # pull

    with pytest.raises(orchestrate.Deferred):
        await step(sess, run, journal=journal, now=NOW, batch=batch)  # extract, unanswered

    (left,) = tmp_path.glob("*.prompt.json")
    asked = json.loads(left.read_text())
    assert f"{marker} passage 0." in asked["prompt"], "the prompt carries the batch"
    assert run.last_chunk_id == ids[0] - 1, "an unanswered batch must not move the mark"
    assert not list(
        await sess.scalars(select(Entity).where(Entity.canonical_name.like(f"{marker}%")))
    )

    (tmp_path / f"{asked['key']}.answer.txt").write_text(
        answer(relation(f"{marker} Agency", f"{marker} Scheme")), encoding="utf-8"
    )
    # Resumed the way the next cycle resumes it. The batch object is kept only
    # because a resumed run re-pulls from the unmoved mark, which is these
    # same chunks — the property the relay key depends on.
    run, resumed = await begin_or_resume(sess, agent_id=AGENT, now=NOW)
    assert resumed and run.stage == "extract"
    await step(sess, run, journal=journal, now=NOW, batch=batch)  # extract, answered

    edge = (
        await sess.scalars(
            select(Edge)
            .join(Entity, Edge.from_node == Entity.entity_id)
            .where(Entity.canonical_name == f"{marker} Agency")
        )
    ).one()
    assert (edge.produced_by, edge.model, edge.quality_tier) == (AGENT, "claude-opus-5-5", 4)
    assert edge.supporting_chunk_ids == [ids[0]]
    assert run.tokens_used and run.tokens_used > 0, "a relay answer is charged, not free"


async def test_pull_leaves_junk_out_of_the_batch(corpus, monkeypatch) -> None:
    """`B-42`: site furniture demoted to junk had still been fed to the model —
    whole batches of privacy policies and search pages with nothing to extract."""
    sess, ids, marker = corpus
    source = await sess.scalar(
        select(Source)
        .join(Chunk, Chunk.source_id == Source.source_id)
        .where(Chunk.chunk_id == ids[0])
    )
    source.retention_tier = "junk"
    await sess.flush()

    _, journal, batch = await drive(sess, ids, FakeModel(), monkeypatch)

    assert not {passage.chunk_id for passage in batch.passages} & set(ids)


# --------------------------------------------------------------------------
# On-topic synthesis, when the deployment asks for it (`B-63`)
# --------------------------------------------------------------------------


async def _examine(sess, chunk_ids, labels) -> None:
    from meridian_core.models import ChunkTopics

    for cid in chunk_ids:
        sess.add(
            ChunkTopics(
                chunk_id=cid, topic_labels=list(labels), topic_scores={}, topic_basis="test"
            )
        )
    await sess.flush()


async def test_off_by_default_every_live_passage_is_pulled(corpus, monkeypatch) -> None:
    sess, ids, _ = corpus
    monkeypatch.delenv(orchestrate.ON_TOPIC_ENV, raising=False)
    _, _, batch = await drive(sess, ids, FakeModel(), monkeypatch, dry_run=True)
    assert [p.chunk_id for p in batch.passages][: len(ids)] == ids


async def test_on_topic_only_skips_a_passage_examined_and_about_nothing(
    corpus, monkeypatch
) -> None:
    sess, ids, _ = corpus
    monkeypatch.setenv(orchestrate.ON_TOPIC_ENV, "true")
    await _examine(sess, ids[:1], ["walkability"])
    await _examine(sess, ids[1:], [])

    _, _, batch = await drive(sess, ids, FakeModel(), monkeypatch, dry_run=True)

    pulled = [p.chunk_id for p in batch.passages]
    assert ids[0] in pulled and not set(ids[1:]) & set(pulled)


async def test_on_topic_only_never_passes_a_passage_not_yet_examined(corpus, monkeypatch) -> None:
    """The mark only moves forward: skipping an unlabelled passage would be for good."""
    sess, ids, _ = corpus
    monkeypatch.setenv(orchestrate.ON_TOPIC_ENV, "true")
    await _examine(sess, [ids[0], ids[2]], ["walkability"])  # ids[1] not examined

    _, _, batch = await drive(sess, ids, FakeModel(), monkeypatch, dry_run=True)

    assert [p.chunk_id for p in batch.passages] == [ids[0]]


# --------------------------------------------------------------------------
# Resuming a deferred run (B-162)


class DefersOnce(FakeModel):
    """Refuses its first call for one task, as an unanswered relay does, then answers."""

    def __init__(self, defer: str, **answers):
        super().__init__(**answers)
        self.defer = defer

    async def __call__(self, sess, run, task_type, **kwargs):
        self.calls.append(task_type)
        if task_type == self.defer and self.calls.count(task_type) == 1:
            raise ProviderError("waiting for an answer")
        return Completion(
            text=self.answers[task_type],
            agent_id=AGENT,
            model="test-model-1",
            input_tokens=100,
            output_tokens=50,
        )


async def started_at_our_chunks(sess, ids):
    run, _ = await begin_or_resume(sess, agent_id=AGENT, now=NOW)
    run.last_chunk_id = ids[0] - 1
    await sess.flush()
    return run


@pytest.mark.parametrize("defer", ["relation_extraction", "tag_attributes"])
async def test_a_run_resumed_after_a_deferral_finishes_its_own_batch(
    corpus, monkeypatch, defer
) -> None:
    """A run deferred at `extract` or `tag` used to resume with no batch, finish having
    reasoned over nothing, and leave the next run to ask the model again for a stage that had
    already been answered: twice the spend for every deferral."""
    from worker.orchestrate import cycle

    sess, ids, marker = corpus
    model = DefersOnce(defer, extract=answer(relation(f"{marker} Agency", f"{marker} Scheme")))
    monkeypatch.setattr(orchestrate, "complete", model)
    run = await started_at_our_chunks(sess, ids)

    # Each wake comes after the last one's heartbeat has gone stale, as the scheduler's would.
    from meridian_core.runs import STALE_AFTER

    later = NOW + STALE_AFTER * 2
    first = await cycle(sess, journal=Journal(), now=later, agent_id=AGENT)
    assert first.status != "done" and first.last_chunk_id == ids[0] - 1

    second = await cycle(sess, journal=Journal(), now=later + STALE_AFTER * 2, agent_id=AGENT)

    assert second.run_id == run.run_id, "the deferred run finishes, not a new one"
    assert second.status == "done"
    assert second.last_chunk_id == max(ids), "the resumed run reasons over its batch"
    assert model.calls.count("relation_extraction") == (2 if defer == "relation_extraction" else 1)
    assert model.calls.count("tag_attributes") == (2 if defer == "tag_attributes" else 1)
