/**
 * One brief (`B-278`): the draft once written, laid out as docs/design/ReportOutput.dc.html
 * (the coverage note set apart, the prose with its citations, export and coverage beside it),
 * or where the brief stands until then.
 */
import { useEffect, useState } from 'react'

import { Loading } from '../../admin/ui'
import { ApiError } from '../../lib/api'
import { answerParts } from '../../lib/chat'
import {
  blocksOf,
  draftMarkdown,
  getBrief,
  splitDraft,
  tierLine,
  type BriefCoverage,
  type BriefDraft,
} from '../../lib/briefs'
import { hrefForNode, hrefForSource, onInternalClick } from '../../lib/route'
import { clockOf, stampOf } from '../../lib/time'
import { TIER_LABEL } from '../../ui/Tier'
import { briefName } from '../AnswerView'
import { topicFindHref } from '../TopicCards'
import { gainedLine, metaLine } from './BriefsPage'
import { LABEL, META, StatusTag } from './parts'

type Load = { status: 'loading' } | { status: 'ready'; brief: BriefDraft } | { status: 'error'; message: string }

export function BriefPage({ jobId }: { jobId: number }) {
  const [load, setLoad] = useState<Load>({ status: 'loading' })
  useEffect(() => {
    const controller = new AbortController()
    setLoad({ status: 'loading' })
    getBrief(jobId, { signal: controller.signal })
      .then((brief) => setLoad({ status: 'ready', brief }))
      .catch((cause: unknown) => {
        if (cause instanceof DOMException && cause.name === 'AbortError') return
        setLoad({ status: 'error', message: cause instanceof ApiError ? cause.message : 'It could not be read.' })
      })
    return () => controller.abort()
  }, [jobId])

  if (load.status === 'loading') {
    return (
      <div className="mx-auto max-w-[720px] px-4 pt-8">
        <Loading what="the brief" />
      </div>
    )
  }
  if (load.status === 'error') {
    return (
      <p role="alert" className="mx-auto max-w-[720px] px-4 pt-8 text-[13px] text-accent-attention">
        This brief is unavailable: {load.message}
      </p>
    )
  }
  const brief = load.brief
  return brief.status === 'done' && brief.draft ? <Draft brief={brief} /> : <Pending brief={brief} />
}

function Pending({ brief }: { brief: BriefDraft }) {
  const gained = gainedLine(brief)
  return (
    <div className="mx-auto flex w-full max-w-[720px] flex-col gap-4 px-4 pb-24 pt-8 sm:px-6">
      <a href="/briefs" onClick={onInternalClick('/briefs')} className={`${META} hover:text-text`}>
        ← Briefs
      </a>
      <div className="flex items-start gap-3">
        <h1 className="grow text-[24px] font-semibold leading-[1.2] tracking-[var(--tracking-display)] text-text">
          {brief.question}
        </h1>
        <StatusTag brief={brief} />
      </div>
      <p className={META}>{metaLine(brief)}</p>
      {gained ? <p className={META}>{gained}</p> : null}
      {brief.progress && Object.keys(brief.progress.by_tier).length > 0 ? (
        <p className={META}>labelled now: {tierLine(brief.progress.by_tier)}</p>
      ) : null}
      <p className="text-[13px] leading-[1.6] text-text-muted">
        {brief.status === 'stopped'
          ? 'Stopped without a draft. What the crawl found stays, under the topic '
          : 'The draft appears here on the date. Until then, what the crawl finds is filed under the topic '}
        {brief.topic ? (
          <a
            href={topicFindHref(brief.topic)}
            onClick={onInternalClick(topicFindHref(brief.topic))}
            className="text-accent-graph hover:underline"
          >
            {brief.topic}
          </a>
        ) : null}
        .
      </p>
    </div>
  )
}

