"""Input the API used to answer with a 500, found by fuzzing it (`B-282`).

Each was a client's mistake that only Postgres noticed: an id past int64, a NUL byte in text,
an explicit null for a column that cannot be empty, a filter value that is not an enum
member, a focus on a node that does not exist, an edit that collides with another row. Each
must be a 4xx that says why, and must change nothing.
"""

from __future__ import annotations

import ast
import pathlib
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
from sqlalchemy import delete, select

from api.main import create_app
from meridian_core.db import dispose_engines
from meridian_core.models import GazetteerTerm, SavedView, TopicConfig

pytestmark = pytest.mark.usefixtures("require_db")

TOO_BIG = 2**70
ROUTES = pathlib.Path(__file__).parents[2] / "services/api/api/routes"


@pytest.fixture
async def client(monkeypatch) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setenv("MERIDIAN_ADMIN_ALLOW_ANONYMOUS", "true")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(), raise_app_exceptions=False),
        base_url="http://api.test",
    ) as c:
        yield c
    await dispose_engines()


@pytest.fixture
def marker() -> str:
    return f"fz{uuid.uuid4().hex[:10]}"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", f"/api/explore/nodes/{TOO_BIG}"),
        ("GET", f"/api/admin/graph-audit/{TOO_BIG}"),
        ("GET", f"/api/explore/export/bibtex?source_id={TOO_BIG}"),
        ("POST", f"/api/admin/gazetteer/{TOO_BIG}/approve"),
        ("POST", f"/api/admin/graph-audit/matches/{TOO_BIG}/split"),
        ("GET", f"/api/explore/nodes/{-TOO_BIG}"),
    ],
)
async def test_an_id_past_int64_is_a_422(client, method, path) -> None:
    response = await client.request(method, path)
    assert response.status_code == 422, response.text
    assert "range" in response.json()["detail"]


async def test_a_count_past_int32_is_a_422(client) -> None:
    response = await client.put("/api/admin/budget", json={"max_seeds_per_run": 2**40})
    assert response.status_code == 422, response.text


async def test_a_nul_byte_in_text_is_a_422(client, session_for, marker) -> None:
    response = await client.post(
        "/api/admin/annotations", json={"title": f"{marker}\u0000", "body": "x"}
    )
    assert response.status_code == 422, response.text
    assert "NUL" in response.json()["detail"]


@pytest.mark.parametrize("kind", ["", "null", "not-a-type"])
async def test_a_notification_type_that_is_not_one_is_a_422(client, kind) -> None:
    response = await client.get("/api/explore/notifications", params={"notification_type": kind})
    assert response.status_code == 422, response.text


@pytest.fixture
async def topic(session_for, marker) -> AsyncIterator[str]:
    sess = await session_for("rw")
    sess.add(TopicConfig(topic=marker, weight=0.0, floor=0.0, ceiling=1.0, status="maintenance"))
    await sess.commit()
    yield marker
    await sess.rollback()
    await sess.execute(delete(TopicConfig).where(TopicConfig.topic == marker))
    await sess.commit()


@pytest.mark.parametrize("field", ["pinned", "status"])
async def test_null_for_a_topic_column_that_cannot_be_empty_is_a_422(
    client, session_for, topic, field
) -> None:
    for path in (f"/api/admin/topics/{topic}", f"/api/admin/topics/{topic}/preview"):
        method = "PATCH" if path.endswith(topic) else "POST"
        response = await client.request(method, path, json={field: None})
        assert response.status_code == 422, (path, response.text)
        assert field in response.json()["detail"]
    sess = await session_for("ro")
    row = await sess.get(TopicConfig, topic)
    assert (row.pinned, row.status) == (False, "maintenance"), "a refused edit changed the row"


@pytest.fixture
async def terms(session_for, marker) -> AsyncIterator[list[int]]:
    sess = await session_for("rw")
    made = [
        GazetteerTerm(
            canonical=f"{marker} Term",
            entity_type=kind,
            jurisdiction="XX",
            source="auto_acronym",
            occurrence_count=1,
        )
        for kind in ("concept", "agency")
    ]
    sess.add_all(made)
    await sess.commit()
    yield [t.term_id for t in made]
    await sess.rollback()
    await sess.execute(delete(GazetteerTerm).where(GazetteerTerm.canonical.like(f"{marker}%")))
    await sess.commit()


async def test_null_for_a_gazetteer_flag_is_a_422(client, terms) -> None:
    response = await client.patch(f"/api/admin/gazetteer/{terms[0]}", json={"ambiguous": None})
    assert response.status_code == 422, response.text


async def test_an_edit_that_collides_with_another_term_is_a_409(client, session_for, terms) -> None:
    response = await client.patch(
        f"/api/admin/gazetteer/{terms[1]}", json={"entity_type": "concept"}
    )
    assert response.status_code == 409, response.text
    assert str(terms[0]) in response.json()["detail"]
    sess = await session_for("ro")
    assert (await sess.get(GazetteerTerm, terms[1])).entity_type == "agency"


