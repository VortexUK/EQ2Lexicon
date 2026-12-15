/**
 * buildClassOptions — the grouped class-filter dropdown for the rankings page.
 * Pure-function tests: "All classes" first, then per-archetype an
 * "All <archetype>s" selectable row followed by its classes, in canonical
 * archetype order.
 *
 * Also renders the page to cover the Progression view: switching in and out,
 * no per-boss fetch while it shows, and the throwing-setSearchParams case.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, useLocation } from 'react-router-dom'

import RankingsPage, { buildClassOptions } from './RankingsPage'

const ARCHETYPE = new Map<string, string>([
  ['Berserker', 'Fighter'],
  ['Guardian', 'Fighter'],
  ['Templar', 'Priest'],
  ['Wizard', 'Mage'],
  ['Assassin', 'Scout'],
])
const archetypeOf = (c: string) => ARCHETYPE.get(c)

describe('buildClassOptions', () => {
  it('returns only "All classes" when no classes are present', () => {
    expect(buildClassOptions([], archetypeOf)).toEqual([{ value: '', label: 'All classes' }])
  })

  it('groups classes under selectable archetypes in canonical order', () => {
    const opts = buildClassOptions(['Wizard', 'Templar', 'Guardian', 'Berserker'], archetypeOf)

    // "All classes" first, ungrouped.
    expect(opts[0]).toEqual({ value: '', label: 'All classes' })

    // Archetype order is Fighter → Priest → Scout → Mage (Scout absent here).
    expect(opts.slice(1)).toEqual([
      { value: 'Fighter', label: 'All Fighters', group: 'Fighters' },
      { value: 'Berserker', label: 'Berserker', group: 'Fighters' },
      { value: 'Guardian', label: 'Guardian', group: 'Fighters' },
      { value: 'Priest', label: 'All Priests', group: 'Priests' },
      { value: 'Templar', label: 'Templar', group: 'Priests' },
      { value: 'Mage', label: 'All Mages', group: 'Mages' },
      { value: 'Wizard', label: 'Wizard', group: 'Mages' },
    ])
  })

  it('buckets classes with no known archetype under "Other" (last)', () => {
    const opts = buildClassOptions(['Wizard', 'Mystery'], archetypeOf)
    const values = opts.map(o => o.value)
    // Mage group precedes the catch-all Other group.
    expect(values).toEqual(['', 'Mage', 'Wizard', 'Other', 'Mystery'])
    expect(opts.find(o => o.value === 'Mystery')?.group).toBe('Others')
  })
})

// ── Progression view ─────────────────────────────────────────────────────────
// Invented zone, boss and guild names throughout.

const FILTERS = {
  scopes: [{ key: 'raid', label: 'Raids', zones: [{ zone: 'Vault of Ashen Reeds', bosses: ['Skorrimand'], expansion: 'TSO' }] }],
  raid_expansions: [{ short: 'TSO', name: 'The Shadow Odyssey' }],
  default_expansion: 'TSO',
}
const PROGRESSION = {
  expansion: 'TSO',
  expansions: [{ short: 'TSO', name: 'The Shadow Odyssey' }],
  zones: [{ zone: 'Vault of Ashen Reeds', bosses_total: 9 }],
  specials_total: 0,
  scoring: { top: 100, floor: 50, days: 14, step: 'hour' },
  guilds: [{
    rank: 1, guild_name: 'Lanternwick Compact', points: 300, server_firsts: 1,
    zone_kills: { 'Vault of Ashen Reeds': 3 }, specials_killed: 0, kills: [],
  }],
}
const BOARD = {
  rows: [{
    kind: 'character', encounter_id: 7, percentile: 99, size: 24, started_at: 1765000000, name: 'Brisolde',
    guild_name: null, level: 80, cls: 'Wizard', score: 12345, duration_s: 200, ilvl: 300,
  }],
  classes: ['Wizard'],
  total: 1,
}

function stubRankingsFetch() {
  const fn = vi.fn(async (url: string) => {
    const path = new URL(url, 'http://localhost').pathname
    const body =
      path === '/api/rankings/filters' ? FILTERS
      : path === '/api/rankings/progression' ? PROGRESSION
      : path === '/api/rankings' ? BOARD
      : []
    return { ok: true, status: 200, json: async () => body }
  })
  vi.stubGlobal('fetch', fn as unknown as typeof fetch)
  return fn
}

const boardCalls = (fn: ReturnType<typeof stubRankingsFetch>) =>
  fn.mock.calls.filter(([u]) => new URL(u, 'http://localhost').pathname === '/api/rankings').length

function LocationProbe() {
  return <span data-testid="search">{useLocation().search}</span>
}

const ZONE_URL = '/rankings?size=raid&zone=Vault+of+Ashen+Reeds&boss=Skorrimand'

describe('RankingsPage progression view', () => {
  beforeEach(() => vi.restoreAllMocks())

  it('switches to the progression board and back to a raid', async () => {
    const fetchMock = stubRankingsFetch()
    render(<MemoryRouter initialEntries={[ZONE_URL]}><RankingsPage /><LocationProbe /></MemoryRouter>)
    expect(await screen.findByText('Brisolde')).toBeInTheDocument()

    await userEvent.click(screen.getByRole('button', { name: 'Progression' }))
    expect(await screen.findByRole('link', { name: 'Lanternwick Compact' })).toBeInTheDocument()
    expect(screen.queryByText('Brisolde')).not.toBeInTheDocument()
    // The metric/boss/class bar is gone.
    expect(screen.queryByRole('button', { name: /Damage \(DPS\)/ })).not.toBeInTheDocument()
    expect(screen.getByTestId('search').textContent).toContain('view=progression')
    expect(fetchMock).toHaveBeenCalledWith('/api/rankings/progression?xpac=TSO', expect.any(Object))

    // Picking a raid zone leaves the view.
    await userEvent.click(screen.getByRole('button', { name: /^Raids/ }))
    await userEvent.click(await screen.findByRole('button', { name: 'Vault of Ashen Reeds' }))
    expect(await screen.findByText('Brisolde')).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'Lanternwick Compact' })).not.toBeInTheDocument()
    expect(screen.getByTestId('search').textContent).not.toContain('view=progression')
  })

  it('does not fetch the per-boss board while the progression view is seeded from the URL', async () => {
    const fetchMock = stubRankingsFetch()
    render(<MemoryRouter initialEntries={[`${ZONE_URL}&view=progression`]}><RankingsPage /></MemoryRouter>)
    expect(await screen.findByRole('link', { name: 'Lanternwick Compact' })).toBeInTheDocument()
    expect(boardCalls(fetchMock)).toBe(0)
  })

  it('switches the scoring system, mirrors it in the URL and drops it on the default', async () => {
    const fetchMock = stubRankingsFetch()
    render(<MemoryRouter initialEntries={['/rankings?view=progression']}><RankingsPage /><LocationProbe /></MemoryRouter>)
    expect(await screen.findByRole('link', { name: 'Lanternwick Compact' })).toBeInTheDocument()
    expect(screen.getByTestId('search').textContent).not.toContain('scoring')

    await userEvent.click(screen.getByRole('button', { name: 'By place' }))
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith('/api/rankings/progression?xpac=TSO&scoring=place', expect.any(Object)),
    )
    expect(screen.getByTestId('search').textContent).toContain('scoring=place')

    await userEvent.click(screen.getByRole('button', { name: 'By time' }))
    await waitFor(() => expect(screen.getByTestId('search').textContent).not.toContain('scoring'))
  })

  it('seeds place scoring from the URL', async () => {
    const fetchMock = stubRankingsFetch()
    render(<MemoryRouter initialEntries={['/rankings?view=progression&scoring=place']}><RankingsPage /></MemoryRouter>)
    expect(await screen.findByRole('link', { name: 'Lanternwick Compact' })).toBeInTheDocument()
    expect(fetchMock).toHaveBeenCalledWith('/api/rankings/progression?xpac=TSO&scoring=place', expect.any(Object))
  })

  it('keeps responding when setSearchParams throws a SecurityError', async () => {
    vi.resetModules()
    vi.doMock('react-router-dom', async () => {
      const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom')
      const throwingSet = () => { throw new DOMException('History API quota exhausted', 'SecurityError') }
      return { ...actual, useSearchParams: () => [new URLSearchParams(), throwingSet] as const }
    })
    stubRankingsFetch()
    const { default: ThrowingRankingsPage } = await import('./RankingsPage')
    const { MemoryRouter: Router } = await import('react-router-dom')
    render(<Router><ThrowingRankingsPage /></Router>)
    await userEvent.click(screen.getByRole('button', { name: 'Progression' }))
    expect(await screen.findByRole('link', { name: 'Lanternwick Compact' })).toBeInTheDocument()
    await waitFor(() => expect(screen.getByRole('button', { name: 'Progression' })).toHaveAttribute('aria-pressed', 'true'))
    // The scoring tabs still switch with the URL write failing.
    await userEvent.click(screen.getByRole('button', { name: 'By place' }))
    await waitFor(() => expect(screen.getByRole('button', { name: 'By place' })).toHaveClass('border-gold'))
    vi.doUnmock('react-router-dom')
  })
})