function Draft({ brief }: { brief: BriefDraft }) {
  const { note, body } = splitDraft(brief.draft ?? '')
  const citations = brief.citations ?? []
  const nodes = brief.nodes ?? []
  const atDraft = (brief.coverage_snapshot?.at_draft ?? null) as Partial<BriefCoverage> | null
  const bySource = new Map(citations.map((c) => [c.source_id, c.source_tier]))
  const citedTiers: Record<string, number> = {}
  for (const tier of bySource.values()) citedTiers[tier] = (citedTiers[tier] ?? 0) + 1
  const drafted = brief.completed_at ? clockOf(brief.completed_at) : ''

  return (
    <div className="grid min-h-full lg:grid-cols-[minmax(0,1fr)_385px]">
      <article className="mx-auto flex w-full max-w-[720px] flex-col gap-5 px-4 pb-24 pt-10 sm:px-6">
        <a href="/briefs" onClick={onInternalClick('/briefs')} className={`${META} hover:text-text`}>
          ← Briefs
        </a>
        <h1 className="text-[31px] font-semibold leading-[1.15] tracking-[var(--tracking-display)] text-text">
          {brief.question}
        </h1>
        <p className={META}>
          drafted {drafted} · topic {brief.topic} · {citations.length} citation{citations.length === 1 ? '' : 's'}
          {brief.model ? ` · ${brief.model}` : ''}
        </p>
        {note ? (
          <aside
            aria-label="Coverage note"
            className="flex gap-3.5 border-l-2 border-accent-attention-deep bg-surface/70 px-[18px] py-3.5"
          >
            <span className="font-mono text-[16px] leading-none text-accent-attention">†</span>
            <p className="text-[13px] leading-[1.6] text-text-muted">
              <span className="font-semibold text-accent-attention">Coverage note, counted not written. </span>
              {note}
            </p>
          </aside>
        ) : null}
        {blocksOf(body).map((block, i) =>
          block.kind === 'heading' ? (
            <h2 key={i} className="pt-2 text-[17px] font-semibold text-text">
              {block.text}
            </h2>
          ) : block.kind === 'list' ? (
            <ul key={i} className="flex list-disc flex-col gap-1.5 pl-5 text-[14.5px] leading-[1.65] text-text">
              {block.items.map((item, j) => (
                <li key={j}>
                  <Cited text={item} brief={brief} />
                </li>
              ))}
            </ul>
          ) : (
            <p key={i} className="text-[14.5px] leading-[1.7] text-text">
              <Cited text={block.text} brief={brief} />
            </p>
          ),
        )}
        {nodes.length > 0 ? (
          <ul aria-label="Nodes cited" className="flex flex-wrap gap-2">
            {nodes.map((n) => (
              <li key={n.entity_id}>
                <a
                  href={hrefForNode(n.entity_id)}
                  onClick={onInternalClick(hrefForNode(n.entity_id))}
                  className={`inline-block border px-2 py-0.5 font-mono text-[10.5px] no-underline ${
                    n.contested
                      ? 'border-accent-attention/60 bg-accent-attention-deep/15 text-accent-attention'
                      : 'border-line-strong text-text-muted hover:text-text'
                  }`}
                >
                  {n.name}
                  {n.contested ? <sup>†</sup> : null}
                </a>
              </li>
            ))}
          </ul>
        ) : null}
      </article>

      <aside aria-label="About this draft" className="flex flex-col gap-6 border-l border-line bg-surface px-6 py-8">
        <Export brief={brief} />
        <div className="h-px bg-line/70" />
        <section className="flex flex-col gap-2.5">
          <div className="flex justify-between">
            <span className={LABEL}>Sources cited</span>
            <span className={META}>{bySource.size}</span>
          </div>
          {Object.entries(citedTiers)
            .sort(([, a], [, b]) => b - a)
            .map(([tier, n]) => (
              <div key={tier} className="flex justify-between font-mono text-[11px] text-text-muted">
                <span>{TIER_LABEL[tier as keyof typeof TIER_LABEL] ?? tier}</span>
                <span className="tabular-nums">{n}</span>
              </div>
            ))}
        </section>
        {atDraft ? (
          <>
            <div className="h-px bg-line/70" />
            <section className="flex flex-col gap-2.5">
              <span className={LABEL}>Coverage, as drafted</span>
              <Line label="passages found" value={`${atDraft.passages ?? 0}${atDraft.capped ? '+' : ''}`} />
              <Line label="sources" value={String(atDraft.sources ?? 0)} />
              {atDraft.by_tier ? <Line label="by kind" value={tierLine(atDraft.by_tier) || '—'} /> : null}
              {atDraft.stale ? (
                <Line label={`${atDraft.stale.tier.replace('_', '-')} newest`} value={atDraft.stale.newest} warn />
              ) : null}
              {atDraft.degraded ? <Line label="search" value="words alone" warn /> : null}
            </section>
          </>
        ) : null}
        <div className="h-px bg-line/70" />
        <section className="flex flex-col gap-2">
          <span className={LABEL}>Scope</span>
          <p className="text-[12.5px] leading-[1.55] text-text-muted">
            Every claim traces to a passage search found for this question. Nothing else was read.
          </p>
          {brief.topic ? (
            <a
              href={topicFindHref(brief.topic)}
              onClick={onInternalClick(topicFindHref(brief.topic))}
              className="font-mono text-[11px] text-accent-graph hover:underline"
            >
              Open the topic in Find →
            </a>
          ) : null}
        </section>
        <p className="mt-auto font-mono text-[10px] leading-[1.7] text-text-faint">
          A draft is a starting point, not a finding.
          <br />
          It carries the gaps it was built on.
        </p>
      </aside>
    </div>
  )
}

