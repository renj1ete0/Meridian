# Architecture decision records

Decisions the operator has made, one per file, numbered in the order they were taken. Each
says what was decided, why, what it costs, and what was considered instead. A record is
not edited to reverse it; a later record supersedes it, and the earlier one says so at its
top.

`TASKS.md` entries that a decision settles link to the record. The specs remain the
reference for how the system works; these records are the reference for why it was
chosen.

| # | Decision | Date | Status |
|---|---|---|---|
| [0001](0001-production-runs-on-a-server.md) | Production runs on a server, with an optional GPU | 2026-10-04 | Accepted |
| [0002](0002-model-routing.md) | Which model answers what, and in which order | 2026-10-04 | Accepted |
| [0003](0003-external-assistants-over-mcp.md) | External assistants connect over MCP | 2026-10-04 | Accepted |
| [0004](0004-hosted-claude-generation.md) | Hosted Claude rows use the current generation at high effort | 2026-10-04 | Accepted |
| [0005](0005-growth-page-for-readers.md) | Readers can see how the corpus grew | 2026-10-04 | Accepted |
| [0006](0006-stricter-triage-for-very-long-documents.md) | A stricter sample bar for very long documents | 2026-10-04 | Accepted |
| [0007](0007-half-precision-vector-index.md) | A half-precision vector index, if it measures as well | 2026-10-04 | Accepted, built |
| [0008](0008-release-channels.md) | Code is published to GitHub; images wait | 2026-10-04 | Accepted |
| [0009](0009-times-stored-in-utc-shown-in-a-display-zone.md) | Times are stored in UTC and shown in one display zone (GMT+8 by default) | 2026-10-04 | Accepted |
| [0010](0010-growth-page-placement-and-range.md) | The growth page has its own section and opens on 30 days, filterable | 2026-10-04 | Accepted |
| [0011](0011-tokens-may-be-set-not-to-expire.md) | Tokens may be set not to expire, and say so | 2026-10-04 | Accepted |
| [0012](0012-web-linting-with-oxlint-and-prettier.md) | The web package is linted by oxlint and formatted by Prettier | 2026-10-04 | Accepted |
| [0013](0013-find-says-what-search-does-in-plain-words.md) | Find says what search does in plain words | 2026-10-07 | Accepted |
| [0014](0014-other-languages-scored-as-their-english-versions.md) | Pages in other languages are scored as their English versions would be | 2026-10-07 | Accepted |
| [0015](0015-followed-links-follow-the-evidence.md) | Followed links follow the evidence, upward as well as down | 2026-10-07 | Accepted |
| [0016](0016-proven-by-following.md) | A host is proven for following by what following found | 2026-10-07 | Accepted |
| [0017](0017-map-names-must-fit.md) | A Map name must fit what it names | 2026-10-07 | Accepted |
| [0018](0018-a-map-name-must-win-clearly.md) | A Map name must win clearly, not only fit | 2026-10-08 | Accepted |
| [0019](0019-stored-pdfs-re-extracted-for-their-tables.md) | Stored PDFs are re-extracted for their tables | 2026-10-11 | Accepted |
| [0020](0020-a-note-is-withdrawn-not-deleted.md) | A note is withdrawn, not deleted | 2026-10-11 | Accepted |
| [0021](0021-the-stack-calls-the-gpu-machine.md) | The stack calls the GPU machine; the GPU machine keeps no state | 2026-10-24 | Accepted |
| [0022](0022-compose-on-podman.md) | Podman runs the compose files; the GPU machine is woken by hand | 2026-10-24 | Accepted |
| [0023](0023-model-servers-are-openai-compatible-endpoints.md) | Model servers are OpenAI-compatible endpoints; loading is the server's concern | 2026-11-01 | Accepted |
| [0024](0024-fine-grained-permissions-for-people.md) | People get permissions per area, from a role with per-person switches | 2026-11-01 | Accepted |
| [0025](0025-python-3-14-node-26-and-alpine-where-it-works.md) | Python 3.14, Node 26, and Alpine wherever the dependencies allow it | 2026-11-01 | Accepted |
| [0026](0026-strata-for-local-synthesis.md) | Strata is the recommended local model for synthesis, held to the answer's schema | 2026-11-02 | Accepted |
| [0027](0027-a-wrong-match-is-split-off-by-a-person.md) | A match graded wrong can be split off by a person, without moving its relations | 2026-11-07 | Accepted |
| [0028](0028-a-brief-researches-a-question-until-a-date.md) | A brief researches a new question until a date, then drafts on a local model | 2026-12-13 | Accepted |
| [0029](0029-briefs-are-read-over-mcp-by-the-operator-only.md) | Briefs are read over MCP by the operator's profile only, and started on the site only | 2026-12-25 | Accepted |

## Template

```markdown
# NNNN. Title

- **Status:** Proposed | Accepted | Superseded by NNNN
- **Date:** YYYY-MM-DD
- **Tasks:** IDs

## Context
## Decision
## Consequences
## Alternatives considered
```
