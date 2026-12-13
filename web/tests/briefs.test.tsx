/**
 * Briefs on the web (task B-278, ADR 0028).
 *
 * What matters: the client types are the DTOs' (neither side grows a field alone); the form
 * checks a question before it can start one, sends exactly the searches and topic shown, and
 * a date at 09:00 in the display zone; the list says what each brief is doing in its own
 * words; the draft separates the coverage note the server counted from the model's prose and
 * links every citation; a notification about a brief leads to it; Ask offers a brief only to
 * someone who may steer.
 */
// @vitest-environment jsdom
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { BriefPage } from '../src/explore/briefs/BriefPage'
import { BriefsPage, gainedLine, metaLine } from '../src/explore/briefs/BriefsPage'
import { NewBriefPage } from '../src/explore/briefs/NewBriefPage'
import { askedBefore } from '../src/explore/AskPanel'
import { ACTION_FOR_TYPE } from '../src/explore/NotificationsPanel'
import { sectionOf } from '../src/App'
import {
  BRIEF_FIELDS,
  COVERAGE_FIELDS,
  DRAFT_FIELDS,
  DRAFTER_FIELDS,
  PROGRESS_FIELDS,
  STATUS_LABEL,
  blocksOf,
  dayOfWindow,
  deadlineIn,
  deadlineOn,
  draftMarkdown,
  isWaiting,
  newBriefHref,
  splitDraft,
  tierLine,
  type Brief,
  type BriefCoverage,
  type BriefDraft,
} from '../src/lib/briefs'
import { parseRoute } from '../src/lib/route'
import { setDisplayZone } from '../src/lib/time'
import type { NotificationItem } from '../src/lib/api'
import type { ChatMessage } from '../src/lib/chat'

const REPO = join(process.cwd(), '..')
const SCHEMAS = join(REPO, 'packages/meridian_core/meridian_core/schemas')

function pydanticFields(file: string, className: string): string[] {
  const source = readFileSync(join(SCHEMAS, file), 'utf8')
  const start = source.indexOf(`class ${className}(`)
  if (start === -1) throw new Error(`${file} has no class ${className}`)
  const rest = source.slice(start)
  const end = rest.slice(1).search(/^class /m)
  const body = (end === -1 ? rest : rest.slice(0, end + 1)).replace(/"""[\s\S]*?"""/g, '')
  return [...body.matchAll(/^ {4}([a-z_][a-z0-9_]*)\s*:/gm)].map((m) => m[1]!)
}

const NOW = new Date('2026-12-13T09:00:00Z')

function brief(over: Partial<Brief> = {}): Brief {
  return {
    job_id: 7,
    question: 'Does shade change how far older residents walk to a stop?',
    topic: 'brief-shade-change-far-older-residents',
    status: 'researching',
    research_until: '2026-12-20T01:00:00Z',
    requested_by: 'someone',
    created_at: '2026-12-13T01:00:00Z',
    completed_at: null,
    error: null,
    coverage_snapshot: null,
    produced_by: null,
    model: null,
    progress: {
      sources: 41,
      added: 27,
      by_tier: { government: 6, press: 35 },
      added_by_tier: { government: 3, press: 24 },
      stale_tier: null,
      stale_newest: null,
    },
    ...over,
  }
}

function draft(over: Partial<BriefDraft> = {}): BriefDraft {
  return {
    ...brief({ status: 'done', completed_at: '2026-12-20T01:20:00Z', model: 'strata-iq3' }),
    draft:
      '**Coverage note.** Written from 38 matching passages in 14 sources (gov 3 · press 11).\n\n' +
      '## What the evidence supports\n\nShade lengthens accepted walks [1], **by about** a block [2].\n\n' +
      '## What is missing\n\n- No trial [9]\n- Nothing local',
    citations: [
      { n: 1, chunk_id: 11, source_id: 101, url: 'https://a.test', title: 'A', source_tier: 'government' },
      { n: 2, chunk_id: 12, source_id: 102, url: 'https://b.test', title: null, source_tier: 'press' },
    ],
    nodes: [{ ref: 1, entity_id: 5, name: 'Sheltered walkway', contested: true }],
    input_tokens: 9,
    output_tokens: 9,
    coverage_snapshot: {
      at_draft: { passages: 38, capped: false, sources: 14, by_tier: { government: 3, press: 11 }, stale: null },
    },
    ...over,
  }
}

