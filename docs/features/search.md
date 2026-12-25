# Search

Find is hybrid search over every live passage: a lexical arm (Postgres full-text) and a
vector arm (pgvector, using the same model the corpus was embedded with), fused by
reciprocal rank. Filters (topic, place, source tier, language, publication date) apply inside
both arms. Every hit
carries its source, its age, and the rank each arm gave it. A search that could run only one
arm says so, and vector neighbours under a similarity floor are set aside and counted rather
than offered as matches. Reference lists come after every other match, and a passage whose
words another page already gave is folded into it; both are counted.

- **Code:** `packages/meridian_core/meridian_core/search.py`, `copies.py`, `answer.py`,
  `watch.py`, `stats.py`, `ageing.py`; `services/api/api/search_service.py`,
  `routes/explore.py`
- **Tasks:** `P2-06`, `P2-07`, `P2-17`, `P2-20`, `B-65`, `P6-43`, `B-152`, `B-168`, `B-173`,
  `B-174`, `B-175`, `B-178`, `B-190`, `B-194`, `B-206`, `B-235`, `B-236`

## How it works

```
query ──► lexical arm: websearch_to_tsquery over chunks.search_vector
            RUM index: best LEXICAL_POOL (1000) by match, re-ordered by ts_rank_cd
      ──► vector arm: query embedded by the embedding service, HNSW nearest neighbours
            over the half-precision index (vectorindex.indexed_distance);
            neighbours under the similarity floor (0.55) set aside and counted
      ──► the same filter predicate inside both (search._conditions)
      ──► reciprocal rank fusion (k = 60)
      ──► reference lists set back after the rest, copies folded into the first copy
            (copies.py), both counted; then the per-source cap, if asked for
      ──► ageing decay per source tier
      ──► one page of hits, each with source, ranks per arm, age and decay factor
```

**The answer page** (`/api/explore/answer`) arranges the candidate pool of one search, one
item per source (its best passage, plus how many passages matched). A question about places
is grouped by country, with coverage stated per place as a count; a question about no place
is one list (`B-241`). Hits with no place are split into "examined, about no place" and "not
examined". No model writes anything on this page.

**Watched questions** (`P6-43`). A saved view counts what has arrived since it was last opened
that matches its own words and every filter it stores, using the lexical arm only, so the count
is cheap for every view at once.

**Corpus counts** (`/api/explore/stats`): documents, nodes, edges and contested pairs, counted
exactly rather than estimated.

## Design choices

- **Filters inside both arms, never after.** Filtering after the top 50 returns an
  unfiltered search with holes in it, which looks like a thin corpus rather than a bug.
  `_conditions` is the one place the predicate is expressed.
- **Rank fusion, not score fusion.** The arms' scores are on unrelated scales that change as
  the corpus grows; only their orderings are comparable.
- **A missing arm is reported.** With no embedding service configured, or with one that is
  down, search is lexical-only and the response has `degraded: true` with a reason, so a
  reader does not mistake half a search for a thin corpus.
- **Duplicates are excluded by default and counted anyway.** Each hit carries
  `duplicate_of`, so a surface can explain why something is missing.
- **Paging stops at the candidate pool.** A page past the pool is refused, rather than
  returned empty as if it were the end of the results.
- **RUM for the lexical arm** (`B-65`). It returns the best matches directly from the index,
  2–3× faster on broad words, with rankings unchanged or within a row.
- **The query vector is the caller's to supply.** `meridian_core` is imported by the API and
  the orchestrator, and neither should acquire a multi-gigabyte model dependency because a
  search function wanted one. Omitting it is lexical-only, and `SearchResult.degraded` says so.
- **Every hit carries its provenance**, not a source id to look up: a surface that returns
  text and leaves the caller to find where it came from is a RAG endpoint, and nothing is
  assertable without a citation that leads back to a file (§2, principle 3). The source's
  topic labels and the passage's own ride along too, so a reader can see why a hit is in a
  filtered set rather than trust the filter.
- **Ties break on chunk id**, so a repeated search returns the same order. Ties are common in
  a small corpus, and a result set that reshuffles between identical queries looks like one
  that changed.

### Filters

`SearchFilters` is a fixed set of fields, not a free-form mapping: they become SQL predicates,
and what is safe to filter on is the module's decision, not each caller's.

- **Topics and places match by overlap** (`P2-14`, `P2-23`). A source carries every topic and
  place it belongs to, so naming two means "either", which is what a reader narrowing a search
  expects; an AND across topics would return almost nothing, since a document rarely sits
  squarely in two. Where two topics meet is asked for explicitly: `topic_match=all`
  (`topics_all`, `B-72`) keeps only sources carrying every named topic. The SQL is `&&` (array overlap): `= ANY` is the other way round and `IN`
  does not apply to an array column, and both are easy to reach for. Naming a country finds its
  cities' sources too, because a city is only ever tagged beside its country.
- **NULL labels are excluded by a filter, not by its absence.** A source whose `topic_labels`
  (or `places`) is NULL has not been examined, so it cannot be claimed for a topic or place;
  claiming it would assert something no pass has established. With no filter it is included.
- **A passage matches on its own labels too** (`P2-24`). A topic filter keeps a chunk when its
  source carries the topic *or* the chunk does, so a chapter about one topic inside a document
  about another is found. The hit says which matched (`passage_topics`: None when no pass has
  examined the passage, `[]` when one has and found none). Every chunk of a source labelled
  with the topic still matches; a passage need not be about the topic when its document is.
  The passage test is an `EXISTS` by primary key: one index probe per candidate, no join that
  could multiply rows.
