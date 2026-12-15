/**
 * ProgressionBoard — the guild progression table on the Rankings page and
 * its per-zone hover panel. Stubs GET /api/rankings/progression; guild, zone
 * and boss names are invented.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { act, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'

import { fmtLocalDateTimeSeconds } from '../../formatters'
import ProgressionBoard, { fmtBehind } from './ProgressionBoard'
import { anchorPanel } from './KillsPopover'
import type { ProgressionResponse } from './types'

const HOLLOW = 'Hollow of Brambleglass'
const VEXMIRE = "Vexmire's Sunken Reliquary of the Ninth Tide"

const BOARD: ProgressionResponse = {
  expansion: 'TSO',
  expansions: [{ short: 'TSO', name: 'The Shadow Odyssey' }],
  zones: [
    { zone: HOLLOW, bosses_total: 2, bosses: ['Gorvax the Unlit', 'Selmira Thornwake'] },
    { zone: VEXMIRE, bosses_total: 4, bosses: ['Ondrel Saltglass', 'The Drowned Choir', 'Pelk Marrowtide', 'Ysolde Undertow'] },
  ],
  specials_total: 2,
  specials: [{ name: 'The Murk Tyrant' }, { name: 'Caskwyrm' }],
  scoring: { top: 100, floor: 50, days: 14, step: 'hour' },
  guilds: [
    {
      rank: 1, guild_name: 'Quillfern Vanguard', points: 1234, server_firsts: 3,
      zone_kills: { [HOLLOW]: 2, [VEXMIRE]: 1 },
      specials_killed: 1,
      zone_clears: { [HOLLOW]: { cleared_at: 1765100009, place: 1, behind_s: 0 } },
      kills: [
        { boss: 'Gorvax the Unlit', zone: HOLLOW, special: false, killed_at: 1765000007,
          behind_s: 0, place: 1, points: 100, encounter_id: 4321 },
        { boss: 'Selmira Thornwake', zone: HOLLOW, special: false, killed_at: 1765100009,
          behind_s: 47 * 60 + 12, place: 2, points: 98, encounter_id: null },
        { boss: 'The Drowned Choir', zone: VEXMIRE, special: false, killed_at: 1765300000,
          behind_s: 9, place: 2, points: 99, encounter_id: 77 },
        { boss: 'The Murk Tyrant', zone: null, special: true, killed_at: 1765200000,
          behind_s: 2 * 86400 + 4 * 3600 + 13 * 60 + 5, place: 3, points: 81, encounter_id: null },
      ],
    },
    {
      rank: 2, guild_name: 'Order of Tallowmere', points: 640, server_firsts: 0,
      zone_kills: { [HOLLOW]: 2 }, specials_killed: 0,
      zone_clears: { [HOLLOW]: { cleared_at: 1765400000, place: 3, behind_s: 86400 + 2 * 3600 + 3 * 60 + 11 } },
      kills: [],
    },
  ],
}

function mockFetch(body: unknown, ok = true, status = 200) {
  const fn = vi.fn(async () => ({ ok, status, json: async () => body }))
  vi.stubGlobal('fetch', fn as unknown as typeof fetch)
  return fn
}

function renderBoard(xpac?: string) {
  return render(<MemoryRouter><ProgressionBoard xpac={xpac} /></MemoryRouter>)
}

const rowOf = (guild: string) => screen.getByRole('link', { name: guild }).closest('tr') as HTMLElement
const cell = (guild: string, zone: string) => screen.getByRole('button', { name: new RegExp(`^${guild} — ${zone.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}:`) })
const panel = () => screen.getByRole('dialog')

beforeEach(() => vi.restoreAllMocks())

describe('ProgressionBoard table', () => {
  it('renders a row per guild with a killed/total column per zone, specials, points and server firsts', async () => {
    const fetchMock = mockFetch(BOARD)
    renderBoard('TSO')
    const link = await screen.findByRole('link', { name: 'Quillfern Vanguard' })
    expect(link.getAttribute('href')).toBe('/guild/Quillfern%20Vanguard')

    const headers = screen.getAllByRole('columnheader').map(h => h.textContent)
    expect(headers).toEqual(['Rank', 'Guild', HOLLOW, VEXMIRE, 'Specials', 'Points', 'Server firsts'])
    expect(screen.getByRole('columnheader', { name: /Vexmire/ })).toHaveAttribute('title', VEXMIRE)

    const first = within(rowOf('Quillfern Vanguard'))
    expect(first.getByText('2/2')).toHaveClass('text-gold') // completed zone
    expect(first.getByText('1/4')).not.toHaveClass('text-gold')
    expect(first.getByText('1/2')).toBeInTheDocument()
    expect(first.getByText('1,234')).toBeInTheDocument()

    // A zone missing from zone_kills counts as 0 and is muted.
    const second = within(rowOf('Order of Tallowmere'))
    expect(second.getByText('0/4')).toHaveClass('text-text-muted')
    expect(second.getByText('0/2')).toHaveClass('text-text-muted')

    expect(screen.getByText('100 points for the server first, falling each hour to 50 from day 14.')).toBeInTheDocument()
    expect(fetchMock).toHaveBeenCalledWith('/api/rankings/progression?xpac=TSO', expect.any(Object))
    // No expandable rows any more.
    expect(screen.queryByRole('button', { name: /kills for/ })).not.toBeInTheDocument()
  })

  it('hides the Specials column when there are no specials and keeps the day rule without a step', async () => {
    mockFetch({ ...BOARD, specials_total: 0, scoring: { top: 100, floor: 50, days: 14 } })
    renderBoard('TSO')
    await screen.findByText('Quillfern Vanguard')
    expect(screen.queryByRole('columnheader', { name: 'Specials' })).not.toBeInTheDocument()
    expect(screen.getByText(/100 points for a kill within a day of the server first, falling to 50 from day 14\./)).toBeInTheDocument()
  })

  it('shows no scoring tabs unless the page handles the switch', async () => {
    mockFetch(BOARD)
    renderBoard('TSO')
    await screen.findByText('Quillfern Vanguard')
    expect(screen.queryByRole('button', { name: 'By place' })).not.toBeInTheDocument()
  })

  it('asks for place scoring, explains it and reports a tab click', async () => {
    const fetchMock = mockFetch({
      ...BOARD,
      scoring: { mode: 'place', modes: ['time', 'place'], top: 100, floor: 10, step_points: 10 },
    })
    const onScoring = vi.fn()
    render(<MemoryRouter><ProgressionBoard xpac="TSO" scoring="place" onScoring={onScoring} /></MemoryRouter>)
    await screen.findByText('Quillfern Vanguard')
    expect(fetchMock).toHaveBeenCalledWith('/api/rankings/progression?xpac=TSO&scoring=place', expect.any(Object))
    expect(
      screen.getByText('100 points for the first guild to kill a boss, 10 fewer for each place after, never less than 10.'),
    ).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'By place' })).toHaveClass('border-gold')
    expect(screen.getByRole('button', { name: 'By time' })).not.toHaveClass('border-gold')
    await userEvent.click(screen.getByRole('button', { name: 'By time' }))
    expect(onScoring).toHaveBeenCalledWith('time')
  })

  it('keeps the tabs on screen while the board loads', () => {
    vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})) as unknown as typeof fetch)
    render(<MemoryRouter><ProgressionBoard scoring="time" onScoring={() => {}} /></MemoryRouter>)
    expect(screen.getByText('Loading…')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'By place' })).toBeInTheDocument()
  })

  it('omits xpac when none is selected', async () => {
    const fetchMock = mockFetch(BOARD)
    renderBoard()
    await screen.findByText('Quillfern Vanguard')
    expect(fetchMock).toHaveBeenCalledWith('/api/rankings/progression', expect.any(Object))
  })

  it('shows the empty state when no guild has a kill', async () => {
    mockFetch({ ...BOARD, guilds: [] })
    renderBoard('TSO')
    expect(await screen.findByText('No kills recorded for this expansion yet.')).toBeInTheDocument()
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
  })

  it('shows an error when the board fails to load', async () => {
    mockFetch({ detail: 'Unknown expansion' }, false, 400)
    renderBoard('XYZ')
    expect(await screen.findByText(/Couldn't load the progression board: Unknown expansion/)).toBeInTheDocument()
  })
})

describe('ProgressionBoard zone panel', () => {
  it('opens on hover with one row per boss in zone order, muting the unkilled', async () => {
    mockFetch(BOARD)
    renderBoard('TSO')
    await screen.findByText('Quillfern Vanguard')
    const c = cell('Quillfern Vanguard', VEXMIRE)
    expect(c).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()

    await userEvent.hover(c)
    expect(c).toHaveAttribute('aria-expanded', 'true')
    expect(c).toHaveAttribute('aria-describedby', panel().id)
    const p = within(panel())
    expect(p.getByText(VEXMIRE)).toBeInTheDocument()
    const rows = p.getAllByRole('row').slice(1)
    expect(rows.map(r => r.firstChild?.textContent)).toEqual(['Ondrel Saltglass', 'The Drowned Choir', 'Pelk Marrowtide', 'Ysolde Undertow'])
    // Killed row: time to the second, gap and place, points, parse link.
    expect(rows[1]).not.toHaveClass('text-text-muted')
    expect(within(rows[1]).getByText(fmtLocalDateTimeSeconds(1765300000))).toBeInTheDocument()
    expect(within(rows[1]).getByText('9s (#2)')).toBeInTheDocument()
    expect(within(rows[1]).getByRole('link', { name: 'Parse' })).toHaveAttribute('href', '/parse/77')
    // Unkilled rows are muted with dashes.
    expect(rows[0]).toHaveClass('text-text-muted')
    expect(within(rows[0]).getAllByText('—')).toHaveLength(3)
  })

  it('opens on keyboard focus and closes on Escape', async () => {
    mockFetch(BOARD)
    renderBoard('TSO')
    await screen.findByText('Quillfern Vanguard')
    const c = cell('Quillfern Vanguard', HOLLOW)
    act(() => c.focus())
    expect(within(panel()).getByText('Server first')).toBeInTheDocument()
    expect(within(panel()).getByText('47m 12s (#2)')).toBeInTheDocument()
    expect(within(panel()).getByRole('link', { name: 'Parse' })).toHaveAttribute('href', '/parse/4321')

    await userEvent.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(c).toHaveAttribute('aria-expanded', 'false')
  })

  it('Enter moves focus to the first link, Tab past the last returns to the cell, Escape from inside returns and closes', async () => {
    mockFetch(BOARD)
    renderBoard('TSO')
    await screen.findByText('Quillfern Vanguard')
    const c = cell('Quillfern Vanguard', HOLLOW)
    act(() => c.focus())
    await userEvent.keyboard('{Enter}')
    const parse = within(panel()).getByRole('link', { name: 'Parse' })
    expect(parse).toHaveFocus()

    // The only link is also the last: Tab goes back to the cell, panel stays open.
    await userEvent.tab()
    expect(c).toHaveFocus()
    expect(screen.getByRole('dialog')).toBeInTheDocument()

    await userEvent.keyboard('{ArrowDown}')
    expect(within(panel()).getByRole('link', { name: 'Parse' })).toHaveFocus()
    await userEvent.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(c).toHaveFocus()
    expect(c).toHaveAttribute('aria-expanded', 'false')
  })

  it('Shift+Tab from the first link returns to the cell', async () => {
    mockFetch(BOARD)
    renderBoard('TSO')
    await screen.findByText('Quillfern Vanguard')
    const c = cell('Quillfern Vanguard', HOLLOW)
    act(() => c.focus())
    await userEvent.keyboard('{ArrowDown}')
    expect(within(panel()).getByRole('link', { name: 'Parse' })).toHaveFocus()
    await userEvent.tab({ shift: true })
    expect(c).toHaveFocus()
  })

  it('a panel with no links takes focus itself', async () => {
    mockFetch(BOARD)
    renderBoard('TSO')
    await screen.findByText('Quillfern Vanguard')
    const c = cell('Order of Tallowmere', VEXMIRE)
    act(() => c.focus())
    await userEvent.keyboard('{Enter}')
    expect(panel()).toHaveFocus()
    await userEvent.tab()
    expect(c).toHaveFocus()
  })

  it('Enter on a closed cell opens it and moves focus in', async () => {
    mockFetch(BOARD)
    renderBoard('TSO')
    await screen.findByText('Quillfern Vanguard')
    const c = cell('Quillfern Vanguard', HOLLOW)
    act(() => c.focus())
    await userEvent.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    await userEvent.keyboard('{Enter}')
    expect(within(panel()).getByRole('link', { name: 'Parse' })).toHaveFocus()
  })

  it('keeps only one panel open and opens on click for touch', async () => {
    mockFetch(BOARD)
    renderBoard('TSO')
    await screen.findByText('Quillfern Vanguard')
    await userEvent.click(cell('Quillfern Vanguard', HOLLOW))
    await userEvent.click(cell('Order of Tallowmere', VEXMIRE))
    expect(screen.getAllByRole('dialog')).toHaveLength(1)
    expect(within(panel()).getByText(VEXMIRE)).toBeInTheDocument()
    // A 0-kill cell still opens, every row muted.
    const rows = within(panel()).getAllByRole('row').slice(1)
    expect(rows).toHaveLength(4)
    rows.forEach(r => expect(r).toHaveClass('text-text-muted'))
  })

  it('shows the server-first zone clear line', async () => {
    mockFetch(BOARD)
    renderBoard('TSO')
    await screen.findByText('Quillfern Vanguard')
    await userEvent.hover(cell('Quillfern Vanguard', HOLLOW))
    const line = within(panel()).getByText(/^Server first zone clear/)
    expect(line).toHaveTextContent(`Server first zone clear · ${fmtLocalDateTimeSeconds(1765100009)}`)
    expect(line).toHaveClass('text-gold')
  })

  it('shows a later zone clear with its place and gap', async () => {
    mockFetch(BOARD)
    renderBoard('TSO')
    await screen.findByText('Quillfern Vanguard')
    await userEvent.hover(cell('Order of Tallowmere', HOLLOW))
    expect(within(panel()).getByText(/^Zone clear #3/)).toHaveTextContent(
      `Zone clear #3 · ${fmtLocalDateTimeSeconds(1765400000)} · 1d 2h 03m 11s behind`,
    )
  })

  it('says Not cleared with the count when the zone is not cleared, or zone_clears is missing', async () => {
    const { zone_clears: _drop, ...noClears } = BOARD.guilds[0]
    mockFetch({ ...BOARD, guilds: [noClears, BOARD.guilds[1]] })
    renderBoard('TSO')
    await screen.findByText('Quillfern Vanguard')
    await userEvent.hover(cell('Quillfern Vanguard', VEXMIRE))
    const line = within(panel()).getByText('Not cleared (1/4)')
    expect(line).toHaveClass('text-text-muted')
    await userEvent.hover(cell('Quillfern Vanguard', HOLLOW))
    expect(within(panel()).getByText('Not cleared (2/2)')).toBeInTheDocument()
  })

  it('lists the specials in the Specials panel, with no clear line', async () => {
    mockFetch(BOARD)
    renderBoard('TSO')
    await screen.findByText('Quillfern Vanguard')
    await userEvent.hover(cell('Quillfern Vanguard', 'Specials'))
    const p = within(panel())
    const rows = p.getAllByRole('row').slice(1)
    expect(rows.map(r => r.firstChild?.textContent)).toEqual(['The Murk Tyrant', 'Caskwyrm'])
    expect(p.getByText('2d 4h 13m 05s (#3)')).toBeInTheDocument()
    expect(rows[1]).toHaveClass('text-text-muted')
    expect(p.queryByText(/cleared|zone clear/i)).not.toBeInTheDocument()
  })

  it('falls back to the guild kills in the zone when bosses are absent', async () => {
    mockFetch({ ...BOARD, zones: BOARD.zones.map(({ bosses: _b, ...z }) => z), specials: undefined })
    renderBoard('TSO')
    await screen.findByText('Quillfern Vanguard')
    await userEvent.hover(cell('Quillfern Vanguard', VEXMIRE))
    const rows = within(panel()).getAllByRole('row').slice(1)
    expect(rows.map(r => r.firstChild?.textContent)).toEqual(['The Drowned Choir'])
    await userEvent.hover(cell('Order of Tallowmere', VEXMIRE))
    expect(within(panel()).getByText('No kills recorded.')).toBeInTheDocument()
  })
})

describe('fmtBehind', () => {
  it('says Server first for place 1', () => {
    expect(fmtBehind({ place: 1, behind_s: 0 })).toBe('Server first')
  })
  it('shows the gap and the place otherwise', () => {
    expect(fmtBehind({ place: 2, behind_s: 47 * 60 + 12 })).toBe('47m 12s (#2)')
    expect(fmtBehind({ place: 2, behind_s: 9 })).toBe('9s (#2)')
  })
})

describe('anchorPanel', () => {
  const rect = { left: 100, right: 160, top: 300, bottom: 330 }
  it('hangs under the cell, left-aligned', () => {
    expect(anchorPanel(rect, 200, 100, 1000, 800)).toEqual({ left: 100, top: 330 })
  })
  it('flips left near the right edge and up near the bottom', () => {
    expect(anchorPanel({ left: 900, right: 960, top: 700, bottom: 730 }, 200, 150, 1000, 800)).toEqual({ left: 760, top: 550 })
  })
  it('never goes off the left edge', () => {
    expect(anchorPanel({ left: 10, right: 40, top: 0, bottom: 20 }, 500, 50, 300, 800).left).toBe(8)
  })
})
