/**
 * New brief (`B-278`, ADR 0028): a question, what the corpus already holds on it, how long to
 * research it, and who drafts it. Matches docs/design/ReportResearch.dc.html. Starting needs
 * the permission that steers topics; reading the pre-flight does too, since it is the form.
 */
import { useEffect, useRef, useState } from 'react'

import { BUTTON_PRIMARY, BUTTON_SECONDARY, FIELD } from '../../admin/ui'
import { ApiError } from '../../lib/api'
import {
  briefCoverage,
  deadlineIn,
  deadlineOn,
  draftBriefNow,
  earliestDay,
  questionOf,
  startBrief,
  tierLine,
  type BriefCoverage,
} from '../../lib/briefs'
import { topicWords } from '../../lib/growth'
import { useMe } from '../../lib/me'
import { navigate } from '../../lib/route'
import { stampOf } from '../../lib/time'
import { Divider, LABEL, META, ACTION, Stat, Step } from './parts'

type Window = '3' | '7' | '14' | 'date'
const WINDOWS: { value: Window; label: string }[] = [
  { value: '3', label: '3 days' },
  { value: '7', label: '1 week' },
  { value: '14', label: '2 weeks' },
  { value: 'date', label: 'Pick a date' },
]

type Check =
  | { status: 'idle' }
  | { status: 'loading' }
  | { status: 'ready'; body: BriefCoverage; question: string }
  | { status: 'error'; message: string }

function messageOf(cause: unknown, fallback: string): string {
  return cause instanceof ApiError ? cause.message : fallback
}

