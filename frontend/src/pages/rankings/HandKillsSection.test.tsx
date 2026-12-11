/**
 * HandKillsSection — kills a curator records by hand, for a raid boss or a
 * special. Every route is stubbed; all names are invented.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'

import { fmtUtcDateTimeSeconds } from '../../formatters'
import { HandKillsSection } from './HandKillsSection'
import type { HandKill } from './types'

const TARGETS = [
  { kind: 'boss', zone: 'Hollow of Brambleglass', boss: 'Gorvax the Unlit' },
  { kind: 'special', special_id: 5, name: 'The Murk Tyrant' },
]

function stub(initial: HandKill[]) {
  let kills = [...initial]
  const calls: { url: string; method: string; body?: unknown }[] = []
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const u = new URL(url, 'http://localhost')
    const method = init?.method ?? 'GET'
    calls.push({ url, method, body: init?.body ? JSON.parse(String(init.body)) : undefined })
    const reply = (status: number, body: unknown) => ({ ok: status < 300, status, json: async () => body })
    if (u.pathname === '/api/rankings/progression') {
      return reply(200, { expansion: 'TSO', expansions: [{ short: 'RoK', name: 'Rise of Kunark' }, { short: 'TSO', name: 'The Shadow Odyssey' }] })
    }
    if (u.pathname === '/api/rankings/progression/submit-options') return reply(200, { guilds: [], expansion: 'TSO', targets: TARGETS })
    if (u.pathname === '/api/guilds/search') return reply(200, { results: [{ name: 'Thistledown Accord' }], total: 1 })
    if (u.pathname === '/api/admin/progression/kills' && method === 'GET') return reply(200, { kills })
    if (u.pathname === '/api/admin/progression/kills' && method === 'POST') {
      const b = JSON.parse(String(init!.body))
      const k: HandKill = {
        id: 70, guild_name: b.guild_name, killed_at: b.killed_at, note: b.note,
        special_id: b.special_id ?? null, special_name: b.special_id ? 'The Murk Tyrant' : null,
        zone: b.zone ?? null, boss: b.boss ?? null,
      }
      kills = [...kills, k]
      return reply(200, k)
    }
    const m = /^\/api\/admin\/progression\/kills\/(\d+)$/.exec(u.pathname)
    if (m && method === 'DELETE') {
      kills = kills.filter(k => k.id !== Number(m[1]))
      return reply(200, { ok: true })
    }
    return reply(404, { detail: 'not found' })
  })
  vi.stubGlobal('fetch', fn as unknown as typeof fetch)
  return calls
}

const KILL: HandKill = {
  id: 61, guild_name: 'Embercairn Watch', killed_at: 1765000000, note: 'no parse uploaded',
  special_id: null, special_name: null, zone: 'Hollow of Brambleglass', boss: 'Gorvax the Unlit',
}

const renderSection = () => render(<MemoryRouter><HandKillsSection /></MemoryRouter>)

beforeEach(() => {
  vi.restoreAllMocks()
  vi.spyOn(window, 'confirm').mockReturnValue(true)
})
afterEach(() => vi.unstubAllGlobals())

describe('HandKillsSection', () => {
  it('lists recorded kills and removes one', async () => {
    const calls = stub([KILL])
    renderSection()
    expect(await screen.findByRole('link', { name: 'Embercairn Watch' })).toBeInTheDocument()
    expect(screen.getByText('no parse uploaded')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: "Remove Embercairn Watch's kill of Gorvax the Unlit" }))
    expect(await screen.findByText('No kills recorded by hand.')).toBeInTheDocument()
    expect(calls.some(c => c.method === 'DELETE' && c.url === '/api/admin/progression/kills/61')).toBe(true)
  })

  it('records a raid-boss kill with zone, boss and the time to the second', async () => {
    const calls = stub([])
    renderSection()
    await screen.findByText('No kills recorded by hand.')
    await waitFor(() => expect(screen.getByRole('option', { name: 'Gorvax the Unlit' })).toBeInTheDocument())
    expect(calls.some(c => c.url === '/api/rankings/progression/submit-options?xpac=TSO')).toBe(true)

    await userEvent.selectOptions(screen.getByLabelText('Boss'), 'Gorvax the Unlit')
    const guild = screen.getByLabelText('Guild name')
    fireEvent.change(guild, { target: { value: 'Thi' } })
    await waitFor(() => expect(document.querySelector('datalist option[value="Thistledown Accord"]')).not.toBeNull())
    fireEvent.change(guild, { target: { value: 'Thistledown Accord' } })
    fireEvent.change(screen.getByLabelText('Killed at'), { target: { value: '2026-11-03T21:14:05' } })
    expect(screen.getByText(`= ${fmtUtcDateTimeSeconds(new Date(2026, 10, 3, 21, 14, 5).getTime() / 1000)} UTC`)).toBeInTheDocument()
    expect(screen.getByText(/^Enter the time in your own local time/)).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Record kill' }))

    expect(await screen.findByRole('link', { name: 'Thistledown Accord' })).toBeInTheDocument()
    const post = calls.find(c => c.method === 'POST')
    expect(post?.body).toEqual({
      zone: 'Hollow of Brambleglass', boss: 'Gorvax the Unlit', guild_name: 'Thistledown Accord',
      killed_at: new Date(2026, 10, 3, 21, 14, 5).getTime() / 1000, note: null,
    })
  })

  it('records a special kill by special_id', async () => {
    const calls = stub([])
    renderSection()
    await waitFor(() => expect(screen.getByRole('option', { name: 'The Murk Tyrant' })).toBeInTheDocument())
    await userEvent.selectOptions(screen.getByLabelText('Boss'), 'The Murk Tyrant')
    fireEvent.change(screen.getByLabelText('Guild name'), { target: { value: 'Order of Tallowmere' } })
    fireEvent.change(screen.getByLabelText('Killed at'), { target: { value: '2026-11-03T21:14' } })
    await userEvent.type(screen.getByLabelText('Note'), 'event kill')
    await userEvent.click(screen.getByRole('button', { name: 'Record kill' }))
    await waitFor(() => expect(calls.some(c => c.method === 'POST')).toBe(true))
    expect(calls.find(c => c.method === 'POST')?.body).toEqual({
      special_id: 5, guild_name: 'Order of Tallowmere',
      killed_at: new Date(2026, 10, 3, 21, 14, 0).getTime() / 1000, note: 'event kill',
    })
    expect(await screen.findByText('Special')).toBeInTheDocument()
  })

  it('shows who recorded a kill, and blocks removing one from the curator\'s own guild', async () => {
    stub([
      { ...KILL, recorded_by_name: 'Curator Wrenna' },
      { ...KILL, id: 62, guild_name: 'Saltglass Company', can_remove: false },
    ])
    renderSection()
    expect(await screen.findByText('recorded by Curator Wrenna')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: "Remove Embercairn Watch's kill of Gorvax the Unlit" })).toBeEnabled()
    expect(screen.getByRole('button', { name: "Remove Saltglass Company's kill of Gorvax the Unlit" })).toBeDisabled()
    expect(screen.getByText('You are in this guild, so another curator or an admin must remove this.')).toBeInTheDocument()
  })

  it('shows a 403 detail when the server refuses a removal', async () => {
    const calls = stub([KILL])
    const realFetch = globalThis.fetch
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'DELETE') {
        calls.push({ url, method: 'DELETE' })
        return { ok: false, status: 403, json: async () => ({ detail: 'You cannot remove a kill of your own guild.' }) }
      }
      return realFetch(url, init)
    }) as unknown as typeof fetch)
    renderSection()
    await userEvent.click(await screen.findByRole('button', { name: "Remove Embercairn Watch's kill of Gorvax the Unlit" }))
    expect(await screen.findByText('You cannot remove a kill of your own guild.')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Embercairn Watch' })).toBeInTheDocument()
  })

  it('keeps Record disabled until guild, boss and time are set', async () => {
    stub([])
    renderSection()
    await waitFor(() => expect(screen.getByRole('option', { name: 'Gorvax the Unlit' })).toBeInTheDocument())
    const record = screen.getByRole('button', { name: 'Record kill' })
    expect(record).toBeDisabled()
    await userEvent.selectOptions(screen.getByLabelText('Boss'), 'Gorvax the Unlit')
    fireEvent.change(screen.getByLabelText('Guild name'), { target: { value: 'Order of Tallowmere' } })
    expect(record).toBeDisabled()
    fireEvent.change(screen.getByLabelText('Killed at'), { target: { value: '2026-11-03T21:14:05' } })
    expect(record).toBeEnabled()
  })
})
