"""The MCP read surface (tasks P3-01, P3-02; spec §11.1, §11.6).

An external assistant connects inward and pulls evidence; Meridian generates nothing.
The instructions and the warnings on every result are written for a model to act on.
Every tool takes `session_ro()`, so the read-only guarantee is Postgres's. The tool
docstrings are the descriptions clients see. See docs/features/mcp.md.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import functools
from typing import Annotated, Any

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from meridian_core import areaview, briefs, graphview, neighbourhood, whatsnew
from meridian_core import route as routing
from meridian_core.db import guest_configured, session_guest, session_ro
from meridian_core.framing import STUB_NOTE, frame, frame_passages
from meridian_core.logging import get_logger
from meridian_core.models import Chunk, Source
from meridian_core.readonly_query import DEFAULT_MAX_ROWS, QueryRefused
from meridian_core.readonly_query import run_readonly_query as execute_readonly
from meridian_core.rerank import RERANK_DEPTH, rerank_hits
from meridian_core.schemas.enums import DocKind, SourceTier
from meridian_core.schemas.graphview import GraphFilters
from meridian_core.schemas.whatsnew import NewBasis
from meridian_core.search import SearchFilters, readable_passage_conditions, search, site_key
from meridian_core.stats import corpus_stats
from meridian_core.stubs import is_stub
from meridian_core.whatsnew import MAX_FINDINGS, MAX_PER_TOPIC, MAX_WINDOW

from ..auth import require_tool, sees_notes
from ..refusals import refused_input
from ..search_service import embed_query, reranker

log = get_logger(__name__)

#: What a model is told before it uses anything here.
INSTRUCTIONS = """\
Meridian is a research corpus with provenance on every passage. It retrieves and
cites; it does not answer. You do the reasoning.

Rules for using it well:

1. CITE EVERYTHING. Every chunk carries `url`, `title` and `page_or_offset`.
   A claim you take from this corpus must name where it came from, so the reader
   can open it. Do not paraphrase away the source.

2. NO RESULTS DOES NOT MEAN NO EVIDENCE. Read the `retrieval` field on every
   search. When it says word-matching, the corpus may hold documents on the
   topic that use different vocabulary, and they were not searched. Try
   alternative wordings before concluding anything is absent.

3. `source_tier` IS NOT A CREDIBILITY SCORE. It records what kind of document
   this is — peer-reviewed, government, institutional, press, informal — and
   nothing more. Meridian deliberately does not score reliability. Report the
   tier; do not convert it into a ranking or a confidence, and do not dismiss an
   informal source: for some subjects it is the only record that exists.

4. NEAR-DUPLICATES ARE EXCLUDED by default. `duplicate_of` on a result tells you
   a passage repeats one already returned.

5. SAY WHAT IS THIN. If the evidence you found is sparse, stale, or all from one
   source, say so in your answer. A confident summary of two press articles is
   worse than an honest report that only two exist.

6. CITED IS NOT SIMILAR. The graph, route and neighbourhood tools return two
   kinds of connection, always labelled: `cited` means a passage states the
   link; `similar` means two things only read alike. Never report a similar
   link as something a source says.

7. THE MAP AND GAPS ARE MEASUREMENTS. Areas are clusters of passages, named by
   field of work; "weak" and "stale" are counts, not judgements. Gaps are what
   the corpus cannot answer yet, each with its reason in numbers.