async def test_without_a_jurisdiction_the_same_edit_is_allowed(client, session_for, terms) -> None:
    """The constraint treats NULLs as distinct, so the check must too, or it refuses edits
    the database would take."""
    sess = await session_for("rw")
    for term_id in terms:
        (await sess.get(GazetteerTerm, term_id)).jurisdiction = None
    await sess.commit()
    response = await client.patch(
        f"/api/admin/gazetteer/{terms[1]}", json={"entity_type": "concept"}
    )
    assert response.status_code == 200, response.text


@pytest.fixture
async def view(session_for, marker) -> AsyncIterator[int]:
    sess = await session_for("rw")
    row = SavedView(name=marker, filters={})
    sess.add(row)
    await sess.commit()
    yield row.view_id
    await sess.rollback()
    await sess.execute(delete(SavedView).where(SavedView.name.like(f"{marker}%")))
    await sess.commit()


async def test_a_view_focused_on_no_node_is_a_404(client, session_for, marker, view) -> None:
    missing = 2**62
    created = await client.post(
        "/api/admin/views", json={"name": f"{marker}-b", "focus_entity_id": missing}
    )
    assert created.status_code == 404, created.text
    edited = await client.patch(f"/api/admin/views/{view}", json={"focus_entity_id": missing})
    assert edited.status_code == 404, edited.text
    sess = await session_for("ro")
    assert not await sess.scalar(select(SavedView).where(SavedView.name == f"{marker}-b"))


async def test_null_filters_are_refused_and_a_stored_null_still_lists(
    client, session_for, view
) -> None:
    response = await client.patch(f"/api/admin/views/{view}", json={"filters": None})
    assert response.status_code == 422, response.text

    # A JSON null that got in before the refusal existed: JSONB stores it past NOT NULL.
    sess = await session_for("rw")
    (await sess.get(SavedView, view)).filters = None
    await sess.commit()
    listed = await client.get("/api/explore/views")
    assert listed.status_code == 200, listed.text
    mine = [v for v in listed.json()["views"] if v["view_id"] == view]
    assert mine and mine[0]["filters"] == {}


def test_every_partial_edit_goes_through_changes_for() -> None:
    """A completeness probe: a new PATCH that reads `model_dump(exclude_unset=True)` itself
    skips the null refusal, and an explicit null becomes a 500 again."""
    offenders = []
    for path in ROUTES.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "model_dump"
                and any(
                    k.arg == "exclude_unset" and getattr(k.value, "value", False)
                    for k in node.keywords
                )
            ):
                offenders.append(f"{path.name}:{node.lineno}")
    assert not offenders, f"use deps.changes_for instead: {offenders}"


# -- the same input through the MCP tools ---------------------------------------------------


@pytest.fixture
async def mcp(monkeypatch):
    from api.mcp.server import build_mcp

    monkeypatch.setenv("MERIDIAN_MCP_ALLOW_ANONYMOUS", "true")
    yield build_mcp(version="test")
    # The engine is cached per loop; the next test runs on a new one.
    await dispose_engines()


@pytest.mark.parametrize(
    ("tool", "arguments", "says"),
    [
        ("get_source_metadata", {"source_id": TOO_BIG}, "range"),
        ("get_node", {"entity_id": 2**63}, "range"),
        ("list_new_since", {"mark": 2**63}, "range"),
        ("search_chunks", {"query": "a\u0000b"}, "NUL"),
        ("find_nodes", {"query": "\u0000"}, "NUL"),
        ("corpus_growth", {"topic": ["\u0000"]}, "NUL"),
        ("find_route", {"source": " ", "target": "x"}, "node id or a term"),
    ],
)
async def test_a_tool_refuses_what_the_database_cannot_hold(mcp, tool, arguments, says) -> None:
    from mcp.server.mcpserver.exceptions import ToolError

    with pytest.raises(ToolError) as refused:
        await mcp.call_tool(tool, arguments)
    assert type(refused.value) is ToolError, "an unexpected error, not a refusal"
    assert says in str(refused.value)


async def test_a_negative_limit_walks_one_passage_rather_than_failing(mcp) -> None:
    result = await mcp.call_tool("list_new_since", {"mark": 0, "limit": -1})
    assert not getattr(result, "is_error", False)


async def test_the_guard_keeps_every_tool_s_arguments(mcp) -> None:
    """The wrapper must not hide a tool's signature: a schema with no properties would make
    every argument an error, or worse, silently ignored."""
    declared = {
        tool.name: set(tool.input_schema.get("properties", {})) for tool in await mcp.list_tools()
    }
    for name, argument in [
        ("search_chunks", "query"),
        ("get_node", "entity_id"),
        ("find_route", "source"),
        ("whats_new", "since"),
        ("list_new_since", "mark"),
    ]:
        assert argument in declared[name], f"{name} lost {argument} behind the guard"