- **Screened-only is off by default and on for anything feeding a model** (`P4-14`, §2.5).
  `MODEL_READS` is that filter set for Ask and brief drafting; tests probe every trust state
  that is not readable against Ask, drafting and synthesis's pull (`B-280`). The
  operator reading their own corpus should see quarantined material, since that is how a false
  positive is noticed; the MCP surface sets it, because what §11.8 protects is the path from a
  fetched page into a prompt. It means "only cleared", not "not quarantined": an `unscreened`
  page has not been examined, and admitting it would make screening optional in exactly the
  case it exists for.
- **Kind and site** (`B-254`). `doc_kinds` keeps sources of the named kinds
  ([document kinds](extraction.md#document-kinds): news, press releases, opinion, …); a source
  never classified is excluded, as unexamined labels are. `sites` keeps sources served from a
  host or any subdomain of it, so `example.org` keeps `news.example.org` but not
  `notexample.org`, and a subdomain never widens to its parent. The host is parsed from
  `sources.url` in SQL by `chunks.host_of` (`www.` and the port dropped, as
  `boilerplate.host_key` does); the suffix match escapes LIKE's wildcards, so a `_` in a site
  is a character, not "any letter". `search.site_key` reads what a reader types or pastes
  (`https://WWW.Example.org/a` is `example.org`); the routes answer 422 for a value with no host
  rather than match nothing, and a saved view refuses an unknown kind or a hostless site.
  `/api/explore/sites` lists sites by how many sources they hold, narrowed by kind and by part
  of a name, for the rail. No index serves the host expression: the predicate narrows a
  search's candidates, and the list's full grouping costs a scan of `sources` that measured
  fine on the local corpus; an expression index is the remedy if it stops being.
- **Superseded passages are never searchable**, and no caller can turn that off (`P1-32`).
  They are text a page used to carry; retrieving one would quote a document as saying
  something it no longer says, with a citation that opens a page without the passage.

### Lexical ranking

`ts_rank_cd` rather than `ts_rank`: cover density counts how close the matched terms are to
each other, which is most of what separates a passage about the subject from one that
mentions every term once.

Ranking is two steps (`B-65`). The RUM index hands back the best `LEXICAL_POOL` matches by its
own distance, reading the index only, and `ts_rank_cd` orders just those. Ranking every match
with `ts_rank_cd` read each one's vector from the heap, which a common word made a few hundred
milliseconds. RUM's distance ignores how close the terms sit, so the pool must be deep enough
that cover density's best are in it: measured on a real corpus, at the chosen depth the
reranked top 50 matched the one-step ranking, or was within one or two rows for common
two-word questions; at a fifth of the depth, under half survived for some. The pool costs a
few tens of milliseconds. When a query matches fewer passages than the pool, the result is
exactly the one-step ranking.

<a id="questions"></a>**A whole question finds nothing lexically, and that is left alone.**
`websearch_to_tsquery` ANDs every word, so a question asked as a sentence (the Ask panel, an
assistant over MCP, the held-out set) usually matches no passage: on 2026-10-08, about half of
the held-out questions had no lexical hit in their top ten, and search was the vector arm alone.
An OR fallback was measured and rejected: the strict matches first, then passages matching
*any* of the words, ranked by `ts_rank_cd`, whenever the strict query fell short of the
candidate depth. On 18 questions written for the test (not the held-out set), it changed five
to eight of each top ten, and of the passages only one variant returned, about four in five
were relevant without the fallback against two in five with it. Without inverse document
frequency, "any of the words" ranks passages that repeat the question's common words, and
fusion gives them the vector arm's weight; one question's list filled with six passages from
one report. It also cost about 300 ms. A relaxation worth trying would weight words by rarity,
which Postgres full-text search does not keep; measure it the same way before shipping it.

### Reranking

**Built** (`B-167`): the embedding service answers `/rerank` when `MERIDIAN_RERANK_MODEL` names a
cross-encoder, and `meridian_core.rerank` re-orders the top 30 fused hits by it
(`RERANK_DEPTH`); the rest keep the fused order after them.

- **Ask** and **MCP `search_chunks`** rerank whenever the service can: nobody watches their
  spinner, and their few passages are the ones that most need to state the answer. MCP says
  `reranked` in its result.
- **Find** (`/api/explore/search`) and the **answer view** (`/answer`) rerank only when asked
  (`rerank=true`), since it costs seconds; the response says `reranked`. Every page of a
  reranked search fetches at least 30, so page two continues page one's order.
- **Off, down or slow is not an error.** No reranker configured (the service answers 404), the
  service failing, or taking longer than `MERIDIAN_RERANK_TIMEOUT_S`: the fused order is
  kept, `reranked` is false, and a failure is logged as an outage.
- Scores are only an order; nothing stores or shows them.

The measurements that led here:

A cross-encoder reads the question and each passage together, rather than comparing two
vectors made apart, and is the usual next step in result quality. Measured on 2026-10-08 on the
same 18 test questions as [the OR fallback](#questions), reranking the fused top 30 (`B-167`):

- `BAAI/bge-reranker-v2-m3` (568M parameters, multilingual, bge-m3's companion) changed four
  or five of each top ten. Read side by side, the passages it brought in more often stated the
  answer: a pilot's usage and its cost per user, a policy's measured effect, the factors a
  study's participants named, against overviews and title-only passages it dropped.
  It rarely made a list worse. On this machine's CPU, sharing it with the crawl, it took 20 to
  35 seconds a question.
- Smaller cross-encoders (MiniLM L6 and L12, `bge-reranker-base`) took 1.3 to 10 seconds and
  agreed with the large model's top ten barely more than the fused order did (about 6 of 10,
  against 5.6): their speed did not come with its gain.

So reranking was worth building where a GPU serves the embedder (`B-131`), where the large
model should take well under a second for 30 passages; the grading below showed it worth
building for the surfaces nobody waits on even without one.

**Graded, 2026-10-11.** 24 new questions (six in Japanese, Korean, Chinese, Spanish or German,
none from the held-out set), the fused top 50 each, re-ordered by four models; the union of
every method's top ten (557 passages) graded 0–2 blind by model judges that did not know which
method chose a passage. The scripts and grades are in `meridian-calibration/rerank`.

| Top ten from | nDCG@10 | answers in top 5 | graded 0 in top 10 |
|---|---|---|---|
| fused order (today) | 0.58 | 42% | 2.4 |
| bge-m3 cosine alone | 0.60 | 41% | 2.3 |
| Qwen3-Embedding-0.6B cosine | 0.63 | 43% | 1.7 |
| `bge-reranker-v2-m3` | 0.78 | 62% | 1.0 |
| Qwen3-Reranker-0.6B | 0.81 | 63% | 1.4 |
| both rerankers, rank-fused | 0.82 | 61% | |

- **Reranking is the gain**: either reranker improved 22 of 24 questions and made one worse,
  in every language tried. Reranking only the top 30 kept 8 of the top ten (nDCG at least 0.75
  for `bge-reranker-v2-m3`); the top 20, less.
- **Another embedder is not**: a newer LLM-based embedder re-ordering the same pool beat
  bge-m3 on 12 questions and lost on 10. This compares ordering within a pool bge-m3 helped
  pick, not retrieval over the whole corpus, but nothing here pays for re-embedding 1.5M
  passages.
- **Cost on this machine**, with a crawl job loading every core: `bge-reranker-v2-m3` took
  about 5 s for 30 passages on the integrated Radeon 890M (ROCm, PyTorch 2.9, float16) and
  14 s on the CPU; Qwen3-Reranker-0.6B about three times as long. Cutting passages to 512
  tokens saved almost nothing: most are shorter. A discrete GPU remains the condition for
  interactive use; on this hardware reranking suits answers that are not waited on (the Ask
  panel's passages, MCP) better than Find.

### Vector arm depth

`hnsw.ef_search` is set per query as a multiple of the candidates asked for. **pgvector's
default of 40 is a ceiling on rows returned, not a quality knob**: an index scan yields at most
`ef_search` tuples, so a `LIMIT 100` returned 40 or fewer however large the corpus (measured at
33). The lexical arm meanwhile returned its full hundred, so fusion under-weighted the vector
side, and a recall benchmark at k=100 was capped at 40% by arithmetic. The multiple is two
because a filtered query spends candidates on rows the filter discards: the index cannot see
`_conditions()`, so `ef_search` has to cover the misses as well as the hits.

**Doubling was not enough** (`B-152`). Measured on a live corpus, the
arm returned on average 43 of 100 with an official-source filter, 27 with a peer-reviewed one,
and about one with a single topic: a topic-filtered Find was running on words alone without
saying so. The arm now also scans on past what its filters remove; see
[filtered scans](embedding.md#filtered-scans) for the numbers. `ef_search` stays as it is, as
the size of each batch the scan takes.

It is set with `set_config(..., is_local => true)` rather than `SET LOCAL`, because `SET` takes
no bind parameters; local, so it lasts the transaction and cannot leak to the next caller on a
pooled connection.

The filter sits inside the vector statement rather than being applied to its output, which is
the whole of §12.5's "filters before vector search". Postgres may use a filtered index scan or
a sequential scan depending on selectivity; it will not hand back a top-k drawn from the
unfiltered corpus.

### Fragments

Passages shorter than 40 characters (`VECTOR_MIN_CHARS`) are left out of the vector arm
(`B-190`). The chunker merges a short piece into its neighbour, but only within a stretch of
text: where page furniture was cut out (`B-43`), a page number ("iii") or a lone table cell
("$176,000") is stranded and kept as its own passage, because merging across the cut would make
the passage something other than a slice of the text. On 2026-10-10 a few percent of live
passages were under 40 characters, nearly all of them embedded. A fragment's vector sits near
everything:

| Query (vector arm, top 10) | under 40 characters, before | after |
|---|---|---|
| a nonsense word | 9 | 0 |
| a six-digit number | 10 (all 30 of the top 30) | 0 |
| a four-word phrase | 6 | 0 |
| eight real questions and phrases | 0–3 each, 7 in all | 0 |

The real queries' results were otherwise unchanged, and the number now surfaces whole table
passages rather than "167", "169". The cost is about 4 ms a query on the vector arm (10.7 → 14.4
ms over four queries, warm). Fragments stay stored and the lexical arm still finds them by their
words; they are not removed from the embedding backlog, which would make "awaiting a vector"
permanent for them. Nothing here says when nothing is close: a nonsense query now gets
40–80-character passages instead of fragments. The [similarity floor](#similarity-floor) is what
says "nothing near".

### Similarity floor

A vector arm always has nearest neighbours, so a query nothing in the corpus answers still got
a page of passages: the least bad ones, ranked with the same confidence as a real answer
(`B-235`). Vector candidates whose cosine similarity to the query is under `VECTOR_FLOOR`
(0.55) are now set aside before fusion, and counted.

- **Meaning only.** A passage under the floor that matches the query's words stays, ranked by
  the lexical arm alone (`vector_rank` None). A word match is evidence of its own.
- **Reported, not hidden.** `SearchResult.below_floor` counts what was set aside and is not
  in `vector_candidates`; `nearest` is the best similarity the arm saw, kept or not; `floor`
  is the floor applied (None when off, or when no vector arm ran). The HTTP response carries
  them as `below_floor`, `nearest_similarity` and `similarity_floor`. Find's summary line adds
  "N set aside as not close", and an empty result says "Nothing close", with the nearest
  passage's score against the floor, instead of "Nothing matched". MCP `search_chunks`
  returns `below_floor`.
- **It can be turned off**: `floor=false` on `/api/explore/search`, `vector_floor=None` in
  `search()`. Every other caller (Ask, MCP, the answer page, the question set) has it on.
- **It counts within the arm's candidates.** `below_floor` is how many of the vector arm's
  top `candidates` fell under; a query whose hundred nearest all clear the floor reports 0
  however much of the corpus lies further away.

**Measured** on 2026-11-01 against the local corpus (1.5M embedded passages), with queries
embedded by the corpus's own model (bge-m3 through the embedder image, on the CPU) and their
100 nearest passages read through the same index and filters as the arm. 28 short queries on
the corpus's subjects (a few words, acronyms included), the 41 held-out questions, 8 off-topic
queries (a recipe, a play) and 22 nonsense strings:

| queries | 1st neighbour, min / median | 10th, min / median | 20th, min |
|---|---|---|---|
| short, on subject (28) | 0.612 / 0.681 | 0.560 / 0.643 | 0.538 |
| held-out questions (41) | 0.641 / 0.702 | 0.605 / 0.659 | 0.598 |
| off-topic (8) | 0.518 / 0.576 | 0.445 / 0.527 | 0.435 |
| nonsense (22) | 0.435 / 0.545 | 0.403 / 0.480 | 0.392 |

| floor | real queries losing any of their top 10 | of their top 20 | nonsense left with no vector hit | off-topic |
|---|---|---|---|---|
| 0.50 | 0 of 69 | 0 | 4 of 22 | 0 of 8 |
| **0.55** | **0 of 69** | **2** (both short) | **12 of 22** | **3 of 8** |
| 0.60 | 7 of 69 | 9 | 17 of 22 | 5 of 8 |

0.55 is the highest of these floors that leaves every real query's top ten untouched; the held-out
questions keep all 100 of their candidates. It does not separate everything, and nothing at
the vector level can: a one-word query ("the", "hello", "zzzzzz") reaches 0.60–0.63 on URL and
fragment passages, and a few off-topic queries find a genuinely related passage (a cookie
recipe in a food-labelling rule). Those keep a handful of weak hits, now counted beside the ones
set aside. Before `B-235` retired them, two of the five nearest passages to one nonsense string
were unreadable PDF text ([unreadable passages](extraction.md#unreadable-passages)).

The floor is a property of the embedding model, not of the corpus's size: cosine similarities
from another model sit on another scale. Changing the model means measuring this again.


### Per-source cap

`max_per_source` caps how many chunks one document may contribute (`B-30`). Measured on the
first real corpus, the vector arm drew 42% of its top ten from the probe chunk's own document,
and ten hits spanned about four sources. Adjacent chunks of one document genuinely are its
nearest neighbours, but a reader searching a concept got one paper four times.

Held-back hits are **backfilled, not dropped**: a page of six results where twenty exist is
worse than one that repeats a source. The walk keeps rank order, sets aside what exceeds the
cap, and puts those back at the end only if the page would otherwise be short. How many the cap
displaced is returned and shown, because a demoted result is otherwise one the reader cannot
audit.

<a id="copies-and-reference-lists"></a>
### Copies and reference lists

A result list should be distinct evidence (`B-236`). Two kinds of passage took slots without
being any: a paper's bibliography, whose entry titles repeat the query's words more densely
than any passage that argues, and the same document fetched twice, as an HTML page and a PDF
or on a mirror, whose copies the [duplicate passes](duplicates.md#what-escapes) do not catch.
Both are handled after fusion, on the fused list, so a passage is treated the same whichever
arm found it; neither is a predicate inside the arms, and the arms still narrow identically.

- **Reference lists are set back, not excluded.** A passage `references.is_reference_list`
  accepts (the [synthesis rule](synthesis.md#reference-lists): three entry lines and 60% of
  the characters) moves after every other candidate, keeping its order among the others like
  it. On a page with room it still appears, last, whatever its score; the final sort keeps it
  there. `include_reference_lists` (on `/search`, `/answer` and MCP `search_chunks`) ranks
  them with the rest, for a reader who wants what a subject's literature cites.
  `SearchResult.set_back` counts the lists that fused within the page and were moved off it.
- **Copies are folded into the first.** `copies.fold_copies` walks the ranking and folds a
  passage when at least half of its word 5-grams (`MIN_COVERAGE`) are already in the passages
  kept from *one* other source, together. Together, because a PDF and an HTML page are cut at
  different boundaries: a PDF passage straddles two of the page's, each holding about half of
  it. One source, because words found half in one page and half in another make a passage that
  combines two sources, not a copy. Passages of one source never fold into each other (that is
  the per-source cap's concern), and passages under 12 shingles (a heading, a table row) never
  fold. Words are runs of letters and digits, so Chinese, Japanese and Korean text, written
  without spaces, makes few shingles and is not folded. The kept hit carries `copies`, how many were folded into it; the result's `folded` is
  their sum on the page. `include_duplicates` turns folding off with the gate's marks, since
  both answer "show me the copies".
- **Query time, not ingest.** A mark at ingest would need a pass comparing every new passage's
  words with every passage of every plausible twin, a migration for the mark, and a re-judge
  whenever the rule moves; the gate exists and misses these because it compares vectors of
  passages that do not line up. At query time the comparison is over a hundred-odd candidates
  already in memory, through an inverted index on shingles: measured on the local corpus, the
  median search took 34 ms against 22 ms before, p90 110 ms against 85.
- **On for every caller**, the question set and the benchmark included, unlike ageing and the
  cap: neither step judges relevance, they remove what is not evidence. Checked against the
  held-out set (41 questions, same vectors, top 10): 401 of 410 hits unchanged, every proposed
  grade unchanged; the nine that left were five reference lists and four folded copies.

**Measured** on 2026-11-02 on the local corpus (1.37M live passages), with 30 short questions
on the corpus's subjects written for the purpose (not the held-out set), embedded by bge-m3,
MCP's filters (cleared only), and the fused order. A mirror is a hit whose source shares at
least half of its whole text with the source of a hit above it (on these 539 candidate pairs
the shares are bimodal: 21 at 0.5 or more, the rest nearly all under 0.3).

| fused order | reference lists in top 8 | in top 30 | copies folded | top-8 slots from a mirror |
|---|---|---|---|---|
| before | 5 of 240 (2.1%) | 14 of 899 | 0 | 15 (6.2%) |
| after | 0 | 0 | 34 | 13 (5.4%) |

Reference lists were few in the fused top 8 but sat in the top 30 that MCP hands the
cross-encoder. Re-ordered by `bge-reranker-v2-m3` as MCP does (23 of the 30 questions; the
shared GPU was too busy for the rest), the top 8 held 1 reference list of 184 slots before and
none after, and 11 mirror slots before against 9 after. The 4-in-8 the task was opened on was
not reproduced on these questions; the lists were 1.6% of every top 30 before and none after,
against 1.3% of passages in a random sample of 20,000. Folding removed every passage repeating words already
shown, but most mirror slots that remain are *different* passages of a mirrored document (the
PDF's passage on one finding, the HTML page's on another): one question gave six of its top
eight to one paper through its two copies. That is one document filling a page, which the
per-source cap answers and which is off by default; counting a mirror as the same source for
the cap is the next step if that is wanted. Of 22 folds at the chosen threshold, 20 were between
sources sharing most of their text; the other two were paragraphs one document reuses from
another (two chapters of one online encyclopedia, two project reports sharing boilerplate),
which are the same words. At 0.4 the folds rose to 33 with three
outside mirrors, at 0.3 to 44 with ten.

### Ageing and the baseline

The per-source cap and ageing decay (`P2-20`, §9) are both **off by default**. Each changes
what a search returns, and switching it on for every existing caller (the MCP surface, the
`P2-04` benchmark, the novelty gate) would silently move a baseline that `P2-04` and `P2-09`'s
go/no-go are measured against. When ageing is on, the hit shows the factor applied (1.0 for no
adjustment, and always 1.0 for an undated document, which is neither old nor new): a result
quietly demoted is one the reader cannot audit.

### Citations

`page_or_offset` is a page number for paginated documents and a character offset otherwise
(§5.3). Rather than make every consumer apply that rule from a media type it does not have,
the hit carries the unit (`P2-18`), derived once from the media types whose extractor produces
pages (§6.6). When the media type was never recorded the unit is None, not a default: guessing
"offset" mislabels every PDF and guessing "page" every web page, and a confident wrong label on
a citation someone will try to follow is worse than "unknown".

### <a id="stubs"></a>Stubs (`B-256`)

A hit from a paywalled page kept as a stub ([extraction](extraction.md#paywalled-articles))
carries `partial: true`: its passage is the headline, the time and the opening the page shows
everyone, not the article. Search still returns it, since finding that a story exists and
where is the point of keeping it; every surface that shows the hit says what it is. The
answer page's items carry the same field, and the source page has `partial`,
`partial_reason` and `replaced_by` (the source holding the article, when it was handed in and
replaced the stub). Read from `sources.extra['stub']` through `meridian_core.stubs`.

### Text-search configuration

`TS_CONFIG` must match the configuration `chunks.search_vector` was generated under (`P2-05`).
A query parsed under `simple` against a vector built under `english` does not error; it
silently stops matching inflected forms, which reads as a corpus that does not discuss the
subject. It must reach Postgres as a `regconfig`: bound as a plain string the call is
`websearch_to_tsquery(varchar, varchar)`, which does not exist, and the error is an undefined
function rather than a type mismatch.

<a id="cjk"></a>
### Chinese, Japanese and Korean

These scripts are written without spaces between words, and the `english` parser keeps a whole
run of their characters as one token, often 50 characters long. Measured on the local corpus
(2026-10-11), a three-character term taken from inside a passage found that passage lexically
10% of the time for Chinese, 6% for Japanese and 30% for Korean, about 19,000 passages; the
vector arm alone carried them. European languages were not affected in the same way: their
words are delimited, so a word in the passage matches itself under any configuration.

A query holding any CJK character (`meridian_core.cjk`, `B-217`) reads a second index instead:
each run split into overlapping two-character pairs (`meridian_cjk_bigrams()`, the usual
approach for unsegmented scripts), under `simple`, on the passages holding such characters
only (about 24,000, a partial GIN index, so the large table is not rewritten). The query's
runs become quoted phrases of the same pairs, so "数据保护" needs 数据, 据保 and 保护 side by
side, not anywhere in the passage. Measured with the same probes: 100% for all three.

- **The split exists twice**, in Python for the query and in SQL for the passage, and a test
  compares them on generated text. The character class is written as escapes in both and must
  stay character-for-character the same: the partial index serves only a predicate that matches
  its own, and a bound parameter in either the expression or the predicate does not match
  either, so both are literals (a test reads the plan).
- **A mixed query** ("GDPR 数据") is read entirely by the CJK index, so its Latin words are not
  stemmed there. The passages it can find hold CJK text anyway.
- **No dictionary segmentation**: pairs over-match a little (a pair that spans two words) and
  need no word list, model or extension. Ranking is `ts_rank_cd` over the matches, without RUM's
  order.
- **Cost**: the arm took 40 ms to 1 s on the local corpus (five queries, 2026-10-11); the slowest
  was a common Korean word, since a phrase match is rechecked by recomputing each candidate's
  pairs. A stored column would remove the recheck's cost, at a rewrite of the whole table.

### Degraded mode

The vector comes from the embedding service, which runs the model the corpus was embedded
with (`P2-17`). That sameness is the whole requirement: a vector from another model is not less
accurate against this corpus, it is meaningless, and comparing it computes without error and
ranks confidently.

No service configured, or one configured and down, both give lexical-only, reported through
`degraded`; a search that still answers on one arm is better for the caller than an error,
provided it says so. The two reasons are worded differently because the reader acts on them
differently: "no embedder" is a deployment choice, "the embedder is down" is an outage someone
should fix. Reporting an outage as a choice is how a broken dependency goes unnoticed for a
week. The difference also shows in the log.

### Paging

Reciprocal rank fusion orders only what the two arms handed it, so a hit beyond `candidates`
was never a candidate. A page there is refused rather than returned empty, which would look like
the end of the results and stop the caller paging; refused, the client can widen the pool or
narrow the query.

`has_more` comes from asking for one hit more than the page needs, not from a counting query.
The fused ranking has no cheap total, and a total computed differently from the page would
eventually disagree with it.

### The answer page

A search returns a ranked list, and a reader asking how places compare has to group it in
their head. `answer.py` does that grouping mechanically over one search's candidate pool, so
the page shows where the evidence is, how much there is, and where it is thin. No model is
called and nothing is summarised: every item is a passage a source actually contains.

- **Grouped by place only when the question is about places** (`B-241`). `grouping_for`
  groups by country when the question's words name a country, city or jurisdiction-tagged
  gazetteer term (`countries_named`, the matcher documents are tagged with), when the place
  filter is set, or when the question asks about places in general (`ASKS_ABOUT_PLACES`:
  "countries", "cities", "jurisdictions", "worldwide", "which country", a question opening
  with "where"). Otherwise the answer is one list (`ungrouped`, all sources by the same lead
  order, ten shown), and the groups travel only as a tally of where the sources are about.
  The response says which (`grouped_by`), why in a sentence (`grouping_reason`), and which
  countries the question named (`places_named`), so the page can say "no source here is about
  Japan" when a named country has none. Why: grouped, a question about no place answered
  "United States 85, strong" first, which read as a verdict about the United States when it
  only restated the collection's make-up. **Measured** on 2026-11-01 over a real corpus
  (lexical arm, 300 candidates, 39 questions written for this, none from the held-out set):
  in all 20 questions naming no place the leading country was the United States, at
  0.9–1.45× its share of all placed sources (2× only in pools of under ten), so the
  concentration was the collection's, not the question's; a "group when concentrated" rule
  was rejected because the small countries that did stand out (a lift of 10–180×) did so on
  one or two sources. The rule put all 20 in one list, grouped 11 of the 14 that name a
  place and all 5 that ask about places in general. Of 400 sampled crawl searches, 60
  grouped, 54 of those through a gazetteer term alone, all programmes or terms specific to
  the place they named. **Limits:** names match case-sensitively, so "singapore walkability"
  is one list; demonyms ("German regulators"), `AMBIGUOUS` names ("Korea", "Georgia"), cities
  missing from `placenames.CITIES` and the bare abbreviation "EU" do not group. Each fails
  towards one list, the honest default; a false group is the failure this rule exists to
  prevent.
- **Coverage is said as "well-sourced", else what is lacking** (`B-241`): "few sources",
  "few publishers" or "no primary source" (`coverageWord` in `web/src/lib/answer.ts`). The wire
  keeps `strong` and `thin`; the words changed because "strong" beside a country read as a
  verdict on it. The one list carries the same rule over the whole pool.

- **Grouping is by country.** A source about one country counts towards it, whichever of its
  passages matched, and a city rolls up into its country, so a source about two cities in one
  country is one source for it. A source about **several** countries counts towards one only
  through a matching passage that names it (a place name, or a gazetteer term with that
  jurisdiction), and that passage stands for it there (`B-168`). Places are tagged per
  document, so a market report naming six countries carries all six; on 2026-10-08, across
  eight questions, the passage shown named the country it was filed under in only a quarter of
  such placements, and three in five came from passages that named none of them. A source
  whose matching passages name none of its countries goes to the unplaced group, counted as
  about several places. The unplaced group so states three facts: sources examined and found
  about no place, sources about several whose passages here name none, and sources never
  examined.
- **One item per source.** A document's best-scoring passage stands for it, with how many of
  its passages matched. A group of five items is five documents.
- **The answer can be taken away as a brief** (`B-206`). "download as a brief (.md)" under the
  coverage writes the question, the coverage rule, and each country with its strength and
  counts, each source quoted with its citation and the link back to that passage
  (`lib/brief.ts`). Nothing is generated: every line is the page's own, and the brief says so.
  It is the nearest thing to a report the system makes without a model, and what an assistant
  or a reader can paste into their own writing.
- **The rest of a country is one click away** (`B-175`). A group shows its top five sources;
  "N more sources: read all M as passages" opens Find's Passages tab with the same words
  narrowed to that country, as a new history entry so Back returns to the answer. The
  unplaced group has no code to narrow by and keeps its count as words. The one list opens
  as Passages with the same words and filters, and each country in its tally as that
  country's passages.
- **Coverage is a count, not a verdict on credibility** (design-system.md §4).
  `COVERAGE_RULE` is the sentence the interface shows, built from the constants the rule uses,
  so the words cannot drift from the arithmetic. `coverage_rule_for` adds "a country with no
  matching source is not listed" only when the answer is grouped by place.

### Watched questions

What a returning reader wants is not "N sources arrived" but "N arrived that answer this", so
each saved view is counted against its own words and every filter it stores from the moment
it was last opened (or saved, if never opened). Words match as the lexical arm matches them, the stored
`search_vector` against `websearch_to_tsquery`, so the count agrees with what opening the view
finds by words. The vector arm is not run: a count on the landing page must be cheap for every
view at once. Junk and duplicates are left out, as search leaves them out. It is read-only, so
it runs under the explore role (§12.6).

The filters go through the search's own predicate (`passage_conditions`, `B-194`). Before
`v0.166.9` the count read a `topic` key that no view had stored since `B-73` renamed it to
`topics`, and never applied places, source types or years, so "3 new" on a narrowed view
counted the whole corpus's new sources for its words. Its test built views with the old key,
the same assumption as the code, which is why nothing failed; the fixture now stores views as
the interface does. A node view, or a filter set the search cannot apply, counts nothing (None)
rather than counting wider than the view.

### Corpus counts

The Explore landing shows four counts (documents, nodes, edges, contested) as the design
system's default state asks. They live in `meridian_core` because it owns database access, and
because §12.5's daily health line asks the same question: a surface and a log line should not
be two queries that can disagree.

- **Counted, not estimated.** `count(*)` at this scale is milliseconds, and a rounded or cached
  count would make "nothing crawled since Tuesday" look like "the count is stale". If these
  stop being cheap, the fix is a materialised view with its refresh time displayed beside it.
- <a id="one-definition"></a>**One definition per quantity** (`B-240`). A review found one
  corpus quoted with two source counts a fifth apart, five passage figures, a "labelled
  sources" figure a tenth of the corpus read as the whole, and a bell of 50 over a panel saying
  "All 102". Each page had written its own predicate. Now each quantity has one function in `meridian_core.stats`, and every page,
  the digest, `/status` and the assistant's `corpus_overview` count with it:

  | Quantity | Field | Definition | Shown as |
  |---|---|---|---|
  | Sources | `kept_sources` | `kept_sources()`: not junk, not a copy of another source | "sources kept" (landing, About, Growth, topic web, digest) |
  | Passages | `searchable_chunks` | `searchable_passages()` = search's `passage_conditions(SearchFilters())`: live, not a copied passage, from a kept source | "searchable passages" (About, digest, `/status`) |
  | Passages an assistant reaches | `readable_chunks` | `readable_passage_conditions()`: searchable, from a cleared source | `corpus_overview` only |
  | Rows fetched | `fetched_sources` | every source row, junk and copies included | first-run panel ("documents fetched"), `/status` in brackets |
  | Passages stored | `chunks` | every live passage, copies and junk included | `/status` ("stored") |

  A page that shows a narrower set names it: Growth's "Passages on a topic" are searchable
  passages carrying a label; the topic web's labelled sources are kept sources carrying a
  topic, shown as "N of M sources kept carry a topic"; the map's passages are searchable and
  embedded, counted when the map was built. On a real corpus About's passage figure fell by
  about 6% (it had counted passages of junk and copied sources) and Growth's passages on a
  topic by about a fifth (copies and junk included). `tests/integration/test_counts_agree.py` builds a
  corpus with junk, copies, a superseded and an unlabelled row, and holds every surface to
  these functions and to the passages a word search actually returns.
- **`searchable` is not `chunks`.** A chunk is lexically searchable as soon as it exists, but
  the novelty gate may mark it a duplicate and its source may be junk or a copy; a reader must
  be able to tell "not collected" from "collected and filtered" (§12.5).
- **"New since" is None when nobody asked** (`P6-11`), not 0: 0 answers a question about a
  moment when nothing changed, and a returning reader shown "0 new" would believe it. When
  asked, it counts kept sources and searchable passages, as the totals do.
- **Documents are the kept ones** (`B-156`). `kept_sources` counts sources that are neither junk
  nor a copy of another, by `stats.kept_sources()`, the predicate Growth counts with; the
  landing, About and "new since" use it. Every row stays in the payload as `fetched_sources`
  (named `sources` until `B-240`, which the assistant's overview quoted as the corpus). Before
  this the landing counted a fifth more documents than Growth.
- **Topics come from `topic_config`** (`P6-24`), most-attended first, on the stats response so
  Explore needs no second request on first paint. Reading the labels present on sources would
  need `DISTINCT unnest(topic_labels)` over the whole corpus, which no GIN index answers.
- **Unexamined sources are counted** (kept sources with `topic_labels IS NULL`; places alike).
  A topic filter excludes them,
  correctly and invisibly, and this count lets the filter say how many documents nobody has
  looked at. It is a plain COUNT with no index; if `sources` reaches millions it is the landing
  number that will be felt first.
- **Places for the filter come from configuration** (`P2-23`), the comparison set, not a scan of
  the corpus, for the same reason as topics: a place with no sources filters to nothing, which
  is the true answer.

### Response shapes

`schemas/search.py` mirrors `search.py`'s dataclasses at the HTTP boundary, and
`tests/unit/test_api_schemas.py` compares them field by field, so a field added to `SearchHit`
and forgotten in the DTO fails rather than being dropped on the way out.

- **`arms` and `degraded` are the contract**, not diagnostics: §12.5 asks for hybrid search, and
  a response that cannot say whether it delivered one is not answering the question.
- **`candidates` is exposed** so a caller can tell "no more results" from "no more results
  within the pool".
- **`below_floor`, `nearest_similarity` and `similarity_floor`** say what the
  [similarity floor](#similarity-floor) set aside, so an empty page can say "nothing close"
  and how far the nearest passage was, rather than "nothing matched".
- **`set_back`, `folded` and each hit's `copies`** say what
  [copies and reference lists](#copies-and-reference-lists) moved or merged. `set_back` is
  counted against the window the service asked for (one page and one more), `folded` against
  the page itself. Find's summary line adds "N reference lists moved down" and "N copies
  folded".
- **Age is published with its factor.** `age_days` is None for an undated document and `decay`
  is then 1.0, a guess in neither direction: around a third of crawled pages have no extractable
  date, and either default is wrong for the other kind.
- **A source's chunks page by `chunk_index`**, a genuine offset in document order, unlike search,
  where an offset into a fused ranking means something weaker. It is how a reader sees what
  surrounds a hit: `around=<chunk id>` (`B-178`) starts the window a few passages before that
  chunk, so a passage link opens its source on the passage, in its context.
- **A figure's `raw_url` is None unless the deployment serves raw files** (`P6-14`). §12.5 asks
  for page-accurate links to raw files, and a caption with a dead link is worse than a caption
  alone.
- **An empty corpus shows the crawl's progress, not a demo corpus** (`B-09`). Production starts
  empty by design (scaffold §1.7). A snapshot of a real crawl is third-party content whose
  redistribution §14.2 keeps separate (`B-11` reaches the same conclusion about
  `MERIDIAN_SERVE_RAW`), and synthetic fixtures do not resemble real extraction output, so the
  first impression would be of a system better than it is. A queue draining is the honest thing
  an empty corpus has to show.

## Configuration

- `MERIDIAN_EMBEDDER_URL` enables the vector arm. Without it, search is lexical-only.
- `VECTOR_FLOOR` in `search.py` is the similarity floor; it is a constant measured for the
  embedding model, not a setting. `floor=false` on a request keeps what it would set aside.
- Filters and defaults are request parameters on `/api/explore/search`; see the route
  docstring.

## Operating it

- `make bench-search` measures recall, latency and agreement between the arms, and reports
  whether the planner used the vector index (below a few thousand vectors it will not).
- With the dev environment exported, `scripts/benchmark_search.py` reaches the database
  directly.

### The benchmark

`scripts/benchmark_search.py` is the measuring half of `P2-04` (the index was the other half). It
is a script, not a test, because its answers are numbers to read rather than assertions to pass.

- **Index recall.** Whether HNSW returns the neighbours an exact scan would. Pure mechanics, so
  query vectors are sampled from the corpus itself; any vector answers "does the index find what
  brute force finds". They are real vectors, not random ones: a random 1024-dimensional vector
  is near-orthogonal to everything, so every candidate is equidistant and only the scan rate is
  measured.
- **The honesty check.** On a small corpus Postgres scans sequentially rather than using the
  index, because that is genuinely cheaper; recall then compares exact against exact and is 1.0
  by construction. Every recall figure is reported beside whether the planner used the index,
  and the script says so loudly when it did not. Arm agreement has the same problem: when the
  corpus is smaller than `DEFAULT_CANDIDATES`, the vector arm returns everything, so every
  lexical hit is also a vector hit and agreement is 100% by arithmetic. That is reported as
  inconclusive rather than as "fusion is buying nothing".
- **Latency**, which means something only at corpus size.
- **Arm overlap**: how often the two arms return the same chunks for the same question, the
  cheapest evidence about whether hybrid search earns its second query. Perfect agreement means
  fusion is decoration; none usually means one arm is misconfigured. **The pairing is the whole
  measurement** (`B-29`): it used to ask the vector arm for neighbours of a sampled chunk and the
  lexical arm for an unrelated frequent word, so agreement was 0% by construction and the
  misconfigured-arm warning sent people hunting a text-search bug that did not exist. Both arms
  now answer the same probe, a chunk's own distinctive terms against its own vector, with the
  probe chunk excluded so it cannot inflate agreement by matching itself.
- **Probe terms** are the longest words, not TF-IDF, which would be a second retrieval system
  inside the benchmark. They are **joined with `or`**: `websearch_to_tsquery` ANDs bare terms,
  so three rare words co-occur only in the probe itself, which is excluded. The first version did
  that and reported the lexical arm finding nothing. The stopword list is deliberately tiny for
  the same reason: every word added makes a probe stricter.
- **Source concentration** (`B-30`): how much of a page one document fills, the number behind
  the per-source cap. The probe's own source is counted separately, since "the passage I asked
  about and its neighbours come from one document" differs from "ten hits came from three".
- **Retrieval quality is not measured** without `--questions`. It needs `P0-15`'s held-out
  questions, written *before* the results are visible, or the set describes the results. A
  question names relevant **URLs**, not chunk ids, because chunk ids change on every re-crawl and
  a question set must outlive the corpus it was written against.

Query vectors are read through the mapped column, not a raw `text()` select: a raw select returns
the vector as text, and `list()` of that is a list of characters that fails much later, at the
next bind.

## Failure modes and traps

- **The GIN index may now be redundant.** The planner answers plain `@@` from RUM too.
  Check the watch and area-view plans before dropping it.
- A configured embedding service that is down makes search lexical-only and logs a warning.
  The response still answers, flagged `degraded`.

## Tests

`tests/integration/test_search.py`, `test_search_candidates.py`, `test_search_index.py`,
`test_explore_api.py`, `test_explore_answer.py`, `test_watch.py`;
`tests/unit/test_search.py`, `test_answer.py`, `test_similarity_floor.py`, `test_copies.py`;
`web/tests/explore-page.test.tsx`.
