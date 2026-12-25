# 0029. Briefs are read over MCP by the operator's profile only, and started on the site only

- **Status:** Accepted
- **Date:** 2026-12-25
- **Tasks:** `B-279`

## Context

A brief ([ADR 0028](0028-a-brief-researches-a-question-until-a-date.md)) is a question the
operator is researching, a crawl steered toward it until a date, and a draft written by a model
on that date. The task asked for an assistant to be able to read a brief and its draft. Starting
one was left for a decision, because it steers the crawl.

Three things set a brief apart from what the read tools already serve. Its question says what
the operator is looking into, as their notes do (`B-216`, operator only). Its draft is model
output, and the rest of the surface is built on Meridian generating nothing an assistant could
mistake for evidence. And the draft quotes passages chosen without a grant's topics or tiers,
so a token narrowed to some of the corpus could read text it cannot search for.

## Decision

- **`list_briefs` and `get_brief` belong to the `operator` profile only.** `reader` and
  `analyst` tokens are refused, and the loopback development mode reads them, since there
  the caller is the operator.
- **A draft travels as data with its sources.** `get_brief` returns the draft, the same text
  inside a random fence (`framed_draft`), the passages it cites, and a note saying it is model
  output, to be checked against those passages and never cited itself.
- **No tool starts, extends or stops a brief.** Steering stays a person's act on the site,
  where the form shows the crawl share a brief will take. The operator was not available to
  decide and had delegated such calls. The read half is what was asked for, and steering from
  an assistant can be added later without breaking anything that relies on its absence.

## Consequences

- Operator tokens issued before v0.211.0 carry the tools they were issued with. Reissue one (or
  widen it) for an assistant to read briefs.
- An assistant cannot propose research itself. If that is wanted, a steering proposal the
  operator accepts (as `P6-38` does for topics) fits the site better than a direct write.

## Alternatives considered

- **Every profile.** Simplest, and wrong for a narrowed grant, which would read quotations
  outside its topics and tiers.
- **Filter the draft per grant.** A draft is prose built from all its passages together; taking
  sentences out cannot make it say only what the grant may see.