function Line({ label, value, warn = false }: { label: string; value: string; warn?: boolean }) {
  return (
    <div
      className={`flex justify-between gap-3 font-mono text-[11px] ${warn ? 'text-accent-attention' : 'text-text-muted'}`}
    >
      <span>{label}</span>
      <span className="text-right tabular-nums">{value}</span>
    </div>
  )
}

function Cited({ text, brief }: { text: string; brief: BriefDraft }) {
  return (
    <>
      {answerParts(text.replace(/\*\*(.+?)\*\*/g, '$1'), brief.citations).map((part, j) =>
        part.kind === 'text' ? (
          <span key={j}>{part.text}</span>
        ) : (
          <a
            key={j}
            href={hrefForSource(part.citation.source_id, part.citation.chunk_id)}
            onClick={onInternalClick(hrefForSource(part.citation.source_id, part.citation.chunk_id))}
            title={`${part.citation.title ?? part.citation.url} · ${part.citation.source_tier.replace('_', ' ')}`}
            className="mx-[1px] align-super font-mono text-[10px] text-accent-graph no-underline hover:underline"
          >
            [{part.citation.n}]
          </a>
        ),
      )}
    </>
  )
}

function Export({ brief }: { brief: BriefDraft }) {
  const [href, setHref] = useState<string | null>(null)
  useEffect(() => {
    const text = draftMarkdown(brief, window.location.origin, brief.completed_at ? stampOf(brief.completed_at) : '')
    const url = URL.createObjectURL(new Blob([text], { type: 'text/markdown' }))
    setHref(url)
    return () => URL.revokeObjectURL(url)
  }, [brief])
  return (
    <section className="flex flex-col gap-2">
      <span className={LABEL}>Export</span>
      {href ? (
        <a
          href={href}
          download={`${briefName(brief.question ?? `brief-${brief.job_id}`)}.md`}
          className="flex items-center gap-2.5 border border-line-strong bg-surface-raised px-3.5 py-2.5 text-[12.5px] text-text hover:border-accent-graph"
        >
          Markdown: the draft and its {(brief.citations ?? []).length} sources
        </a>
      ) : null}
    </section>
  )
}
