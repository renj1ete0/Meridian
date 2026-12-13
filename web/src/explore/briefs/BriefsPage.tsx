/**
 * Briefs (`B-278`): every brief as a job card, open ones first. Matches the states in
 * docs/design/ReportJob.dc.html: researching, drafting or waiting, ready, stopped.
 */
import { useCallback, useEffect, useState } from 'react'

import { BUTTON_PRIMARY, Loading } from '../../admin/ui'
import { ApiError } from '../../lib/api'
import {
  briefHref,
  dayOfWindow,
  draftBriefNow,
  extendBrief,
  getBriefs,
  isWaiting,
  newBriefHref,
  stopBrief,
  tierLine,
  type Brief,
} from '../../lib/briefs'
import { useMe } from '../../lib/me'
import { onInternalClick } from '../../lib/route'
import { clockOf, shortDayOf, stampOf } from '../../lib/time'
import { ACTION, META, StatusTag } from './parts'

type Load = { status: 'loading' } | { status: 'ready'; briefs: Brief[] } | { status: 'error'; message: string }

export function BriefsPage() {
  const [load, setLoad] = useState<Load>({ status: 'loading' })
  const refresh = useCallback((signal?: AbortSignal) => {
    getBriefs({ signal })
      .then((body) => setLoad({ status: 'ready', briefs: body.briefs }))
      .catch((cause: unknown) => {
        if (cause instanceof DOMException && cause.name === 'AbortError') return
        setLoad({ status: 'error', message: cause instanceof ApiError ? cause.message : 'They could not be read.' })
      })
  }, [])
  useEffect(() => {
    const controller = new AbortController()
    refresh(controller.signal)
    return () => controller.abort()
  }, [refresh])

  return (
    <div className="mx-auto flex w-full max-w-[760px] flex-col gap-5 px-4 pb-24 pt-8 sm:px-6">
      <header className="flex flex-wrap items-end justify-between gap-4">
        <div className="flex min-w-0 flex-col gap-1.5">
          <h1 className="text-[25px] font-semibold leading-[1.15] tracking-[var(--tracking-display)] text-text">
            Briefs
          </h1>
          <p className="max-w-[70ch] text-[13px] leading-[1.55] text-text-muted">
            Questions researched until a date, then drafted from what the corpus holds. A brief never blocks anything;
            the bell says when one is ready.
          </p>
        </div>
        <a href={newBriefHref()} onClick={onInternalClick(newBriefHref())} className={BUTTON_PRIMARY}>
          New brief
        </a>
      </header>
      {load.status === 'loading' ? <Loading what="briefs" /> : null}
      {load.status === 'error' ? (
        <p role="alert" className="text-[13px] text-accent-attention">
          Briefs are unavailable: {load.message}
        </p>
      ) : null}
      {load.status === 'ready' && load.briefs.length === 0 ? (
        <p className="text-[13px] text-text-muted">
          No briefs yet. Start one here, or from an answer in Ask with “Research further”.
        </p>
      ) : null}
      {load.status === 'ready'
        ? load.briefs.map((brief) => <BriefCard key={brief.job_id} brief={brief} onChange={() => refresh()} />)
        : null}
    </div>
  )
}

/** The line under a card's title, in the state's own words. */
export function metaLine(brief: Brief, now: Date = new Date()): string {
  if (brief.status === 'researching') {
    const at = dayOfWindow(brief, now)
    const date = brief.research_until ? `${shortDayOf(brief.research_until)}, ${clockOf(brief.research_until)}` : ''
    return at ? `day ${at.day} of ${at.total} · drafts ${date}` : `drafts ${date}`
  }
  if (isWaiting(brief)) return brief.error ?? ''
  if (brief.status === 'queued' || brief.status === 'running') return 'drafting at the next wake of the orchestrator'
  if (brief.status === 'done') {
    const cited = (brief.coverage_snapshot?.at_draft as { sources?: number } | undefined)?.sources
    return [
      brief.model,
      cited !== undefined ? `${cited} sources found` : null,
      brief.completed_at ? stampOf(brief.completed_at) : null,
    ]
      .filter(Boolean)
      .join(' · ')
  }
  if (brief.status === 'stopped') return brief.completed_at ? `stopped ${stampOf(brief.completed_at)}` : 'stopped'
  return brief.error ?? brief.status
}

