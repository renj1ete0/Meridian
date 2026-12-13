import { briefHref } from '../lib/briefs'
import { onInternalClick } from '../lib/route'
import { NOTIFICATION_KINDS, clock, countsByKind, dayHeading, kindOf, type NotificationKind } from '../lib/status'
import { DAGGER } from '../ui/Contested'
import type { NotificationItem } from '../lib/api'

/**
 * What happened while nobody was looking (tasks P6-08, P6-27; spec §12.5, §13.3;
 * design-system.md §8, `Notifications.dc.html`): filterable by kind, never by read state.
 * See docs/features/web-app.md#notifications.
 */

export interface NotificationsPanelProps {
  /** The newest rows, as the API listed them. Every count on a filter is of these. */
  notifications: readonly NotificationItem[]
  /** Every row the server holds, by type: only how many there are in all (`B-240`). */
  countsByType: Readonly<Record<string, number>>
  /** The kind shown, or null for all of them. */
  active?: NotificationKind | null
  onFilter?: (kind: NotificationKind | null) => void
  /** Injected so day headings are testable. */
  now?: Date
}

const KIND_LABEL: Record<NotificationKind, string> = {
  jobs: 'Jobs',
  approvals: 'Approvals',
  alerts: 'Alerts',
}

/** One row's kind, in the singular, for its meta line. */
const KIND_SINGULAR: Record<NotificationKind, string> = {
  jobs: 'Job',
  approvals: 'Approval',
  alerts: 'Alert',
}

/** §4: concrete nouns. The type as a reader would say it. */
const TYPE_LABEL: Record<string, string> = {
  alert: 'condition',
  run_summary: 'run',
  job_complete: 'job',
  seed_proposal: 'seed sources',
  gazetteer_proposal: 'gazetteer',
  merge_adjudication: 'possible duplicate',
  steering_proposal: 'steering proposal',
}

/**
 * Where an alert is acted on, by its condition (`B-181`). A condition with no page to act
 * on (the disk) has no action rather than a link to a section that cannot help.
 */
export const ALERT_SECTION: Record<string, string | null> = {
  fetch_success_low: '/admin/crawl',
  no_recent_success: '/admin/crawl',
  queue_drained: '/admin/seeds',
  embedding_backlog: '/admin/crawl',
  disk_low: null,
}

/**
 * Where a row leads, when somewhere exists to act on it: the section that decides it, not
 * Admin's front page (`B-181`). A finished job has no page of its own yet, so it has no
 * action rather than a link to nowhere. Every type the database allows is listed, so a new
 * one fails a test until it is given a place.
 */
export const ACTION_FOR_TYPE: Record<string, (item: NotificationItem) => { label: string; href: string } | null> = {
  // `P6-38`: straight to the list where it can be accepted or rejected.
  steering_proposal: () => ({ label: 'Review', href: '/admin/proposals' }),
  seed_proposal: () => ({ label: 'Review', href: '/admin/seeds' }),
  gazetteer_proposal: () => ({ label: 'Review', href: '/admin/gazetteer' }),
  // Decided in Admin › Possible duplicates (`B-202`).
  merge_adjudication: () => ({ label: 'Decide', href: '/admin/duplicates' }),
  alert: (item) => {
    // A brief waiting for a model (`B-277`): its card says why.
    if (typeof item.payload?.report_id === 'number') return { label: 'Look', href: briefHref(item.payload.report_id) }
    const condition = item.payload?.condition
    const href = typeof condition === 'string' ? ALERT_SECTION[condition] : undefined
    return href ? { label: 'Look', href } : null
  },
  run_summary: () => ({ label: 'Run log', href: '/admin/runs' }),
  // A finished job has no page, except the graph audit's draw, which waits to be graded (`P7-10`),
  // and a brief's draft.
  job_complete: (item) => {
    if (item.payload?.job === 'graph-audit') return { label: 'Grade', href: '/admin/graph-audit' }
    // A brief's draft (`B-277`) has a page of its own.
    if (typeof item.payload?.report_id === 'number') return { label: 'Read', href: briefHref(item.payload.report_id) }
    return null
  },
}

function actionFor(item: NotificationItem): { label: string; href: string } | null {
  // Settled already (`B-182`): "Review" on a superseded proposal led to a list it was not in.
  if (item.settled) return null
  return ACTION_FOR_TYPE[item.notification_type]?.(item) ?? null
}

