/**
 * Pieces the brief screens share (`B-278`): the numbered step heading of the report mocks,
 * and the status tag of the job-state cards. See docs/design/ReportResearch.dc.html.
 */
import type { ReactNode } from 'react'

import { isWaiting, STATUS_LABEL, type Brief } from '../../lib/briefs'

export const LABEL = 'font-mono text-[9px] font-medium uppercase tracking-[var(--tracking-label)] text-text-faint'
export const META = 'font-mono text-[10.5px] tabular-nums text-text-faint'
export const ACTION =
  'font-mono text-[11px] text-accent-graph hover:underline disabled:text-text-faint disabled:no-underline'

export function Step({ n, title, note }: { n: number; title: string; note?: ReactNode }) {
  return (
    <div className="flex items-center gap-3">
      <span className="flex size-[22px] shrink-0 items-center justify-center border border-line font-mono text-[11px] text-text-faint">
        {n}
      </span>
      <h2 className="text-[16px] font-semibold tracking-[-0.004em] text-text">{title}</h2>
      {note ? <span className="ml-auto hidden font-mono text-[10.5px] text-text-faint sm:inline">{note}</span> : null}
    </div>
  )
}

export function Divider() {
  return <div className="h-px bg-line/70" />
}

/** The tag in a card's corner: filled while running, outlined otherwise, amber when stuck. */
export function StatusTag({ brief }: { brief: Pick<Brief, 'status' | 'error'> }) {
  const waiting = isWaiting(brief)
  const label = waiting ? 'Waiting' : STATUS_LABEL[brief.status]
  const tone =
    waiting || brief.status === 'failed'
      ? 'border-accent-attention-deep text-accent-attention'
      : brief.status === 'researching'
        ? 'border-accent-graph-deep text-accent-graph'
        : brief.status === 'done'
          ? 'border-accent-graph-deep bg-accent-graph-deep/25 text-accent-graph'
          : 'border-line-strong text-text-muted'
  return (
    <span
      data-status={waiting ? 'waiting' : brief.status}
      className={`shrink-0 border px-1.5 py-[3px] font-mono text-[9px] uppercase tracking-[var(--tracking-label)] ${tone}`}
    >
      {waiting ? '† ' : ''}
      {label}
    </span>
  )
}

export function Stat({
  label,
  value,
  sub,
  warn = false,
}: {
  label: string
  value: ReactNode
  sub?: ReactNode
  warn?: boolean
}) {
  return (
    <div className="flex min-w-0 flex-col gap-1.5">
      <span className={LABEL}>{label}</span>
      <span className={`font-mono text-[18px] tabular-nums ${warn ? 'text-accent-attention' : 'text-text'}`}>
        {value}
      </span>
      {sub ? <span className="font-mono text-[10px] text-text-faint">{sub}</span> : null}
    </div>
  )
}
