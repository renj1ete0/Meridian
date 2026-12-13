/**
 * The briefs client (tasks B-276–B-278, ADR 0028). Mirrors `meridian_core/schemas/briefs.py`;
 * `tests/briefs.test.tsx` fails if a field is added on one side only. Not `brief.ts`, which
 * writes Ask's answer as a Markdown brief (`B-206`). See docs/features/briefs.md.
 */
import { ApiError, describeDetail } from './api'
import type { ChatCitation, ChatNode } from './chat'
import { dayOf, startOfDayIso } from './time'

export type BriefStatus = 'pending' | 'queued' | 'running' | 'done' | 'failed' | 'researching' | 'stopped'

export interface BriefDrafter {
  agent_id: string
  cost_tier: string | null
  availability: string
}

export interface BriefCoverage {
  passages: number
  capped: boolean
  sources: number
  by_tier: Record<string, number>
  newest_by_tier: Record<string, string>
  stale: { tier: string; newest: string; factor: number; half_life_days: number } | null
  overlaps: [string, number][]
  degraded: boolean
  topic: string
  queries: string[]
  drafter: BriefDrafter | null
}

export interface BriefProgress {
  sources: number
  added: number
  by_tier: Record<string, number>
  added_by_tier: Record<string, number>
  stale_tier: string | null
  stale_newest: string | null
}

export interface Brief {
  job_id: number
  question: string | null
  topic: string | null
  status: BriefStatus
  research_until: string | null
  requested_by: string | null
  created_at: string | null
  completed_at: string | null
  error: string | null
  coverage_snapshot: Record<string, unknown> | null
  produced_by: string | null
  model: string | null
  progress: BriefProgress | null
}

export interface BriefDraft extends Brief {
  draft: string | null
  citations: ChatCitation[] | null
  nodes: ChatNode[] | null
  input_tokens: number | null
  output_tokens: number | null
}

export const COVERAGE_FIELDS = [
  'passages',
  'capped',
  'sources',
  'by_tier',
  'newest_by_tier',
  'stale',
  'overlaps',
  'degraded',
  'topic',
  'queries',
  'drafter',
] as const
export const DRAFTER_FIELDS = ['agent_id', 'cost_tier', 'availability'] as const
export const PROGRESS_FIELDS = ['sources', 'added', 'by_tier', 'added_by_tier', 'stale_tier', 'stale_newest'] as const
export const BRIEF_FIELDS = [
  'job_id',
  'question',
  'topic',
  'status',
  'research_until',
  'requested_by',
  'created_at',
  'completed_at',
  'error',
  'coverage_snapshot',
  'produced_by',
  'model',
  'progress',
] as const
export const DRAFT_FIELDS = ['draft', 'citations', 'nodes', 'input_tokens', 'output_tokens'] as const

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response
  try {
    response = await fetch(path, { ...init, headers: { accept: 'application/json', ...init?.headers } })
  } catch (cause) {
    if (cause instanceof DOMException && cause.name === 'AbortError') throw cause
    throw new ApiError(0, 'The API is unreachable. Check it is running.')
  }
  if (!response.ok) {
    let detail: unknown
    try {
      detail = (await response.json())?.detail
    } catch {
      detail = undefined
    }
    throw new ApiError(response.status, describeDetail(detail, response.status))
  }
  return (await response.json()) as T
}

function post<T>(path: string, body?: unknown): Promise<T> {
  return call<T>(path, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
}

export function getBriefs(init?: RequestInit): Promise<{ briefs: Brief[] }> {
  return call('/api/explore/briefs', init)
}

export function getBrief(jobId: number, init?: RequestInit): Promise<BriefDraft> {
  return call(`/api/explore/briefs/${jobId}`, init)
}

export function briefCoverage(question: string, init?: RequestInit): Promise<BriefCoverage> {
  return call('/api/admin/briefs/coverage', {
    ...init,
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ question }),
  })
}

export function startBrief(body: {
  question: string
  until: string
  queries?: string[]
  topic?: string
}): Promise<Brief> {
  return post('/api/admin/briefs', body)
}

export function draftBriefNow(jobId: number): Promise<Brief> {
  return post(`/api/admin/briefs/${jobId}/draft-now`)
}

export function extendBrief(jobId: number, until: string): Promise<Brief> {
  return post(`/api/admin/briefs/${jobId}/extend`, { until })
}

export function stopBrief(jobId: number): Promise<Brief> {
  return post(`/api/admin/briefs/${jobId}/stop`)
}

// --------------------------------------------------------------------------
// Links
// --------------------------------------------------------------------------

export function briefHref(jobId: number): string {
  return `/briefs/${jobId}`
}

/** The form, with a question already in it (Ask's "Research further"). */
export function newBriefHref(question?: string): string {
  return question ? `/briefs/new?q=${encodeURIComponent(question)}` : '/briefs/new'
}

export function questionOf(search: string): string {
  return new URLSearchParams(search).get('q') ?? ''
}

// --------------------------------------------------------------------------
// Deadlines
// --------------------------------------------------------------------------

/** The hour of day, in the display zone, a brief's date falls on: morning, ready to read. */
export const DEADLINE_HOUR = 9

/** 09:00 in the display zone on a calendar day (`YYYY-MM-DD`), as an instant. */
export function deadlineOn(day: string): string {
  return new Date(new Date(startOfDayIso(day)).getTime() + DEADLINE_HOUR * 3_600_000).toISOString()
}

