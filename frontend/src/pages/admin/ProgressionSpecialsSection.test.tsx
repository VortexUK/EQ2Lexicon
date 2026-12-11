/**
 * ProgressionSpecialsSection — admin list/add/remove of progression specials
 * and their hand-recorded kills. A small in-memory fake stands in for the
 * /api/admin/progression routes; every name is invented.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

import { fmtLocalDateTimeSeconds, fmtUtcDateTimeSeconds } from '../../formatters'
import { ProgressionSpecialsSection } from './ProgressionSpecialsSection'

interface Kill {
  id: number; guild_name: string; killed_at: number; note: string | null
  recorded_by_name?: string | null; can_remove?: boolean
}
interface Special {
  id: number; name: string; expansion_short: string; points_top: number; points_floor: number
  created_by_name?: string | null; shadowed?: boolean; kills: Kill[]
}

const META = {
  expansion: 'TSO',
  expansions: [{ short: 'RoK', name: 'Rise of Kunark' }, { short: 'TSO', name: 'The Shadow Odyssey' }],
  zones: [],
  specials_total: 0,
  scoring: { top: 100, floor: 50, days: 14, step: 'hour' },
  guilds: [],
}

type Call = { url: string; method: string; body: unknown }

/** `manage`: the list's can_manage_specials; null leaves the field out (older API). */
function fakeServer(initial: Special[], manage: boolean | null = true) {
  let specials: Special[] = structuredClone(initial)
  let nextId = 100
  const calls: Call[] = []
  const reply = (status: number, body: unknown) => ({ ok: status < 300, status, json: async () => body })

  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET'
    const body = init?.body ? JSON.parse(String(init.body)) : undefined
    calls.push({ url, method, body })
    const path = new URL(url, 'http://localhost').pathname

    if (path === '/api/rankings/progression') return reply(200, META)
    if (path === '/api/guilds/search') return reply(200, { results: [{ name: 'Thistledown Accord' }], total: 1 })
    if (path === '/api/admin/progression/specials' && method === 'GET') return reply(200, manage === null ? { specials } : { specials, can_manage_specials: manage })
    if (path === '/api/admin/progression/specials' && method === 'POST') {
      if (specials.some(s => s.name === body.name)) return reply(409, { detail: `${body.name} already exists.` })
      const s: Special = { id: nextId++, kills: [], ...body }
      specials = [...specials, s]
      return reply(200, s)
    }
    let m = /^\/api\/admin\/progression\/specials\/(\d+)\/kills$/.exec(path)
    if (m && method === 'POST') {
      const k: Kill = { id: nextId++, note: null, ...body }
      specials = specials.map(s => (s.id === Number(m![1]) ? { ...s, kills: [...s.kills, k] } : s))
      return reply(200, k)
    }
    m = /^\/api\/admin\/progression\/specials\/(\d+)$/.exec(path)
    if (m && method === 'DELETE') {
      specials = specials.filter(s => s.id !== Number(m![1]))
      return reply(200, { ok: true })
    }
    m = /^\/api\/admin\/progression\/kills\/(\d+)$/.exec(path)
    if (m && method === 'DELETE') {
      specials = specials.map(s => ({ ...s, kills: s.kills.filter(k => k.id !== Number(m![1])) }))
      return reply(200, { ok: true })
    }
    return reply(404, { detail: 'not found' })
  })
  vi.stubGlobal('fetch', fn as unknown as typeof fetch)
  return calls
}

const SPECIAL: Special = {
  id: 1, name: 'Harrowgaunt the Wakeless', expansion_short: 'TSO', points_top: 120, points_floor: 60,
  created_by_name: 'Curator Wrenna',
  kills: [{ id: 11, guild_name: 'Embercairn Watch', killed_at: 1765000000, note: 'contested pull', recorded_by_name: 'Curator Wrenna' }],
}

function renderSection(admin = false) {
  return render(<MemoryRouter><ProgressionSpecialsSection admin={admin} /></MemoryRouter>)
}

beforeEach(() => {
  vi.restoreAllMocks()
  vi.spyOn(window, 'confirm').mockReturnValue(true)
})

