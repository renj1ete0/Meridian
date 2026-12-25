# Briefs

A brief is a question researched until a date. The operator types a question and picks when they
want an answer. Until then the crawl leans toward the question; on the date a model drafts a
short report from what the corpus then holds, citing passages and opening with how thin or old
that evidence is. It is the spec's report job (§11.13) with a fifth kind of scope, a question
nothing covers yet, and a research window in front of it.

- **Code:** `packages/meridian_core/meridian_core/briefs.py`, `schemas/briefs.py`;
  `services/api/api/routes/briefs.py`; `services/worker/worker/orchestrate.py`
  (`draft_due_briefs`); `web/src/lib/briefs.ts`, `web/src/explore/briefs/`
- **Tasks:** `B-276`, `B-277` (backend); `B-278` (screens); `P7-09`
- **Decisions:** [ADR 0028](../adr/0028-a-brief-researches-a-question-until-a-date.md)
- **Design:** `docs/design/ReportResearch.dc.html` (form), `ReportJob.dc.html` (Researching
  state), `ReportOutput.dc.html` (the draft), `SynthesisPanel.dc.html` (Ask's "Research further")

## How it works

1. **Pre-flight** (`POST /api/admin/briefs/coverage`). The question is searched the way Ask
   searches it, up to 200 passages. The answer counts passages and sources, sources by tier, the
   newest dated source of each tier, whether the evidence is stale by the half-life rule
   ([gaps.md](gaps.md#stale)), and which existing topics the matching sources carry. It also
   suggests a topic name and searches. It writes nothing.
2. **Start** (`POST /api/admin/briefs`). In one transaction: a topic is added with the question
   as its description, at Add topic's bounds (floor 0.05, ceiling 0.60); a `reports` row is
   written with `status='researching'`, the topic, the date and the pre-flight as
   `coverage_snapshot.at_start`; the topic is boosted ×2 until the date; each search is queued as
   a person's seed would be (`seed_source='user'`), skipping one already queued. The boost and
   each search name the brief in the steering log.
3. **Research.** Nothing brief-specific runs. The topic's description gives it a prototype, the
   hourly label pass labels stored sources and passages with it, and the draw gives it its
   boosted share of the crawl. `GET /api/explore/briefs` reports progress: kept sources
   labelled with the topic, by tier, and how many entered the corpus after the brief started.
4. <a id="drafting"></a>**Drafting.** The orchestrator looks for due briefs on every wake, before
   it decides on synthesis: those past their date and those already waiting. For each, in its
   own transaction: the topic goes to maintenance and its boost is cleared; the question is
   searched again (24 passages, at most 2 per document, for the model; 200 for the coverage
   note); the note is written from the counts; the prompt is Ask's fenced prompt with the note
   in front; the answer's markers are checked as Ask's are; the draft, its citations, the agent,
   the model and the tokens are stored, and the bell says it is ready.
5. **Changing a brief.** Draft now (ends the window; the next wake drafts), extend (a later date,
   the boost moves with it), stop (no draft; the topic goes to maintenance). Nothing crawled or
   queued is removed.

States: `researching` → `queued` → `done`, or `stopped`. A brief waiting for a model stays
`queued` with the reason in `error`.

## On the screen

- **Briefs** (`/briefs`) lists them as the job cards of `ReportJob.dc.html`, open ones first. A
  researching card says which day of its window it is on and what the window gathered
  (`+27 sources · 14 → 41 · gov 3 → 6`, and a tier still stale); a waiting one is amber and says
  why. Draft now, Extend a week and Stop need the permission that steers.
- **New brief** (`/briefs/new`) is `ReportResearch.dc.html`. A question carried in from Ask
  (`?q=`) is checked at once; a typed one waits for "Check what is here". Editing the question
  afterwards hides Start until it is checked again, so a brief never starts on a pre-flight for
  different words. The date is 09:00 in the display zone. Topic and searches are editable; the
  Drafting step names the agent `drafting` would ask first, or says none is set up.
- **A brief** (`/briefs/{id}`) is `ReportOutput.dc.html` once drafted: the coverage note is
  split from the model's prose and shown apart, headed "counted not written"; `[n]` markers
  link to the passage; the side panel has the Markdown export, cited sources by tier and the
  coverage as drafted. Before the draft it says where the brief stands.
- **Ask** offers "Research further" on every answer, to someone who may steer. The bell's
  brief notifications lead to the brief.

## Over MCP

`list_briefs` and `get_brief` (`B-279`, [ADR 0029](../adr/0029-briefs-are-read-over-mcp-by-the-operator-only.md))
read what the Briefs page shows. `get_brief` returns the draft as text and fenced
(`framed_draft`), with the passages it cites and a note that the draft is model output, to be
checked against those passages rather than cited. Only an `operator` token, or the loopback
development mode, may call them. No tool starts, extends or stops a brief: steering stays on the
site.

## Design choices

- **A topic per brief, not boosts on existing topics.** The question may fall between topics,
  and a topic of its own gives the brief its labels, its gaps and a share of the crawl that can be
  measured. ADR 0028 records the choice.
- **The coverage note is written by code, not by the model.** It states counts, the stale tier
  and the share of strong sources exactly, and the model is told to hedge where it says the
  evidence is thin. A model asked to describe its own evidence describes it generously.
- **Search as Ask searches.** The pre-flight answers "what would Ask find", which is what the
  operator already knows how to read. Without an embedder the word search wants every content
  word of the question in one passage, so counts are low; the note says "words alone" when that
  happened.
- **Drafting in the orchestrator, not the API.** It is the process that already calls models on a
  timer and waits for a sleeping machine. A request never drafts.
- **A model that is away is a wait, not a failure.** The brief stays due and is tried on each wake
  (every 5 minutes while a local model is watched, 15 otherwise). The bell says "waiting" once
  and "ready" once.
- **Overlaps from the matching sources' labels**, not from comparing the question's vector with
  each topic's prototype. That needs every prototype embedded per request; the labels already
  say which topics the evidence belongs to.

## Configuration

Drafting goes through the `drafting` task type. An agent must declare it: in Admin → Agents,
add `drafting` to the local model's row (Strata, ADR 0026), or to a hosted row. With none, a due
brief waits and says so. A draft may run to 16,000 tokens, reasoning included, and is given 15 minutes (`B-284`).

## Operating it

- A brief's topic appears among the topics as `brief-…`. After the brief it is in maintenance:
  it no longer pulls on the crawl and stays a filter in Find.
- Adding a topic changes the label basis, so the next hourly label pass re-examines every
  source. That is arithmetic over stored vectors, not model calls, but on a large corpus it takes
  a while; a brief's progress is zero until it has run.
- The orchestrator logs `briefs` with the outcome counts on each wake that drafted something,
  `brief waiting` with the reason, and `brief drafting failed` with a traceback.

## Failure modes and traps

- **Floors that do not fit.** Each brief's topic takes a floor of 0.05. With twenty drawing
  topics the floors fill the pool and a new brief is refused (`InfeasibleWeights`) until a topic
  leaves the draw.
- **The pre-flight counts more than the draft reads.** Coverage counts every matching source,
  as Find would, but the draft retrieves from cleared sources only (`B-280`). A question whose
  evidence sits mostly on unscreened or quarantined pages shows coverage that the draft then
  cannot cite.
- **Search finds nothing over the vector floor** (`B-271`). The note then says no passages were
  found, and the draft is a statement that nothing in the corpus answers the question.

## Tests

`tests/integration/test_mcp_briefs.py` (the tools: the draft fenced with its passages, the
profile that reads them, refusals); `tests/unit/test_briefs.py` (names, searches, deadlines, coverage, the note, and drift between
the dataclass, the DTOs and the `reports` columns); `tests/integration/test_briefs.py` (starting,
progress, drafting with a model that answers, invents markers, is away, or has nothing to read;
draft now, extend, stop; the API); `tests/unit/test_orchestrate.py` (drafting on every wake, and a
failing brief does not stop synthesis); `web/tests/briefs.test.tsx` (field drift against the DTOs,
routes, deadlines, the form's check-then-start, the list's states, the draft's note and citations,
and where the bell's brief notifications lead).