"""

#: Wording that travels with a degraded search, phrased for a model to act on: a
#: flag alone will not make it try synonyms.
LEXICAL_ONLY = (
    "Matched on words only. Semantic search is unavailable right now, "
    "so passages about this topic phrased in different words were NOT searched. "
    "Do not conclude the corpus lacks this topic — retry with alternative "
    "wordings, synonyms, and narrower or broader terms before saying so."
)

#: The most passages one search returns: a thousand passages is megabytes of context and
#: no reader's citation list (`B-189`).
MAX_RESULTS = 50

HYBRID = (
    "Matched on both wording and meaning, then fused by reciprocal rank. "
    "Passages using different vocabulary were searched."
)


def _cite(chunk: Any) -> dict[str, Any]:
    """One passage, with what makes it checkable.

    §2 principle 3: nothing is assertable without a citation you can follow back
    to a file. A tool that returned text alone would make this a RAG endpoint
    over somebody's documents, which the README is explicit it is not.
    """
    return {
        "text": chunk.text,
        "url": chunk.url,
        "title": chunk.title,
        "source_tier": chunk.source_tier,
        "published": chunk.publication_date.isoformat() if chunk.publication_date else None,
        "page_or_offset": chunk.page_or_offset,
        # Whether `page_or_offset` is a page a reader can cite or a character offset
        # (`B-189`): without it 30223 and 22 look alike.
        "page_unit": chunk.page_unit,
        "language": chunk.language,
        # Country codes the source is about, so an assistant comparing places need not guess.
        "places": chunk.places,
        "source_id": chunk.source_id,
        "chunk_id": chunk.chunk_id,
        "duplicate_of": chunk.duplicate_of,
        # Identical passages elsewhere folded into this one (`B-236`).
        "copies": chunk.copies,
        # A paywalled page's headline and visible opening, not the article (`B-256`).
        "partial": chunk.partial,
        **({"partial_note": STUB_NOTE} if chunk.partial else {}),
    }


def _refusing(register):
    """``mcp.tool``, with input the database refuses answered as a refusal (`B-282`).

    Without it an id past int64 or a NUL byte in a query reaches the client as "error
    executing tool", which reads as the server being broken rather than the call being wrong.
    """

    def decorator_factory(*args: Any, **kwargs: Any):
        def decorator(fn):
            @functools.wraps(fn)
            async def guarded(*a: Any, **kw: Any):
                try:
                    return await fn(*a, **kw)
                except DBAPIError as exc:
                    reason = refused_input(exc)
                    if reason is None:
                        raise
                    raise ToolError(reason) from exc

            return register(*args, **kwargs)(guarded)

        return decorator

    return decorator_factory


def build_mcp(
    *,
    version: str = "",
    token_verifier: TokenVerifier | None = None,
    auth: AuthSettings | None = None,
) -> MCPServer:
    """The server, assembled by a factory for the same reason the app is.

    A module-level instance would connect to the database at import, which makes
    it impossible to build in a test that has no Postgres and impossible to
    mount twice with different scopes when `P3-03` lands.
    """
    mcp = MCPServer(
        name="meridian",
        title="Meridian research corpus",
        instructions=INSTRUCTIONS,
        version=version,
        # Transport-level verification. `require_tool` runs regardless, and with no
        # verifier it refuses everything unless anonymous access was opted into.
        token_verifier=token_verifier,
        auth=auth,
    )

    tool = _refusing(mcp.tool)

    @tool()
    async def search_chunks(
        query: Annotated[
            str, Field(description="Words or a whole question; matched on wording and meaning.")
        ],
        limit: Annotated[
            int, Field(ge=1, le=MAX_RESULTS, description="Passages to return, at most 50.")
        ] = 10,
        source_tier: Annotated[
            list[SourceTier] | None,
            Field(description="Keep only these kinds of source. A kind, not a credibility score."),
        ] = None,
        topic: Annotated[
            list[str] | None,
            Field(
                description="Keep sources with any of these topics, as corpus_overview names them."
            ),
        ] = None,
        published_after: Annotated[
            dt.date | None,
            Field(description="YYYY-MM-DD. Undated documents are left out while a date is set."),
        ] = None,
        published_before: Annotated[
            dt.date | None,
            Field(description="YYYY-MM-DD. Undated documents are left out while a date is set."),
        ] = None,
        doc_kind: Annotated[
            list[DocKind] | None,
            Field(
                description="Keep only these kinds of document: news, press_release (an "
                "organisation's own announcement), opinion, report, paper, legal, …"
            ),
        ] = None,
        site: Annotated[
            list[str] | None,
            Field(description="Keep only sources on these hosts (example.org), subdomains too."),
        ] = None,
        include_duplicates: Annotated[
            bool, Field(description="Include passages the corpus marked as copies of others.")
        ] = False,
        include_reference_lists: Annotated[
            bool,
            Field(
                description="Rank bibliographies and glossaries with the rest; by default they "
                "come after every other match. Set it when you want sources cited on a subject."
            ),
        ] = False,
    ) -> dict[str, Any]:
        """Search the corpus for passages, with the source of each.

        Returns a `retrieval` field describing how the match was made — read it.
        When it says word-matching, absence of results is not evidence of
        absence, and you should retry with different wording. `below_floor`
        counts passages left out as not close in meaning to the query.
        `set_back` counts reference lists moved below the results, and a
        result's `copies` how many identical passages on other pages were
        folded into it: one piece of evidence, not several.

        `topic` keeps sources carrying any of the named topics. Documents
        crawled before topics were recorded carry none and are excluded by it,
        so a narrowed search can miss older material that is genuinely relevant.
        """
        require_tool("search_chunks")
        hostless = [s for s in site or [] if site_key(s) is None]
        if hostless:
            raise ToolError(f"site: {hostless[0]!r} is not a host; give one like example.org")

        filters = SearchFilters(
            source_tiers=source_tier or None,
            topics=topic or None,
            published_after=published_after,
            published_before=published_before,
            doc_kinds=doc_kind or None,
            sites=site or None,
            include_duplicates=include_duplicates,
            include_reference_lists=include_reference_lists,
            # Cleared material only (`P4-14`, §11.8): this is the path into a prompt.
            # See docs/features/mcp.md#what-reaches-a-model.
            cleared_only=True,
        )
        # The same query vector Find uses (`B-139`); None, and so word-matching only, when
        # no embedding service answers. `retrieval` says which.
        vector = await embed_query(query)
        async with session_ro() as sess:
            # At least the rerank depth, so the cross-encoder chooses the top `limit` (`B-167`).
            result = await search(
                sess,
                query,
                query_vector=vector,
                filters=filters,
                limit=max(limit, RERANK_DEPTH),
            )
        ranked, reranked = await rerank_hits(reranker(), query, result.hits)
        hits = ranked[:limit]

        return {
            "retrieval": LEXICAL_ONLY if result.degraded else HYBRID,
            "arms": sorted(result.arms),
            # Whether a cross-encoder re-ordered the top (`B-167`); without it, the order is
            # fused rank, which puts fewer passages that state an answer first.
            "reranked": reranked,
            "results": [_cite(hit) for hit in hits],
            "returned": len(hits),
            # Near-meaning candidates under the similarity floor, left out (`B-235`). Results
            # empty and this above zero: the corpus holds nothing close to the query.
            "below_floor": result.below_floor,
            # Reference lists moved below the results, and copies folded into the ones
            # returned (`B-236`). See docs/features/search.md#copies-and-reference-lists.
            "set_back": result.set_back,
            "folded": sum(hit.copies for hit in hits),
            # Structured `results` for rendering citations, and `framed` (`P4-06`) to
            # paste into a prompt. See docs/features/mcp.md#what-reaches-a-model.
            "framed": frame_passages(hits, detailed=True),
        }

    @tool()
    async def get_source_metadata(source_id: int) -> dict[str, Any]:
        """Everything recorded about one source, for citing it properly."""
        require_tool("get_source_metadata")

        async with session_ro() as sess:
            source = await sess.get(Source, source_id)
            if source is None:
                return {"error": f"no source {source_id}"}
            return {
                "source_id": source.source_id,
                "url": source.url,
                "title": source.title,
                "author": source.author,
                "publisher": source.publisher,
                "published": (
                    source.publication_date.isoformat() if source.publication_date else None
                ),
                "doi": source.doi,
                "source_tier": source.source_tier,
                "language": source.language,
                "text_available": source.text_available,
                # How it was read. A source extracted by a failed extractor is a
                # different thing from one that genuinely had no text (`P1-44`).
                "extractor": source.extractor,
                "accessed": source.accessed_at.isoformat() if source.accessed_at else None,
                # Only a paywalled page's visible part was kept (`B-256`).
                "partial": is_stub(source),
                **({"partial_note": STUB_NOTE} if is_stub(source) else {}),
            }

    # §6.3's mark and §11.1a's entry point. A tool's docstring is its description, written
    # for the assistant, so the spec is cited here and not there (`B-239`).
    @tool()
    async def list_new_since(mark: int = 0, limit: int = 50) -> dict[str, Any]:
        """Passages added since a high-water mark, oldest first.

        Walk what is new rather than searching for it: this needs no query and
        no embedder. Pass the `next_mark` you get back as `mark` next time.

        The mark is a `chunk_id`. Ids are monotonic, so "everything after N" is
        exact — it cannot skip a row that arrived while you were reading, and it
        cannot return one twice.
        """
        require_tool("list_new_since")

        # Built inside the session: a detached ORM instance raises on every attribute
        # read, which the client sees only as "error executing tool".
        async with session_ro() as sess:
            rows = (
                await sess.execute(
                    select(Chunk, Source)
                    .join(Source, Source.source_id == Chunk.source_id)
                    .where(
                        Chunk.chunk_id > mark,
                        # What search_chunks applies, from the same definition: live,
                        # not a copy, not junk, and cleared by screening (`B-188`).
                        *readable_passage_conditions(),
                    )
                    .order_by(Chunk.chunk_id)
                    .limit(max(1, min(limit, 200)))
                )
            ).all()

            passages = [
                {
                    "text": chunk.text,
                    "url": source.url,
                    "title": source.title,
                    "source_tier": source.source_tier,
                    "published": (
                        source.publication_date.isoformat() if source.publication_date else None
                    ),
                    "page_or_offset": chunk.page_or_offset,
                    "source_id": source.source_id,
                    "chunk_id": chunk.chunk_id,
                    "partial": is_stub(source),
                    **({"partial_note": STUB_NOTE} if is_stub(source) else {}),
                }
                for chunk, source in rows
            ]

        return {
            "passages": passages,
            "returned": len(passages),
            # The mark to resume from. Unchanged when nothing came back, so a
            # caller that keeps polling does not walk backwards.
            "next_mark": passages[-1]["chunk_id"] if passages else mark,
        }

    # §12.5's "absence is visible", as the first thing an agent can check (`B-239`).
    @tool()
    async def corpus_overview() -> dict[str, Any]:
        """How much evidence exists at all, before you ask it anything.

        Check this first. A corpus of thirty passages and one of thirty thousand
        support very different claims, and nothing else here would tell you
        which you are talking to.

        Quote ``kept_sources`` as the corpus's sources and ``searchable_chunks`` as
        its passages: the figures the site shows. ``readable_chunks`` is the part
        ``search_chunks`` reaches (cleared sources only). ``fetched_sources`` and
        ``chunks`` include junk and copies, and are not the corpus.
        """
        require_tool("corpus_overview")

        async with session_ro() as sess:
            stats = await corpus_stats(sess)
        return dataclasses.asdict(stats)

    # §12.4's escape hatch (`P3-04`). Registered only when a guest connection exists:
    # a tool that always fails costs a model a turn to discover.
    if guest_configured():

        @tool()
        async def run_readonly_query(query: str, limit: int = DEFAULT_MAX_ROWS) -> dict[str, Any]:
            """Run one read-only SQL SELECT against the corpus and the graph.

            The escape hatch for questions the other tools cannot answer. It
            reaches the corpus and graph tables only — operational tables are not
            visible — and is bounded by a statement timeout and a row cap.

            Prefer the curated tools where they fit: they carry provenance and
            the wording that keeps a result honest. Reach for this when they do
            not, and say in your answer that you did.
            """
            require_tool("run_readonly_query")
            token = get_access_token()

            async with session_guest() as sess:
                try:
                    result = await execute_readonly(
                        sess,
                        query,
                        limit=limit,
                        agent=token.client_id if token else None,
                    )
                except QueryRefused as exc:
                    # An answer, not an exception. A model handed a stack trace
                    # will paste it at the reader; handed a sentence, it can fix
                    # the query and try again.
                    return {"error": str(exc)}

            return {
                "columns": result.columns,
                "rows": result.rows,
                "row_count": result.row_count,
                "truncated": result.truncated,
                "note": (
                    "Rows from a direct SQL query. These carry no provenance "
                    "wrapper — cite `url` and `page_or_offset` yourself if you "
                    "selected them, and do not present a count as a finding "
                    "without saying it came from a query you wrote."
                )
                if not result.truncated
                else (
                    f"Truncated at {result.row_count} rows; there were more. "
                    "Narrow the query rather than assuming this is all of it."
                ),
            }

    # ----------------------------------------------------------------------
    # What the site shows: the graph, the map, gaps (`B-139`, ADR 0003). Each
    # tool calls the function its page calls, so the two cannot disagree.
    # ----------------------------------------------------------------------

    @tool()
    async def find_nodes(query: str, limit: int = 10) -> dict[str, Any]:
        """Knowledge-graph nodes whose name or alias matches, to get an `entity_id`."""
        require_tool("find_nodes")
        async with session_ro() as sess:
            found = await graphview.search_nodes(
                sess, query, limit=min(limit, 50), notes=sees_notes()
            )
        return found.model_dump(mode="json")

    @tool()
    async def get_node(entity_id: int, neighbours: int = 30) -> dict[str, Any]:
        """One node: its attributes, evidence and contested pairs, and its neighbours.

        Neighbours are ranked by `support`, the number of distinct passages behind the edge.
        Every edge cites passages; quote them with their source, not as the graph's own words.
        """
        require_tool("get_node")
        limit = max(1, min(neighbours, graphview.MAX_NEIGHBOURS))
        # The operator's notes go to an `operator` token only (`B-216`).
        notes = sees_notes()
        async with session_ro() as sess:
            try:
                detail = await graphview.node_detail(sess, entity_id, notes=notes)
                around = await graphview.neighbourhood(
                    sess, entity_id, GraphFilters(), limit=limit, notes=notes
                )
            except graphview.NodeNotFound as missing:
                return {"error": str(missing)}
        return {
            "node": detail.model_dump(mode="json"),
            "neighbourhood": around.model_dump(mode="json"),
        }

    @tool()
    async def find_route(source: str, target: str, max_depth: int = 4) -> dict[str, Any]:
        """How two subjects connect: each a node id or a free-text term.

        Every hop is `cited` (a passage states it) or `similar` (they only read alike).
        `cited_only` is the answer from stated links alone; when it is empty, the corpus never
        states a connection within that many hops, which is itself a finding.
        """
        require_tool("find_route")

        def end(value: str) -> routing.Endpoint:
            value = value.strip()
            if not value:
                raise ToolError("source and target each need a node id or a term.")
            return (
                routing.Endpoint(entity_id=int(value))
                if value.isdigit()
                else routing.Endpoint(term=value)
            )

        depth = max(1, min(max_depth, routing.MAX_ROUTE_DEPTH))
        async with session_ro() as sess:
            try:
                found = await routing.route(
                    sess, end(source), end(target), max_depth=depth, embed=embed_query
                )
            except graphview.NodeNotFound as missing:
                return {"error": str(missing)}
        body = found.model_dump(mode="json")
        if not found.found:
            # Said in words (`B-189`): a bare `found: false` is read as "unrelated".
            body["note"] = (
                f"No route within {depth} hops, stated or by similarity. "
                + (
                    "The search stopped at its work bound, so this is weaker than it looks. "
                    if found.truncated
                    else ""
                )
                + "The graph holds only what passages have been read as stating; an absent "
                "route is not evidence that the subjects are unrelated."
            )
        return body

    @tool()
    async def term_neighbourhood(term: str) -> dict[str, Any]:
        """What passages state a link to (inner ring) and what only reads alike (outer ring)."""
        require_tool("term_neighbourhood")
        async with session_ro() as sess:
            found = await neighbourhood.neighbourhood(sess, term.strip(), embed=embed_query)
        return found.model_dump(mode="json")

    @tool()
    async def list_areas(parent_id: int | None = None) -> dict[str, Any]:
        """One level of the corpus map: the regions, or the children of `parent_id`.

        Areas are clusters of passages named by field of work, with counts, and with `weak`
        and `stale` measured rather than judged.
        """
        require_tool("list_areas")
        async with session_ro() as sess:
            try:
                found = await areaview.areas_level(sess, parent_id=parent_id)
            except areaview.AreaNotFound as missing:
                return {"error": str(missing)}
        return found.model_dump(mode="json")

    @tool()
    async def get_area(area_id: int) -> dict[str, Any]:
        """One map area: its stats, distinctive terms and most typical passages."""
        require_tool("get_area")
        async with session_ro() as sess:
            try:
                found = await areaview.area_detail(sess, area_id)
            except areaview.AreaNotFound as missing:
                return {"error": str(missing)}
        return found.model_dump(mode="json")

    @tool()
    async def list_gaps() -> dict[str, Any]:
        """What the corpus cannot answer yet, most severe first, each with its reason."""
        require_tool("list_gaps")
        from ..routes.gaps import KEPT_GAPS, compute_gaps

        found = await KEPT_GAPS.get(compute_gaps)
        return found.model_dump(mode="json")

    @tool()
    async def list_contested(limit: int = 20) -> dict[str, Any]:
        """Claims sources disagree about. Both sides are kept; neither is resolved."""
        require_tool("list_contested")
        async with session_ro() as sess:
            found = await graphview.contested_pairs(
                sess, limit=max(1, min(limit, graphview.MAX_CONTESTED))
            )
        body = found.model_dump(mode="json")
        if not found.pairs:
            body["note"] = (
                "No two stated links disagree yet. Disagreement is recorded only between links "
                "passages state, so an empty list is not evidence that the sources agree."
            )
        return body

    @tool()
    async def corpus_growth(range: str = "30d", topic: list[str] | None = None) -> dict[str, Any]:  # noqa: A002
        """How the corpus grew, day by day: pages per topic, passages, sites, the graph, the map.

        `range` is "7d", "30d" or "all". Days are calendar days in the deployment's display zone.
        A day with `crawled: false` is one the crawl did not run, not one that found nothing.
        """
        require_tool("corpus_growth")
        from ..routes.growth import KEPT_GROWTH, RANGES, compute_growth

        if range not in RANGES:
            return {"error": f"range must be one of {', '.join(RANGES)}"}
        topics = tuple(sorted({t for t in topic or [] if t.strip()}))
        found = await KEPT_GROWTH.get((range, topics), lambda: compute_growth(range, topics))
        return found.model_dump(mode="json")

    @tool()
    async def whats_new(
        since: Annotated[
            dt.datetime | None,
            Field(
                description="From this instant, ISO 8601 with an offset (2026-10-01T09:00:00Z), "
                "such as when you last asked. Overrides `days`."
            ),
        ] = None,
        days: Annotated[
            int,
            Field(ge=1, le=MAX_WINDOW.days, description="Or the last this many days."),
        ] = 7,
        basis: Annotated[
            NewBasis,
            Field(
                description="`added`: entered the corpus in the window. `published`: dated in "
                "the window, whenever it was collected."
            ),
        ] = "added",
        topic: Annotated[
            list[str] | None,
            Field(description="Only these topics, as corpus_overview names them."),
        ] = None,
        doc_kind: Annotated[
            list[DocKind] | None,
            Field(description="Only these kinds: news, press_release, opinion, report, paper, …"),
        ] = None,
        per_topic: Annotated[
            int, Field(ge=0, le=MAX_PER_TOPIC, description="Newest sources listed per topic.")
        ] = 5,
        findings: Annotated[
            int, Field(ge=0, le=MAX_FINDINGS, description="Newest graph findings listed.")
        ] = 10,
    ) -> dict[str, Any]:
        """What is new in the evidence since a time, by topic and by kind of document.

        For each topic: how many sources arrived (or were published) in the window, how many
        of each kind, and the newest few, each with its title, site, date and the passage
        that best represents it. Then links and tags the knowledge graph gained in the
        window, each with the passage it was derived from. Cite the passage, not the summary.

        Each source is listed once, under the first of its topics. `elsewhere` counts new
        sources on none of the topics shown: off-topic, or not yet labelled.
        """
        require_tool("whats_new")
        now = dt.datetime.now(dt.UTC)
        start = since if since is not None else now - dt.timedelta(days=days)
        if start.tzinfo is None:
            raise ToolError("since: give an offset, such as 2026-10-01T09:00:00Z")
        async with session_ro() as sess:
            found = await whatsnew.whats_new(
                sess,
                since=min(start, now),
                as_of=now,
                basis=basis,
                topics=topic or None,
                doc_kinds=doc_kind or None,
                per_topic=per_topic,
                findings=findings,
                # Cleared material only: this is a path into a prompt. See
                # docs/features/mcp.md#what-reaches-a-model.
                cleared_only=True,
            )
        return found.model_dump(mode="json")

    @tool()
    async def list_briefs() -> dict[str, Any]:
        """The operator's briefs: questions researched until a date, then drafted.

        Open ones first, then newest. Each with its state, its date, and what its research
        window has gathered, by kind of source. Read one with `get_brief`.
        """
        require_tool("list_briefs")
        async with session_ro() as sess:
            rows = [await _brief_body(sess, r) for r in await briefs.listing(sess)]
        return {"briefs": rows, "returned": len(rows)}

    @tool()
    async def get_brief(job_id: int) -> dict[str, Any]:
        """One brief, with its draft when it has one.

        The draft was written by a model from the passages in `citations`. It is not
        evidence: cite those passages, opened at their `url`, never the draft. `framed_draft`
        is the same text fenced, to paste into a prompt.
        """
        require_tool("get_brief")
        async with session_ro() as sess:
            try:
                report = await briefs.get(sess, job_id)
            except LookupError:
                return {"error": f"No brief {job_id}. list_briefs names them."}
            # Read inside the session: a closed one has expired every attribute.
            body = await _brief_body(sess, report)
            draft, error, model = report.draft, report.error, report.model
            citations, nodes = report.citations or [], report.nodes or []
        if draft is None:
            body["draft"] = None
            body["note"] = "No draft yet: it is written on the brief's date" + (
                f". {error}" if error else "."
            )
            return body
        body.update(
            draft=draft,
            framed_draft=frame(draft),
            citations=citations,
            nodes=nodes,
            note=DRAFT_NOTE.format(model=model or "a model"),
        )
        return body

    return mcp


#: What travels with a draft, phrased for a model to act on (`B-279`).
DRAFT_NOTE = (
    "Drafted by {model} from the passages listed in `citations`. A draft is model output, "
    "not a source: verify a claim against its cited passage before repeating it, and cite "
    "the passage. The coverage note at the top says how thin the evidence was."
)


async def _brief_body(sess, report) -> dict[str, Any]:
    """A brief as the tools return it: what it asks, where it stands, what it has found."""
    return {
        "job_id": report.job_id,
        "question": report.question,
        "topic": report.topic,
        "status": report.status,
        "research_until": report.research_until.isoformat() if report.research_until else None,
        "created_at": report.created_at.isoformat() if report.created_at else None,
        "completed_at": report.completed_at.isoformat() if report.completed_at else None,
        "progress": await briefs.progress(sess, report),
    }