describe('ProgressionSpecialsSection', () => {
  it('lists specials with their values and recorded kills', async () => {
    fakeServer([SPECIAL])
    renderSection()
    expect(await screen.findByText('Harrowgaunt the Wakeless')).toBeInTheDocument()
    expect(screen.getByText('120 → 60 points')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Embercairn Watch' })).toBeInTheDocument()
    expect(screen.getByText('contested pull')).toBeInTheDocument()
    // Kill time to the second, and who added / recorded what.
    expect(screen.getByText(fmtLocalDateTimeSeconds(1765000000))).toBeInTheDocument()
    expect(screen.getByText('added by Curator Wrenna')).toBeInTheDocument()
    expect(screen.getByText('recorded by Curator Wrenna')).toBeInTheDocument()
    // The expansion select is filled from the progression endpoint, defaulting to its expansion.
    await waitFor(() => expect((screen.getByLabelText('Expansion') as HTMLSelectElement).value).toBe('TSO'))
    expect(screen.getByRole('option', { name: 'Rise of Kunark' })).toBeInTheDocument()
  })

  it('adds a special with the default points', async () => {
    const calls = fakeServer([])
    renderSection()
    expect(await screen.findByText('No specials defined.')).toBeInTheDocument()
    await waitFor(() => expect((screen.getByLabelText('Expansion') as HTMLSelectElement).value).toBe('TSO'))
    fireEvent.change(screen.getByLabelText('Special name'), { target: { value: 'Velmora Underhusk' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add special' }))

    expect(await screen.findByText('Velmora Underhusk')).toBeInTheDocument()
    expect(screen.getByText('Added Velmora Underhusk.')).toBeInTheDocument()
    const post = calls.find(c => c.method === 'POST' && c.url === '/api/admin/progression/specials')
    expect(post?.body).toEqual({ name: 'Velmora Underhusk', expansion_short: 'TSO', points_top: 100, points_floor: 50 })
  })

  it('shows the server detail on a 409', async () => {
    fakeServer([SPECIAL])
    renderSection()
    await screen.findByText('Harrowgaunt the Wakeless')
    await waitFor(() => expect((screen.getByLabelText('Expansion') as HTMLSelectElement).value).toBe('TSO'))
    fireEvent.change(screen.getByLabelText('Special name'), { target: { value: 'Harrowgaunt the Wakeless' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add special' }))
    expect(await screen.findByText('Harrowgaunt the Wakeless already exists.')).toBeInTheDocument()
  })

  it('records a kill at the chosen local time to the second, with guild suggestions', async () => {
    const calls = fakeServer([{ ...SPECIAL, kills: [] }])
    renderSection()
    await screen.findByText('Harrowgaunt the Wakeless')

    const guild = screen.getByLabelText('Guild name')
    fireEvent.change(guild, { target: { value: 'Thi' } })
    // The debounced search fills the datalist.
    await waitFor(() => expect(document.querySelector('datalist option[value="Thistledown Accord"]')).not.toBeNull())
    expect(calls.some(c => c.url === '/api/guilds/search?name=Thi')).toBe(true)

    fireEvent.change(guild, { target: { value: 'Thistledown Accord' } })
    fireEvent.change(screen.getByLabelText('Kill date'), { target: { value: '2026-11-03T21:14:05' } })
    expect(screen.getByText(`= ${fmtUtcDateTimeSeconds(new Date(2026, 10, 3, 21, 14, 5).getTime() / 1000)} UTC`)).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('Kill note'), { target: { value: 'witnessed' } })
    fireEvent.click(screen.getByRole('button', { name: 'Record kill' }))

    expect(await screen.findByRole('link', { name: 'Thistledown Accord' })).toBeInTheDocument()
    const post = calls.find(c => c.method === 'POST' && c.url.endsWith('/specials/1/kills'))
    expect(post?.body).toEqual({
      guild_name: 'Thistledown Accord',
      killed_at: new Date(2026, 10, 3, 21, 14, 5).getTime() / 1000,
      note: 'witnessed',
    })
  })

  it("blocks removing a kill of the curator's own guild", async () => {
    fakeServer([{ ...SPECIAL, kills: [{ ...SPECIAL.kills[0], can_remove: false }] }])
    renderSection()
    await screen.findByText('Embercairn Watch')
    expect(screen.getByRole('button', { name: "Remove Embercairn Watch's kill" })).toBeDisabled()
    expect(screen.getByText('You are in this guild, so another curator or an admin must remove this.')).toBeInTheDocument()
  })

  it('removes a kill and a special', async () => {
    const calls = fakeServer([SPECIAL])
    renderSection()
    await screen.findByText('Embercairn Watch')

    fireEvent.click(screen.getByRole('button', { name: "Remove Embercairn Watch's kill" }))
    await waitFor(() => expect(screen.queryByText('Embercairn Watch')).not.toBeInTheDocument())
    expect(calls.some(c => c.method === 'DELETE' && c.url === '/api/admin/progression/kills/11')).toBe(true)

    fireEvent.click(screen.getByRole('button', { name: 'Remove special Harrowgaunt the Wakeless' }))
    expect(await screen.findByText('No specials defined.')).toBeInTheDocument()
    expect(calls.some(c => c.method === 'DELETE' && c.url === '/api/admin/progression/specials/1')).toBe(true)
  })

  it('hides adding and removing specials from a curator, who still records and removes kills', async () => {
    fakeServer([SPECIAL], false)
    renderSection()
    await screen.findByText('Harrowgaunt the Wakeless')
    expect(screen.queryByLabelText('Special name')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Add special' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Remove special Harrowgaunt the Wakeless' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Record kill' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: "Remove Embercairn Watch's kill" })).toBeEnabled()
  })

  it('falls back to the admin flag when the list has no can_manage_specials', async () => {
    fakeServer([SPECIAL], null)
    const { unmount } = renderSection(false)
    await screen.findByText('Harrowgaunt the Wakeless')
    expect(screen.queryByRole('button', { name: 'Add special' })).not.toBeInTheDocument()
    unmount()

    fakeServer([SPECIAL], null)
    renderSection(true)
    await screen.findByText('Harrowgaunt the Wakeless')
    expect(screen.getByRole('button', { name: 'Add special' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Remove special Harrowgaunt the Wakeless' })).toBeInTheDocument()
  })

  it('marks a special that is now a listed boss', async () => {
    fakeServer([SPECIAL, { ...SPECIAL, id: 2, name: 'Quillmaw the Drowned', kills: [], shadowed: true }])
    renderSection()
    await screen.findByText('Quillmaw the Drowned')
    expect(screen.getAllByText('Now a listed boss: ignored on the board')).toHaveLength(1)
  })
})