export function NewBriefPage() {
  const { can } = useMe()
  const mayStart = can('topics.steer')
  const [question, setQuestion] = useState(() => questionOf(window.location.search))
  const [check, setCheck] = useState<Check>({ status: 'idle' })
  const [window_, setWindow] = useState<Window>('7')
  const [day, setDay] = useState(() => earliestDay())
  const [topic, setTopic] = useState('')
  const [queries, setQueries] = useState('')
  const [editing, setEditing] = useState<'topic' | 'queries' | null>(null)
  const [sending, setSending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const controller = useRef<AbortController | null>(null)

  function runCheck(text: string) {
    controller.current?.abort()
    const c = new AbortController()
    controller.current = c
    setCheck({ status: 'loading' })
    briefCoverage(text, { signal: c.signal })
      .then((body) => {
        setCheck({ status: 'ready', body, question: text })
        setTopic(body.topic)
        setQueries(body.queries.join('\n'))
      })
      .catch((cause: unknown) => {
        if (cause instanceof DOMException && cause.name === 'AbortError') return
        setCheck({ status: 'error', message: messageOf(cause, 'The corpus could not be searched.') })
      })
  }

  // A question carried in from Ask is checked straight away; a typed one waits for the button.
  useEffect(() => {
    if (question.trim() && mayStart) runCheck(question.trim())
    return () => controller.current?.abort()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const until = window_ === 'date' ? deadlineOn(day) : deadlineIn(Number(window_))
  const checked = check.status === 'ready' && check.question === question.trim() ? check.body : null
  const changed = check.status === 'ready' && check.question !== question.trim()
  const searchList = queries
    .split('\n')
    .map((q) => q.trim())
    .filter(Boolean)

  async function start(thenDraft: boolean) {
    if (!checked) return
    setSending(true)
    setError(null)
    try {
      const brief = await startBrief({ question: question.trim(), until, queries: searchList, topic: topic.trim() })
      if (thenDraft) await draftBriefNow(brief.job_id)
      navigate('/briefs')
    } catch (cause) {
      setError(messageOf(cause, 'The brief could not be started.'))
    } finally {
      setSending(false)
    }
  }

  return (
    <div className="mx-auto flex w-full max-w-[900px] flex-col gap-5 px-4 pb-24 pt-8 sm:px-6">
      <header className="flex flex-col gap-1.5">
        <h1 className="text-[27px] font-semibold leading-[1.15] tracking-[var(--tracking-display)] text-text">
          New brief
        </h1>
        <p className="max-w-[78ch] text-[13.5px] leading-[1.55] text-text-muted">
          Give it a question and a date. Until then the crawl leans toward the question; on the date it drafts from what
          the corpus holds, and says where the evidence is still thin.
        </p>
      </header>

      {!mayStart ? (
        <p role="note" className="border border-line bg-surface px-4 py-3 text-[13px] text-text-muted">
          Starting a brief steers the crawl, which needs the permission to steer topics. Ask an owner for it.
        </p>
      ) : null}

      <section aria-label="Scope" className="flex flex-col gap-3">
        <Step n={1} title="Scope" note="a question nothing covers yet" />
        <label className="flex flex-col gap-2">
          <span className={LABEL}>Question</span>
          <textarea
            value={question}
            rows={2}
            onChange={(event) => setQuestion(event.target.value)}
            placeholder="What do you want to know?"
            className="border border-line-strong bg-surface px-4 py-3 text-[13.5px] leading-[1.6] text-text placeholder:text-text-faint"
          />
        </label>
        <div className="flex items-center gap-3">
          <button
            type="button"
            disabled={!mayStart || question.trim().length < 10 || check.status === 'loading'}
            onClick={() => runCheck(question.trim())}
            className={BUTTON_SECONDARY}
          >
            {check.status === 'loading' ? 'Searching…' : checked ? 'Check again' : 'Check what is here'}
          </button>
          {changed ? <span className={META}>the question changed since it was checked</span> : null}
          {check.status === 'error' ? (
            <span role="alert" className="text-[12.5px] text-accent-attention">
              {check.message}
            </span>
          ) : null}
        </div>
      </section>

      {checked ? (
        <>
          <Divider />
          <Coverage body={checked} />
          <Divider />
          <section aria-label="Research until" className="flex flex-col gap-3">
            <Step n={3} title="Research until" note="the crawl leans toward it until then" />
            <div className="flex flex-wrap items-center gap-3.5">
              <div role="group" aria-label="How long" className="flex border border-line">
                {WINDOWS.map((option) => (
                  <button
                    key={option.value}
                    type="button"
                    aria-pressed={option.value === window_}
                    onClick={() => setWindow(option.value)}
                    className={`border-r border-line px-3.5 py-2 text-[12.5px] last:border-r-0 ${
                      option.value === window_ ? 'bg-surface-raised text-text' : 'text-text-muted hover:text-text'
                    }`}
                  >
                    {option.label}
                  </button>
                ))}
              </div>
              {window_ === 'date' ? (
                <input
                  type="date"
                  aria-label="Date"
                  value={day}
                  min={earliestDay()}
                  onChange={(event) => setDay(event.target.value)}
                  className={FIELD}
                />
              ) : null}
              <span className="font-mono text-[11.5px] text-text" data-deadline>
                {stampOf(until)}
              </span>
            </div>
            <div className="border border-line bg-surface">
              <Row label="New topic">
                {editing === 'topic' ? (
                  <input
                    aria-label="Topic name"
                    value={topic}
                    onChange={(event) => setTopic(event.target.value)}
                    className={`${FIELD} w-full font-mono`}
                  />
                ) : (
                  <span className="text-[12.5px] text-text">{topic}</span>
                )}
                <Edit on={editing === 'topic'} toggle={() => setEditing(editing === 'topic' ? null : 'topic')} />
              </Row>
              <Row label="Searches">
                {editing === 'queries' ? (
                  <textarea
                    aria-label="Searches, one per line"
                    value={queries}
                    rows={Math.max(2, searchList.length + 1)}
                    onChange={(event) => setQueries(event.target.value)}
                    className="w-full border border-line-strong bg-surface px-[11px] py-2 font-mono text-[11px] text-text"
                  />
                ) : (
                  <span className="font-mono text-[11px] leading-[1.6] text-text-muted">
                    {searchList.length ? searchList.join(' · ') : 'none: add one'}
                  </span>
                )}
                <Edit on={editing === 'queries'} toggle={() => setEditing(editing === 'queries' ? null : 'queries')} />
              </Row>
              <Row label="Boost">
                <span className="font-mono text-[11px] text-text-muted">×2 until the date</span>
              </Row>
              <Row label="After" last>
                <span className="text-[12.5px] text-text-muted">
                  The topic moves to maintenance: no more pull on the crawl, still a filter in Find.
                </span>
              </Row>
            </div>
          </section>
          <Divider />
          <section aria-label="Drafting" className="flex flex-col gap-3">
            <Step n={4} title="Drafting" note="on the date" />
            <Drafting body={checked} />
            <div className="flex flex-wrap items-center gap-3">
              <span className={META}>Progress on the Briefs page; the bell when it is ready.</span>
              <span className="ml-auto flex gap-2">
                <button type="button" onClick={() => navigate('/briefs')} className={BUTTON_SECONDARY}>
                  Cancel
                </button>
                <button
                  type="button"
                  disabled={!mayStart || sending || searchList.length === 0}
                  onClick={() => void start(true)}
                  className={BUTTON_SECONDARY}
                >
                  Draft now instead
                </button>
                <button
                  type="button"
                  disabled={!mayStart || sending || searchList.length === 0}
                  onClick={() => void start(false)}
                  className={BUTTON_PRIMARY}
                >
                  {sending ? 'Starting…' : 'Start brief'}
                </button>
              </span>
            </div>
            {error ? (
              <p role="alert" className="text-[13px] text-accent-attention">
                {error}
              </p>
            ) : null}
          </section>
        </>
      ) : null}
    </div>
  )
}

function Row({ label, children, last = false }: { label: string; children: React.ReactNode; last?: boolean }) {
  return (
    <div className={`flex items-baseline gap-3.5 px-[18px] py-[11px] ${last ? '' : 'border-b border-line/60'}`}>
      <span className={`${LABEL} w-[120px] shrink-0`}>{label}</span>
      <div className="flex min-w-0 grow items-baseline gap-3">{children}</div>
    </div>
  )
}

function Edit({ on, toggle }: { on: boolean; toggle: () => void }) {
  return (
    <button type="button" onClick={toggle} className={`${ACTION} ml-auto shrink-0`}>
      {on ? 'Done' : 'Edit'}
    </button>
  )
}

function Coverage({ body }: { body: BriefCoverage }) {
  const stale = body.stale
  const newest = stale
    ? { tier: stale.tier, date: stale.newest }
    : Object.entries(body.newest_by_tier)
        .sort(([, a], [, b]) => b.localeCompare(a))
        .map(([tier, date]) => ({ tier, date }))[0]
  return (
    <section aria-label="What is already here" className="flex flex-col gap-3">
      <Step n={2} title="What is already here" note="searched just now, before anything is crawled" />
      <div className="flex flex-wrap gap-x-[30px] gap-y-4 border border-line bg-surface px-[18px] py-4">
        <Stat
          label="Passages"
          value={`${body.passages.toLocaleString('en')}${body.capped ? '+' : ''}`}
          sub={body.degraded ? 'by words alone' : 'above the search floor'}
          warn={body.passages === 0}
        />
        <Stat label="Sources" value={body.sources.toLocaleString('en')} />
        <div className="flex min-w-0 flex-col gap-1.5">
          <span className={LABEL}>By kind</span>
          <span className="pt-1 font-mono text-[11px] tabular-nums text-text-muted">
            {tierLine(body.by_tier) || 'nothing yet'}
          </span>
        </div>
        {newest ? (
          <Stat
            label={`Newest ${newest.tier.replace('_', '-')}`}
            value={newest.date.slice(0, 7)}
            sub={stale ? `past its ${Math.round((stale.half_life_days / 365) * 10) / 10}-year half-life` : undefined}
            warn={stale !== null}
          />
        ) : null}
      </div>
      {body.overlaps.length > 0 ? (
        <div className="flex flex-wrap items-center gap-2.5">
          <span className={`${LABEL} mr-1`}>Overlaps</span>
          {body.overlaps.map(([name, n], i) => (
            <span
              key={name}
              className="border border-line bg-surface-raised px-2 py-1 font-mono text-[10.5px] text-text-muted"
            >
              {topicWords(name)} · {n}
              {i === 0 ? ` source${n === 1 ? '' : 's'}` : ''}
            </span>
          ))}
          <span className="ml-auto font-mono text-[10.5px] text-text-faint">
            topics the matching sources already carry
          </span>
        </div>
      ) : null}
    </section>
  )
}

function Drafting({ body }: { body: BriefCoverage }) {
  const drafter = body.drafter
  if (!drafter) {
    return (
      <p
        role="note"
        className="border border-accent-attention-deep bg-accent-attention-deep/20 px-[18px] py-3.5 text-[13px] leading-[1.6] text-text"
      >
        <span className="font-semibold text-accent-attention">No model is set up to draft.</span> The brief can start;
        on its date it waits until an agent declares drafting (Admin → Agents), and says so in the bell.
      </p>
    )
  }
  const sleeps = drafter.availability === 'opportunistic'
  return (
    <div className="flex flex-wrap items-start gap-x-[30px] gap-y-4 border border-line bg-surface px-[18px] py-4">
      <Stat label="Model" value={drafter.agent_id} sub={sleeps ? 'on a machine that sleeps' : 'on demand'} />
      <Stat label="Cost" value={drafter.cost_tier === 'free' ? 'none' : (drafter.cost_tier ?? '—')} />
      {sleeps ? (
        <span className="max-w-[44ch] font-mono text-[10.5px] leading-[1.6] text-text-faint">
          If its machine is away on the date, the draft waits for it and says so in the bell.
        </span>
      ) : null}
    </div>
  )
}