function coverage(over: Partial<BriefCoverage> = {}): BriefCoverage {
  return {
    passages: 38,
    capped: false,
    sources: 14,
    by_tier: { press: 5, peer_reviewed: 2, government: 3, institutional: 4 },
    newest_by_tier: { press: '2024-02-01', government: '2023-01-01' },
    stale: { tier: 'press', newest: '2024-02-01', factor: 0.2, half_life_days: 365 },
    overlaps: [
      ['walkability', 9],
      ['transit-access', 6],
    ],
    degraded: false,
    topic: 'brief-shade-older-walk',
    queries: ['shade older walk stop', 'sheltered walkway older'],
    drafter: { agent_id: 'local-strata', cost_tier: 'free', availability: 'opportunistic' },
    ...over,
  }
}

function json(value: unknown, status = 200): Promise<Response> {
  return Promise.resolve(
    new Response(JSON.stringify(value), { status, headers: { 'content-type': 'application/json' } }),
  )
}

beforeEach(() => {
  setDisplayZone('Asia/Singapore')
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.useRealTimers()
  window.history.pushState({}, '', '/')
})

// --------------------------------------------------------------------------

describe('the client types match the DTOs', () => {
  it.each([
    ['BriefCoverageRead', COVERAGE_FIELDS],
    ['BriefDrafter', DRAFTER_FIELDS],
    ['BriefProgress', PROGRESS_FIELDS],
    ['BriefRead', BRIEF_FIELDS],
    ['BriefDraftRead', DRAFT_FIELDS],
  ])('%s', (name, fields) => {
    const parsed = pydanticFields('briefs.py', name)
    expect(parsed.length).toBeGreaterThan(2)
    expect([...fields].sort()).toEqual([...parsed].sort())
  })

  it('knows every status the database allows', () => {
    const source = readFileSync(join(REPO, 'packages/meridian_core/meridian_core/models/runs.py'), 'utf8')
    const match = /REPORT_STATUS = constrained\(([\s\S]*?)name=/.exec(source)
    const values = [...match![1]!.matchAll(/"([a-z_]+)"/g)].map((m) => m[1]!)
    expect(Object.keys(STATUS_LABEL).sort()).toEqual(values.sort())
  })
})

describe('routing', () => {
  it('has a list, a form and a page per brief, all in Explore', () => {
    expect(parseRoute('/briefs')).toEqual({ name: 'briefs' })
    expect(parseRoute('/briefs/new')).toEqual({ name: 'brief-new' })
    expect(parseRoute('/briefs/12')).toEqual({ name: 'brief', jobId: 12 })
    expect(parseRoute('/briefs/x').name).toBe('explore')
    expect(sectionOf(parseRoute('/briefs/12'))).toBe('explore')
    expect(newBriefHref('a & b?')).toBe('/briefs/new?q=a%20%26%20b%3F')
  })
})

describe('helpers', () => {
  it('puts a date at 09:00 in the display zone', () => {
    expect(deadlineOn('2026-12-20')).toBe('2026-12-20T01:00:00.000Z')
    expect(deadlineIn(7, NOW)).toBe('2026-12-20T01:00:00.000Z')
  })

  it('counts days through the window, clamped to it', () => {
    const b = brief()
    expect(dayOfWindow(b, new Date('2026-12-15T02:00:00Z'))).toMatchObject({ day: 3, total: 7 })
    expect(dayOfWindow(b, new Date('2027-01-30T00:00:00Z'))).toMatchObject({ day: 7, fraction: 1 })
    expect(dayOfWindow({ created_at: null, research_until: null })).toBeNull()
  })

  it('lists tiers in tier order, zeros left out', () => {
    expect(tierLine({ press: 5, peer_reviewed: 2, government: 0, mystery: 1, institutional: 4 })).toBe(
      'peer 2 · inst 4 · press 5 · mystery 1',
    )
  })

  it('tells a brief waiting for a model from one drafting', () => {
    expect(isWaiting(brief({ status: 'queued', error: 'no model' }))).toBe(true)
    expect(isWaiting(brief({ status: 'queued' }))).toBe(false)
    expect(isWaiting(brief({ status: 'done', error: 'x' }))).toBe(false)
  })

  it('says what the window gathered, before and after', () => {
    expect(gainedLine(brief())).toBe('+27 sources · 14 → 41 · gov 3 → 6')
    expect(gainedLine(brief({ progress: null }))).toBeNull()
  })

  it('says each state in its own words', () => {
    expect(metaLine(brief(), new Date('2026-12-15T02:00:00Z'))).toBe('day 3 of 7 · drafts 20 Dec, 09:00')
    expect(metaLine(brief({ status: 'queued', error: 'Waiting for a model to draft: asleep' }))).toContain('asleep')
    expect(metaLine(brief({ status: 'queued' }))).toContain('next wake')
  })

  it('splits the counted note from the model’s prose', () => {
    const { note, body } = splitDraft(draft().draft!)
    expect(note).toBe('Written from 38 matching passages in 14 sources (gov 3 · press 11).')
    expect(body.startsWith('## What the evidence supports')).toBe(true)
    expect(splitDraft('Just prose.')).toEqual({ note: null, body: 'Just prose.' })
  })

  it('reads headings, lists and paragraphs', () => {
    expect(blocksOf('## A\n\nsome\ntext\n\n- x\n- y\n\n### B\nunder')).toEqual([
      { kind: 'heading', text: 'A' },
      { kind: 'paragraph', text: 'some text' },
      { kind: 'list', items: ['x', 'y'] },
      { kind: 'heading', text: 'B' },
      { kind: 'paragraph', text: 'under' },
    ])
  })

  it('exports the draft with a way back to every cited passage', () => {
    const md = draftMarkdown(draft(), 'https://m.test', '2026-12-20 09:20')
    expect(md.startsWith('# Does shade')).toBe(true)
    expect(md).toContain('by strata-iq3')
    expect(md).toContain('[1] A. https://a.test (government). https://m.test/sources/101?passage=11')
    expect(md).toContain('[2] https://b.test. https://b.test (press).')
  })

  it('finds the question an answer replied to', () => {
    const m = (role: 'user' | 'assistant', text: string) => ({ role, text }) as ChatMessage
    expect(askedBefore([m('user', 'q1'), m('assistant', 'a1'), m('user', 'q2'), m('assistant', 'a2')], 3)).toBe('q2')
    expect(askedBefore([m('assistant', 'a')], 0)).toBeNull()
  })
})

describe('notifications about a brief', () => {
  const item = (type: string, payload: Record<string, unknown>) =>
    ({ notification_type: type, payload }) as unknown as NotificationItem

  it('lead to the brief, ready or waiting', () => {
    expect(ACTION_FOR_TYPE.job_complete!(item('job_complete', { report_id: 7 }))).toEqual({
      label: 'Read',
      href: '/briefs/7',
    })
    expect(ACTION_FOR_TYPE.alert!(item('alert', { report_id: 7 }))).toEqual({ label: 'Look', href: '/briefs/7' })
    expect(ACTION_FOR_TYPE.job_complete!(item('job_complete', { job: 'graph-audit' }))?.href).toBe('/admin/graph-audit')
  })
})

// --------------------------------------------------------------------------

describe('the form', () => {
  it('checks the question it was handed, then starts exactly what it shows', async () => {
    window.history.pushState({}, '', newBriefHref('Does shade change how far older residents walk?'))
    const calls: { url: string; body: unknown }[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string, init?: RequestInit) => {
        const body = init?.body ? JSON.parse(String(init.body)) : undefined
        calls.push({ url, body })
        if (url === '/api/admin/briefs/coverage') return json(coverage())
        if (url === '/api/admin/briefs') return json(brief(), 201)
        return json({})
      }),
    )
    await act(async () => {
      render(<NewBriefPage />)
    })

    expect(calls[0]).toEqual({
      url: '/api/admin/briefs/coverage',
      body: { question: 'Does shade change how far older residents walk?' },
    })
    expect(screen.getByText('38')).toBeTruthy()
    expect(screen.getByText('peer 2 · gov 3 · inst 4 · press 5')).toBeTruthy()
    expect(screen.getByText('past its 1-year half-life')).toBeTruthy()
    expect(screen.getByText('walkability · 9 sources')).toBeTruthy()
    expect(screen.getByText('local-strata')).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: '2 weeks' }))
    fireEvent.click(screen.getAllByRole('button', { name: 'Edit' })[1]!)
    fireEvent.change(screen.getByLabelText('Searches, one per line'), {
      target: { value: 'shade older walk stop\n\n  canopy bus stop  ' },
    })
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Start brief' }))
    })

    const start = calls.find((c) => c.url === '/api/admin/briefs')!
    expect(start.body).toMatchObject({
      question: 'Does shade change how far older residents walk?',
      queries: ['shade older walk stop', 'canopy bus stop'],
      topic: 'brief-shade-older-walk',
    })
    const until = new Date((start.body as { until: string }).until)
    expect(until.getUTCHours()).toBe(1) // 09:00 in Singapore
    expect(window.location.pathname).toBe('/briefs')
  })

  it('will not start on a question changed since it was checked', async () => {
    window.history.pushState({}, '', newBriefHref('Does shade change how far older residents walk?'))
    vi.stubGlobal(
      'fetch',
      vi.fn(() => json(coverage())),
    )
    await act(async () => {
      render(<NewBriefPage />)
    })
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Something else entirely, now?' } })
    expect(screen.getByText('the question changed since it was checked')).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Start brief' })).toBeNull()
  })

  it('says plainly when no model can draft', async () => {
    window.history.pushState({}, '', newBriefHref('Does shade change how far older residents walk?'))
    vi.stubGlobal(
      'fetch',
      vi.fn(() => json(coverage({ drafter: null }))),
    )
    await act(async () => {
      render(<NewBriefPage />)
    })
    expect(screen.getByText('No model is set up to draft.')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Start brief' })).toBeTruthy()
  })

  it('shows a refusal as the server wrote it', async () => {
    window.history.pushState({}, '', newBriefHref('Does shade change how far older residents walk?'))
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string) =>
        url.endsWith('/coverage') ? json(coverage()) : json({ detail: 'There is already a topic.' }, 422),
      ),
    )
    await act(async () => {
      render(<NewBriefPage />)
    })
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Start brief' }))
    })
    expect(screen.getByRole('alert').textContent).toContain('There is already a topic.')
  })
})