/** 09:00 on the day `days` from now, in the display zone. */
export function deadlineIn(days: number, now: Date = new Date()): string {
  return deadlineOn(dayOf(new Date(now.getTime() + days * 86_400_000)))
}

/** The first day a date may be picked: research needs a day, so the day after tomorrow. */
export function earliestDay(now: Date = new Date()): string {
  return dayOf(new Date(now.getTime() + 2 * 86_400_000))
}

/** "day 3 of 7": how far through its window a brief is, counted in whole days. */
export function dayOfWindow(brief: Pick<Brief, 'created_at' | 'research_until'>, now: Date = new Date()) {
  if (!brief.created_at || !brief.research_until) return null
  const start = new Date(brief.created_at).getTime()
  const end = new Date(brief.research_until).getTime()
  const total = Math.max(1, Math.round((end - start) / 86_400_000))
  const day = Math.min(total, Math.max(1, Math.floor((now.getTime() - start) / 86_400_000) + 1))
  return { day, total, fraction: Math.min(1, Math.max(0, (now.getTime() - start) / (end - start || 1))) }
}

// --------------------------------------------------------------------------
// Words
// --------------------------------------------------------------------------

/** Tier names as the mocks abbreviate them, in the order they are listed. */
export const TIER_SHORT: Record<string, string> = {
  peer_reviewed: 'peer',
  preprint: 'preprint',
  government: 'gov',
  institutional: 'inst',
  press: 'press',
  informal: 'informal',
}
const TIER_ORDER = Object.keys(TIER_SHORT)

/** `peer 2 · gov 3 · inst 4 · press 5`, in tier order, zeros left out. */
export function tierLine(byTier: Record<string, number>): string {
  const rank = (t: string) => (TIER_ORDER.includes(t) ? TIER_ORDER.indexOf(t) : TIER_ORDER.length)
  return Object.entries(byTier)
    .filter(([, n]) => n > 0)
    .sort(([a], [b]) => rank(a) - rank(b) || a.localeCompare(b))
    .map(([t, n]) => `${TIER_SHORT[t] ?? t.replace('_', ' ')} ${n}`)
    .join(' · ')
}

export const STATUS_LABEL: Record<BriefStatus, string> = {
  researching: 'Researching',
  queued: 'Drafting',
  running: 'Drafting',
  pending: 'Queued',
  done: 'Ready',
  failed: 'Failed',
  stopped: 'Stopped',
}

/** A brief that is queued with a reason is waiting for a model, not drafting. */
export function isWaiting(brief: Pick<Brief, 'status' | 'error'>): boolean {
  return brief.status === 'queued' && brief.error !== null
}

/**
 * The draft split where the server joined them: the coverage note it wrote from counts,
 * then the model's text. A draft without the note is all body.
 */
export function splitDraft(draft: string): { note: string | null; body: string } {
  const match = /^\*\*Coverage note\.\*\*\s*([\s\S]*?)(?:\n{2,}([\s\S]*))?$/.exec(draft.trim())
  if (!match) return { note: null, body: draft }
  return { note: match[1]!.trim(), body: (match[2] ?? '').trim() }
}

export type Block =
  { kind: 'heading'; text: string } | { kind: 'list'; items: string[] } | { kind: 'paragraph'; text: string }

/**
 * The few Markdown shapes a draft is asked for: `##` headings, `-` lists, paragraphs. Anything
 * else stays a paragraph as written; a draft is read, not rendered as a document.
 */
export function blocksOf(markdown: string): Block[] {
  const out: Block[] = []
  for (const raw of markdown.split(/\n{2,}/)) {
    const lines = raw.split('\n').filter((l) => l.trim() !== '')
    if (lines.length === 0) continue
    let rest = lines
    const heading = /^#{1,4}\s+(.*)$/.exec(rest[0]!.trim())
    if (heading) {
      out.push({ kind: 'heading', text: heading[1]!.trim() })
      rest = rest.slice(1)
      if (rest.length === 0) continue
    }
    if (rest.every((l) => /^\s*[-*]\s+/.test(l))) {
      out.push({ kind: 'list', items: rest.map((l) => l.replace(/^\s*[-*]\s+/, '').trim()) })
    } else {
      out.push({ kind: 'paragraph', text: rest.join(' ').trim() })
    }
  }
  return out
}

/**
 * The draft as a Markdown file to take away: the question, the draft as written (its `[n]`
 * markers kept), then each cited passage's source with a link back to it in this corpus.
 */
export function draftMarkdown(brief: BriefDraft, origin: string, drafted: string): string {
  const lines = [`# ${brief.question ?? `Brief ${brief.job_id}`}`, '']
  lines.push(`_Drafted ${drafted}${brief.model ? ` by ${brief.model}` : ''}. A starting point, not a finding._`, '')
  lines.push((brief.draft ?? '').trim(), '')
  const cited = brief.citations ?? []
  if (cited.length > 0) {
    lines.push('## Sources', '')
    for (const c of cited) {
      const tier = TIER_SHORT[c.source_tier] ? c.source_tier.replace('_', ' ') : c.source_tier
      lines.push(
        `[${c.n}] ${c.title ?? c.url}. ${c.url} (${tier}). ${origin}/sources/${c.source_id}?passage=${c.chunk_id}`,
      )
    }
    lines.push('')
  }
  return lines.join('\n')
}
