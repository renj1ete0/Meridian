# 0028. A brief researches a new question until a date, then drafts on a local model

- **Status:** Accepted
- **Date:** 2026-12-13
- **Tasks:** `B-275`, `B-276`, `B-277`, `B-278`, `P7-09`

## Context

The spec's report job (§11.13) drafts from a scope that already exists: a saved view, a coverage
cell, the contested list or a path. It is started by hand and never scheduled. The operator
wanted more: to type in a question or area the corpus may hardly cover, have the crawl work
toward it for a while, and get a written report back at roughly a time they choose.

Everything needed exists except the join between them. Topics label the stored corpus from
vectors as soon as they are created, seed queries and expiring boosts steer the crawl, Gaps
measures a topic's coverage, Ask retrieves and checks citations, and deferred synthesis waits
for an absent GPU machine. Embedding runs at roughly one passage a second, so what the crawl
finds takes hours to become searchable: the useful unit of time is days.

## Decision

A **brief** is a report job with a fifth kind of scope, a new question, and a date.

- **Steering by a temporary topic.** Starting a brief creates a topic from the question (name,
  description, seed queries, all editable before starting) with a boost that ends on the date.
  On the date the topic moves to maintenance: it stops pulling on the crawl and stays a filter.
  The alternative, boosting only the existing topics nearest the question, was put to the
  operator, who asked for a recommendation; the temporary topic was recommended and taken
  because it is the only form that works for a question no topic covers, and it gives the brief
  its own labels, gaps and crawl share to measure progress by.
- **A pre-flight of what exists now**, before anything is crawled: matching passages, sources
  by kind, the newest source of each kind judged by the half-life rule (`P7-06`), and the
  existing topics it overlaps. The per-dimension table in the report mock waits for attribute
  values (`P5-03`) and is not promised here.
- **Drafting on the date** with the local model (Strata, [ADR 0026](0026-strata-for-local-synthesis.md))
  through the `drafting` task type. If the GPU machine is away, the draft waits for it, as
  synthesis does, and the bell says so. A brief can be drafted early, extended or stopped.
- **This amends §11.13's "never scheduled"**: the operator starts each brief and chooses its
  date, so the delivery time is theirs, not the system's. A report from an existing scope
  stays as the spec has it.

## Consequences

- One topic per brief. Many briefs mean many maintenance topics; Admin's topic list needs to
  tell them apart (a brief's topic names the brief).
- A brief competes for crawl share with the standing topics until its date. The form shows the
  share it will take.
- A local draft costs nothing per run but is likely weaker than a hosted one: on 2026-10-24 an
  earlier local model had 73% of its synthesis claims supported against a hosted model's 93%.
  Strata's drafting has not been measured. The draft carries its coverage note either way,
  and a paid model can be routed to `drafting` later without changing briefs.
- The mocks (`ReportResearch.dc.html`, the Researching state in `ReportJob.dc.html`, Ask's
  "Research further") are the reference the screens are built against.

## Alternatives considered

- **Boost existing topics only.** No new topic to clean up, but nothing to steer when the
  question falls between topics, and no way to measure the brief's own progress.
- **A hosted model for drafting.** Stronger, but paid-model work is parked; it remains a
  routing change away.
- **Report at once, no research window.** That is the existing report job; it stays available
  as "Draft now instead".