describe('the list', () => {
  it('shows each state, and acts on the brief it sits on', async () => {
    const calls: string[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string) => {
        calls.push(url)
        if (url === '/api/explore/briefs')
          return json({
            briefs: [
              brief(),
              brief({ job_id: 8, status: 'queued', error: 'Waiting for a model to draft: asleep' }),
              brief({ job_id: 9, status: 'done', completed_at: '2026-12-20T01:20:00Z', model: 'strata' }),
            ],
          })
        return json(brief())
      }),
    )
    await act(async () => {
      render(<BriefsPage />)
    })
    const tags = [...document.querySelectorAll('[data-status]')].map((e) => e.getAttribute('data-status'))
    expect(tags).toEqual(['researching', 'waiting', 'done'])
    expect(screen.getAllByText('+27 sources · 14 → 41 · gov 3 → 6')).toHaveLength(2) // not on the ready card
    expect(screen.getByRole('link', { name: 'Open draft' }).getAttribute('href')).toBe('/briefs/9')

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Draft now' }))
    })
    expect(calls).toContain('/api/admin/briefs/7/draft-now')
    expect(calls.filter((c) => c === '/api/explore/briefs')).toHaveLength(2)
  })
})

describe('the draft', () => {
  it('sets the counted note apart and links every citation it can', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(() => json(draft())),
    )
    await act(async () => {
      render(<BriefPage jobId={9} />)
    })
    const note = screen.getByRole('complementary', { name: 'Coverage note' })
    expect(note.textContent).toContain('38 matching passages')
    expect(screen.getByRole('heading', { name: 'What the evidence supports' })).toBeTruthy()
    const cites = screen.getAllByRole('link', { name: /^\[\d\]$/ })
    expect(cites.map((a) => a.getAttribute('href'))).toEqual(['/sources/101?passage=11', '/sources/102?passage=12'])
    expect(document.body.textContent).not.toContain('**')
    expect(document.body.textContent).toContain('No trial')
    expect(screen.getByRole('link', { name: /Sheltered walkway/ }).getAttribute('href')).toBe('/nodes/5')
  })

  it('says where a brief stands before its draft', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(() => json({ ...draft(), status: 'researching', draft: null })),
    )
    await act(async () => {
      render(<BriefPage jobId={7} />)
    })
    expect(document.body.textContent).toContain('The draft appears here on the date')
    expect(screen.queryByRole('complementary', { name: 'Coverage note' })).toBeNull()
  })

  it('says a missing brief is missing', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(() => json({ detail: 'no brief 4' }, 404)),
    )
    await act(async () => {
      render(<BriefPage jobId={4} />)
    })
    expect(screen.getByRole('alert').textContent).toContain('no brief 4')
  })
})