export function NotificationsPanel({
  notifications,
  countsByType,
  active = null,
  onFilter,
  now = new Date(),
}: NotificationsPanelProps) {
  // The filters count what is listed, so "Alerts 2" opens two rows and "All 50" fifty
  // (`B-240`); how many the server holds in all is said once, beside them.
  const totals = countsByKind(listedByType(notifications))
  const all = notifications.length
  const held = Math.max(
    all,
    Object.values(countsByType).reduce((sum, n) => sum + n, 0),
  )
  const shown =
    active === null ? notifications : notifications.filter((item) => kindOf(item.notification_type) === active)

  // Grouped by local day, in the order the API returns them (newest first).
  const days: Array<{ heading: string; items: NotificationItem[] }> = []
  for (const item of shown) {
    const heading = dayHeading(item.created_at, now)
    const last = days[days.length - 1]
    if (last && last.heading === heading) last.items.push(item)
    else days.push({ heading, items: [item] })
  }

  return (
    <section aria-labelledby="notifications-heading" className="flex flex-col">
      <header className="flex items-center gap-3 border-b border-line px-[18px] py-3.5">
        <h2 id="notifications-heading" className="font-sans text-[14.5px] font-semibold leading-tight text-text">
          Notifications
        </h2>
      </header>

      {all > 0 ? (
        <div className="border-b border-line px-[18px] py-3">
          <div className="inline-flex border border-line" role="group" aria-label="Filter by type">
            <FilterButton on={active === null} onClick={() => onFilter?.(null)}>
              All {all}
            </FilterButton>
            {NOTIFICATION_KINDS.map((kind) => (
              <FilterButton
                key={kind}
                on={active === kind}
                attention={kind === 'alerts' && totals.alerts > 0}
                onClick={() => onFilter?.(kind)}
              >
                {KIND_LABEL[kind]} {totals[kind]}
              </FilterButton>
            ))}
          </div>
          {held > all ? (
            <p data-role="listed" className="mt-2 font-mono text-[10px] text-text-faint">
              The newest {all} of {held.toLocaleString('en')}.
            </p>
          ) : null}
        </div>
      ) : null}

      {shown.length === 0 ? (
        <p className="px-[18px] py-5 text-[length:var(--text-small)] leading-[var(--leading-small)] text-text-muted">
          {all === 0
            ? 'Nothing recorded. Alerts are written when a condition has been true long enough to matter, so an empty panel is the system saying it has nothing to report.'
            : `No ${active === null ? '' : `${KIND_LABEL[active].toLowerCase()} `}among the recent notifications.`}
        </p>
      ) : (
        <div className="max-h-[min(560px,calc(100vh-140px))] overflow-y-auto">
          {days.map(({ heading, items }) => (
            <div key={heading}>
              <h3 className="border-b border-line/60 bg-ground/50 px-[18px] py-2 font-mono text-[9px] font-medium uppercase tracking-[var(--tracking-label)] text-text-faint">
                {heading}
              </h3>
              <ul>
                {items.map((item) => (
                  <Row key={item.notification_id} item={item} />
                ))}
              </ul>
            </div>
          ))}
        </div>
      )}

      <footer className="border-t border-line bg-ground/50 px-[18px] py-3 font-mono text-[10px] text-text-faint">
        The daily digest reads these same rows.
      </footer>
    </section>
  )
}

/** How many of the listed rows are of each type. */
function listedByType(notifications: readonly NotificationItem[]): Record<string, number> {
  const counts: Record<string, number> = {}
  for (const item of notifications) counts[item.notification_type] = (counts[item.notification_type] ?? 0) + 1
  return counts
}

function FilterButton({
  on,
  attention = false,
  onClick,
  children,
}: {
  on: boolean
  attention?: boolean
  onClick: () => void
  children: React.ReactNode
}) {
  return (
    <button
      type="button"
      aria-pressed={on}
      onClick={onClick}
      className={`border-r border-line px-[11px] py-1.5 font-sans text-[11.5px] last:border-r-0 ${
        on
          ? 'bg-surface-raised text-text'
          : attention
            ? 'text-accent-attention'
            : 'text-text-faint hover:text-text-muted'
      }`}
    >
      {children}
    </button>
  )
}

function Row({ item }: { item: NotificationItem }) {
  const kind = kindOf(item.notification_type)
  const alert = kind === 'alerts'
  const action = actionFor(item)

  return (
    <li
      data-kind={kind}
      className={`flex items-start gap-3 border-b border-line/60 px-[18px] py-[13px] ${
        alert ? 'bg-accent-attention-deep/15' : ''
      }`}
    >
      <span className="mt-px w-4 shrink-0 text-center" aria-hidden="true">
        {alert ? (
          // §8: alerts carry the brass tint and the dagger — the dagger as
          // text, so the row still reads as an alert with the colour gone.
          <span className="font-mono text-[14px] leading-[1.2] text-accent-attention">{DAGGER}</span>
        ) : (
          <KindGlyph kind={kind} />
        )}
      </span>

      <div className="flex min-w-0 grow flex-col gap-[5px]">
        <p className="text-[13px] leading-[1.45] text-text">
          {item.title}
          {alert ? <span className="sr-only"> (alert)</span> : null}
        </p>
        {item.body !== null ? (
          <p className="line-clamp-2 text-[12px] leading-[1.5] text-text-muted">{item.body}</p>
        ) : null}
        <p className={`font-mono text-[10px] ${alert ? 'text-accent-attention' : 'text-text-faint'}`}>
          {KIND_SINGULAR[kind]} · {TYPE_LABEL[item.notification_type] ?? item.notification_type} ·{' '}
          <time dateTime={item.created_at}>{clock(item.created_at)}</time>
          {/* Its body was written when it arrived; this is what became of it since. */}
          {item.settled ? <span className="text-text-muted"> · since {item.settled}</span> : null}
        </p>
      </div>

      {action ? (
        <a
          href={action.href}
          onClick={onInternalClick(action.href)}
          className={`shrink-0 font-mono text-[10.5px] ${alert ? 'text-accent-attention' : 'text-accent-graph'} hover:underline`}
        >
          {action.label}
        </a>
      ) : null}
    </li>
  )
}

/** The artboard's row glyphs: a sheet for jobs, a ring for approvals. */
function KindGlyph({ kind }: { kind: NotificationKind }) {
  return (
    <svg viewBox="0 0 24 24" width="16" height="16" fill="none" className="text-text-muted" focusable="false">
      {kind === 'approvals' ? (
        <circle cx="12" cy="12" r="8.4" stroke="currentColor" strokeWidth="1.6" />
      ) : (
        <rect x="5" y="2.6" width="14" height="18.8" rx="2" stroke="currentColor" strokeWidth="1.6" />
      )}
    </svg>
  )
}