/** `+27 sources · 14 → 41 · gov 3 → 6`: what the window gathered. */
export function gainedLine(brief: Brief): string | null {
  const p = brief.progress
  if (!p) return null
  const before = p.sources - p.added
  const parts = [`+${p.added} source${p.added === 1 ? '' : 's'}`, `${before} → ${p.sources}`]
  for (const tier of ['government', 'peer_reviewed']) {
    const now = p.by_tier[tier] ?? 0
    const added = p.added_by_tier[tier] ?? 0
    if (added > 0) parts.push(`${tier === 'government' ? 'gov' : 'peer'} ${now - added} → ${now}`)
  }
  return parts.join(' · ')
}

function BriefCard({ brief, onChange }: { brief: Brief; onChange: () => void }) {
  const { can } = useMe()
  const may = can('topics.steer')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const waiting = isWaiting(brief)
  const window_ = brief.status === 'researching' ? dayOfWindow(brief) : null
  const gained = gainedLine(brief)

  async function act(run: () => Promise<unknown>) {
    setBusy(true)
    setError(null)
    try {
      await run()
      onChange()
    } catch (cause) {
      setError(cause instanceof ApiError ? cause.message : 'That did not work.')
    } finally {
      setBusy(false)
    }
  }

  const extended = () => {
    const from = brief.research_until ? new Date(brief.research_until) : new Date()
    return new Date(from.getTime() + 7 * 86_400_000).toISOString()
  }

  return (
    <article
      aria-label={brief.question ?? `Brief ${brief.job_id}`}
      data-brief={brief.job_id}
      className={`flex flex-col gap-3 border px-[17px] py-4 ${
        waiting ? 'border-accent-attention-deep bg-accent-attention-deep/15' : 'border-line bg-surface'
      }`}
    >
      <div className="flex items-start gap-3">
        <div className="flex min-w-0 grow flex-col gap-1">
          <h2 className="text-[14px] font-semibold leading-snug text-text">{brief.question}</h2>
          <span className={`${META} ${waiting ? 'text-accent-attention' : ''}`}>{metaLine(brief)}</span>
        </div>
        <StatusTag brief={brief} />
      </div>
      <div className="relative h-[3px] bg-surface-raised" aria-hidden="true">
        <div
          className={`absolute inset-y-0 left-0 ${waiting ? 'bg-accent-attention' : 'bg-accent-graph-deep'}`}
          style={{
            width: `${brief.status === 'researching' ? Math.round((window_?.fraction ?? 0) * 100) : brief.status === 'stopped' ? 0 : 100}%`,
          }}
        />
      </div>
      {gained && (brief.status === 'researching' || brief.status === 'queued') ? (
        <span className={META} data-gained>
          {gained}
          {brief.progress?.stale_tier ? (
            <span className="text-text-faint">
              {' '}
              · {brief.progress.stale_tier.replace('_', '-')} still {brief.progress.stale_newest?.slice(0, 4)}
              <span className="text-accent-attention">†</span>
            </span>
          ) : null}
          {brief.progress && Object.keys(brief.progress.by_tier).length > 0 ? (
            <span className="sr-only"> ({tierLine(brief.progress.by_tier)})</span>
          ) : null}
        </span>
      ) : null}
      <div className="flex flex-wrap items-center gap-3.5">
        {brief.status === 'done' ? (
          <a
            href={briefHref(brief.job_id)}
            onClick={onInternalClick(briefHref(brief.job_id))}
            className={BUTTON_PRIMARY}
          >
            Open draft
          </a>
        ) : null}
        {brief.status === 'researching' && may ? (
          <>
            <button
              type="button"
              disabled={busy}
              className={ACTION}
              onClick={() => void act(() => draftBriefNow(brief.job_id))}
            >
              Draft now
            </button>
            <button
              type="button"
              disabled={busy}
              className={ACTION}
              onClick={() => void act(() => extendBrief(brief.job_id, extended()))}
            >
              Extend a week
            </button>
          </>
        ) : null}
        {(brief.status === 'researching' || brief.status === 'queued') && may ? (
          <button
            type="button"
            disabled={busy}
            className={ACTION}
            onClick={() => void act(() => stopBrief(brief.job_id))}
          >
            Stop
          </button>
        ) : null}
        {brief.status !== 'done' ? (
          <a
            href={briefHref(brief.job_id)}
            onClick={onInternalClick(briefHref(brief.job_id))}
            className={`${ACTION} ml-auto`}
          >
            Details →
          </a>
        ) : (
          <span className={`${META} ml-auto`}>{brief.completed_at ? clockOf(brief.completed_at) : ''}</span>
        )}
      </div>
      {error ? (
        <p role="alert" className="text-[12.5px] text-accent-attention">
          {error}
        </p>
      ) : null}
    </article>
  )
}
