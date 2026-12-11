/**
 * ProgressionManagePage — the curator desk: refuses non-curators, reviews
 * kill submissions (screenshots, corrected time, reject reason, warnings,
 * history) and hosts the specials and hand-recorded-kills sections.
 * Every route is stubbed; all names are invented.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'

import ProgressionManagePage from './ProgressionManagePage'
import { fmtLocalDateTimeSeconds, fmtUtcDateTimeSeconds } from '../formatters'
import type { CuratorSubmission } from './rankings/types'

const base: CuratorSubmission = {
  id: 31, guild_name: 'Lanternwick Compact', kind: 'boss', zone: 'Hollow of Brambleglass', boss: 'Gorvax the Unlit',
  killed_at: 1765000000, note: 'pulled at reset', status: 'pending', submitted_at: 1765000500,
  decided_at: null, decision_note: null, submitted_by_name: 'Officer Brisolde',
  images: [{ id: 301, byte_size: 2000 }, { id: 302, byte_size: 3000 }],
  existing_kill: null, server_first_at: null, would_be_server_first: false,
}
const PENDING: CuratorSubmission[] = [
  base,
  {
    ...base, id: 32, guild_name: 'Order of Tallowmere', boss: 'Selmira Thornwake', note: null, images: [{ id: 303, byte_size: 1 }],
    existing_kill: { killed_at: 1765000724, encounter_id: 88, source: 'parse', delta_s: -(12 * 60 + 4) },
    would_be_server_first: true, server_first_at: 1765000300,
  },
  {
    ...base, id: 33, guild_name: 'Quillfern Vanguard', kind: 'special', zone: null, boss: 'The Murk Tyrant', images: [],
    existing_kill: { killed_at: 1764000000, encounter_id: null, source: 'manual', delta_s: 2 * 86400 },
  },
]
const APPROVED: CuratorSubmission[] = [
  {
    ...base, id: 20, status: 'approved', decided_at: 1765100000, images: [], decision_note: null,
    guild_name: 'Embercairn Watch', decided_by_name: 'Curator Wrenna',
  },
]
const REJECTED: CuratorSubmission[] = [
  {
    ...base, id: 21, status: 'rejected', decided_at: 1765200000, images: [{ id: 401, byte_size: 10 }],
    decision_note: 'Wrong zone', guild_name: 'Saltglass Company', decided_by_name: null,
  },
]
const REMOVED = {
  specials: [{ id: 7, name: 'The Avatar of Below', expansion_short: 'TSO', points_top: 100, points_floor: 50,
    deleted_at: 1765300000, deleted_by_name: 'Curator Wrenna' }],
  kills: [{ id: 81, guild_name: 'Tidewrack Covenant', killed_at: 1765000000, note: null, special_id: null, special_name: null,
    zone: 'Hollow of Brambleglass', boss: 'Gorvax the Unlit', deleted_at: 1765400000, deleted_by_name: null }],
}
const ACTIVITY_PAGE_1 = {
  entries: [
    { id: 900, at: 1765500000, actor_name: 'Curator Wrenna', action: 'submission_approved', guild_name: 'Tidewrack Covenant',
      target: 'Zarrakon', zone: 'Hollow of Brambleglass', detail: { old_killed_at: 1765000000, new_killed_at: 1765000060 } },
    { id: 899, at: 1765400000, actor_name: 'Admin Osric', action: 'special_removed', guild_name: null, target: 'The Avatar of Below', zone: null, detail: null },
    { id: 898, at: 1765300000, actor_name: 'Curator Wrenna', action: 'submission_rejected', guild_name: 'Saltglass Company',
      target: 'Digg', zone: null, detail: { reason: 'Wrong zone' } },
  ],
  next_before: 898,
}
const ACTIVITY_PAGE_2 = {
  entries: [{ id: 897, at: 1765200000, actor_name: null, action: 'mystery_action', guild_name: null, target: null, zone: null, detail: null }],
  next_before: null,
}

interface Stub {
  admin?: boolean
  roles?: string[]
  changed?: boolean
  pending?: CuratorSubmission[]
  decide?: { status: number; body: unknown }
  removed?: typeof REMOVED
  restore?: { status: number; body: unknown }
}

function stub({
  admin = false, roles = ['progression_curator'], changed = true, pending: initialPending = PENDING,
  decide, removed = REMOVED, restore,
}: Stub = {}) {
  let pending = [...initialPending]
  const posts: { url: string; body: unknown }[] = []
  const gets: string[] = []
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const u = new URL(url, 'http://localhost')
    const reply = (status: number, body: unknown) => ({ ok: status < 300, status, json: async () => body })
    if (!init?.method || init.method === 'GET') gets.push(url)
    if (u.pathname === '/api/auth/me') {
      return reply(200, { id: '1', username: 'u', global_name: null, avatar: null, is_admin: admin, access_status: 'approved', static_roles: roles })
    }
    if (u.pathname === '/api/admin/progression/submissions') {
      const st = u.searchParams.get('status')
      return reply(200, {
        submissions: st === 'pending' ? pending : st === 'approved' ? APPROVED : REJECTED,
        images_total_bytes: 41.2 * 1024 * 1024,
      })
    }
    const m = /^\/api\/admin\/progression\/submissions\/(\d+)\/(approve|reject|reopen)$/.exec(u.pathname)
    if (m && init?.method === 'POST') {
      posts.push({ url: u.pathname, body: JSON.parse(String(init.body)) })
      if (decide && m[2] !== 'reopen') return reply(decide.status, decide.body)
      pending = pending.filter(s => s.id !== Number(m[1]))
      return reply(200, m[2] === 'approve' ? { ok: true, changed } : { ok: true })
    }
    if (/\/restore$/.test(u.pathname) && init?.method === 'POST') {
      posts.push({ url: u.pathname, body: JSON.parse(String(init.body)) })
      return restore ? reply(restore.status, restore.body) : reply(200, { ok: true })
    }
    if (u.pathname === '/api/admin/progression/removed') return reply(200, removed)
    if (u.pathname === '/api/admin/progression/activity') {
      return reply(200, u.searchParams.get('before') === '898' ? ACTIVITY_PAGE_2 : ACTIVITY_PAGE_1)
    }
    if (u.pathname === '/api/rankings/progression') return reply(200, { expansion: 'TSO', expansions: [{ short: 'TSO', name: 'The Shadow Odyssey' }] })
    if (u.pathname === '/api/admin/progression/specials') return reply(200, { specials: [] })
    if (u.pathname === '/api/admin/progression/kills') return reply(200, { kills: [] })
    if (u.pathname === '/api/rankings/progression/submit-options') return reply(200, { guilds: [], expansion: 'TSO', targets: [] })
    return reply(404, { detail: 'not found' })
  })
  vi.stubGlobal('fetch', fn as unknown as typeof fetch)
  return Object.assign(posts, { gets })
}

const renderPage = () => render(<MemoryRouter><ProgressionManagePage /></MemoryRouter>)
const item = (guild: string, boss: string) => within(screen.getByRole('listitem', { name: `${guild}: ${boss}` }))

beforeEach(() => vi.restoreAllMocks())
afterEach(() => vi.unstubAllGlobals())

describe('ProgressionManagePage access', () => {
  it('imports without throwing (it is a lazy route in App.tsx)', async () => {
    await expect(import('./ProgressionManagePage')).resolves.toHaveProperty('default')
  })

  it('refuses a plain user', async () => {
    stub({ roles: [] })
    renderPage()
    expect(await screen.findByText('Access denied.')).toBeInTheDocument()
    expect(screen.queryByText(/Kill submissions/)).not.toBeInTheDocument()
  })

  it('lets an admin in and hosts the three sections', async () => {
    stub({ admin: true, roles: [] })
    renderPage()
    expect(await screen.findByRole('heading', { name: 'Progression curation' })).toBeInTheDocument()
    expect(await screen.findByText(/Kill submissions/)).toBeInTheDocument()
    expect(screen.getByText(/Progression specials/)).toBeInTheDocument()
    expect(screen.getByText(/Kills recorded by hand/)).toBeInTheDocument()
  })
})

describe('SubmissionsReview', () => {
  it('lists pending submissions with their details and screenshot thumbnails', async () => {
    stub()
    renderPage()
    expect(await screen.findByText('Kill submissions (3 pending)')).toBeInTheDocument()
    const first = item('Lanternwick Compact', 'Gorvax the Unlit')
    expect(first.getByText('Hollow of Brambleglass')).toBeInTheDocument()
    expect(first.getByText(/by Officer Brisolde/)).toBeInTheDocument()
    // The submitted time, local and UTC.
    expect(first.getByText(`${fmtLocalDateTimeSeconds(1765000000)} local · ${fmtUtcDateTimeSeconds(1765000000)} UTC`)).toBeInTheDocument()
    expect(first.getByText(/pulled at reset/)).toBeInTheDocument()
    const imgs = first.getAllByRole('img')
    expect(imgs.map(i => i.getAttribute('src'))).toEqual([
      '/api/admin/progression/submissions/31/images/301',
      '/api/admin/progression/submissions/31/images/302',
    ])
    expect(imgs[0].closest('a')).toHaveAttribute('href', '/api/admin/progression/submissions/31/images/301')
    expect(imgs[0].closest('a')).toHaveAttribute('target', '_blank')
    expect(item('Quillfern Vanguard', 'The Murk Tyrant').getByText('Special')).toBeInTheDocument()
  })

  it('approves with the corrected kill time and drops the submission from the list', async () => {
    const posts = stub()
    renderPage()
    await screen.findByText('Kill submissions (3 pending)')
    const first = item('Lanternwick Compact', 'Gorvax the Unlit')
    const time = first.getByLabelText('Kill time') as HTMLInputElement
    // Prefilled from the submitted time.
    const p = (n: number) => String(n).padStart(2, '0')
    const d = new Date(1765000000 * 1000)
    expect(time.value).toBe(`${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`)

    fireEvent.change(time, { target: { value: '2026-11-03T21:14:05' } })
    // Live UTC read-back of the corrected time.
    const corrected = new Date(2026, 10, 3, 21, 14, 5).getTime() / 1000
    expect(first.getByText(`= ${fmtUtcDateTimeSeconds(corrected)} UTC`)).toBeInTheDocument()
    expect(first.getByText(/^Enter the time in your own local time \(.+, UTC[+-]\d{2}:\d{2}\)\.$/)).toBeInTheDocument()
    await userEvent.click(first.getByRole('button', { name: 'Approve' }))
    await waitFor(() => expect(posts).toHaveLength(1))
    expect(posts[0]).toEqual({
      url: '/api/admin/progression/submissions/31/approve',
      body: { killed_at: new Date(2026, 10, 3, 21, 14, 5).getTime() / 1000 },
    })
    expect(await screen.findByText('Kill submissions (2 pending)')).toBeInTheDocument()
    expect(screen.queryByRole('listitem', { name: 'Lanternwick Compact: Gorvax the Unlit' })).not.toBeInTheDocument()
    expect(screen.getByText("Approved Lanternwick Compact's Gorvax the Unlit.")).toBeInTheDocument()
  })

  it('says when an approval did not change the board', async () => {
    stub({ changed: false })
    renderPage()
    await screen.findByText('Kill submissions (3 pending)')
    await userEvent.click(item('Lanternwick Compact', 'Gorvax the Unlit').getByRole('button', { name: 'Approve' }))
    expect(await screen.findByText('Approved; the board did not change (an earlier kill already counts).')).toBeInTheDocument()
  })

  it('rejects with the reason given, or none', async () => {
    const posts = stub()
    renderPage()
    await screen.findByText('Kill submissions (3 pending)')
    const second = item('Order of Tallowmere', 'Selmira Thornwake')
    await userEvent.type(second.getByLabelText('Rejection reason'), 'Same kill as the parse')
    await userEvent.click(second.getByRole('button', { name: 'Reject' }))
    await waitFor(() => expect(posts).toHaveLength(1))
    expect(posts[0]).toEqual({ url: '/api/admin/progression/submissions/32/reject', body: { reason: 'Same kill as the parse' } })

    await screen.findByText('Kill submissions (2 pending)')
    await userEvent.click(item('Quillfern Vanguard', 'The Murk Tyrant').getByRole('button', { name: 'Reject' }))
    await waitFor(() => expect(posts).toHaveLength(2))
    expect(posts[1].body).toEqual({})
  })

  it('warns about an existing parse close in time and a would-be server first', async () => {
    stub()
    renderPage()
    await screen.findByText('Kill submissions (3 pending)')
    const second = item('Order of Tallowmere', 'Selmira Thornwake')
    const existing = second.getByText(/This guild already has a parse of this boss on the site/)
    expect(existing).toHaveTextContent(`This guild already has a parse of this boss on the site, killed ${fmtLocalDateTimeSeconds(1765000724)}.`)
    // Local time shown, UTC in the title.
    expect(within(existing).getByText(fmtLocalDateTimeSeconds(1765000724))).toHaveAttribute('title', `${fmtUtcDateTimeSeconds(1765000724)} UTC`)
    expect(second.getByRole('link', { name: 'View the parse' })).toHaveAttribute('href', '/parse/88')
    expect(second.getByText('The submission is 12m 04s earlier. Probably the same kill: usually reject.')).toBeInTheDocument()
    const sf = second.getByText(/Approving this makes it the server first/)
    expect(sf).toHaveTextContent(
      `Approving this makes it the server first and lowers other guilds' points for this boss. The current server first is ${fmtLocalDateTimeSeconds(1765000300)}.`,
    )
    expect(within(sf).getByText(fmtLocalDateTimeSeconds(1765000300))).toHaveAttribute('title', `${fmtUtcDateTimeSeconds(1765000300)} UTC`)
    expect(screen.getByRole('listitem', { name: 'Order of Tallowmere: Selmira Thornwake' })).toHaveClass('border-l-warning')

    // A plain submission carries no warning or accent.
    const first = screen.getByRole('listitem', { name: 'Lanternwick Compact: Gorvax the Unlit' })
    expect(first).not.toHaveClass('border-l-warning')
    expect(within(first).queryByText(/already has/)).not.toBeInTheDocument()
  })

  it('words a recorded kill far apart in time without the same-kill hint', async () => {
    stub()
    renderPage()
    await screen.findByText('Kill submissions (3 pending)')
    const third = item('Quillfern Vanguard', 'The Murk Tyrant')
    expect(third.getByText(/This guild already has a recorded kill of this boss/)).toBeInTheDocument()
    expect(third.queryByRole('link', { name: 'View the parse' })).not.toBeInTheDocument()
    expect(third.getByText('The submission is 2d 0h 00m 00s later.')).toBeInTheDocument()
    expect(third.queryByText(/server first/)).not.toBeInTheDocument()
  })

  it('shows decided history with who decided and when, and thumbnails while screenshots are kept', async () => {
    stub()
    renderPage()
    await screen.findByText('Kill submissions (3 pending)')
    await userEvent.click(screen.getByRole('button', { name: 'Approved' }))
    expect(await screen.findByText('Embercairn Watch')).toBeInTheDocument()
    expect(screen.getByText(`approved by Curator Wrenna · ${fmtLocalDateTimeSeconds(1765100000)}`)).toBeInTheDocument()
    expect(screen.queryByRole('img')).not.toBeInTheDocument() // purged
    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument()

    await userEvent.click(screen.getByRole('button', { name: 'Rejected' }))
    expect(await screen.findByText('Saltglass Company')).toBeInTheDocument()
    // No decider name: just the status and time.
    expect(screen.getByText(`rejected · ${fmtLocalDateTimeSeconds(1765200000)}`)).toBeInTheDocument()
    const img = screen.getByRole('img', { name: 'Screenshot 1 of 1' })
    expect(img).toHaveAttribute('src', '/api/admin/progression/submissions/21/images/401')
  })

  it('shows the screenshot storage total', async () => {
    stub()
    renderPage()
    expect(await screen.findByText('Screenshots stored: 41.2 MB')).toBeInTheDocument()
  })

  it('blocks a curator from deciding their own guild', async () => {
    stub({ pending: [{ ...base, can_decide: false }] })
    renderPage()
    await screen.findByText('Kill submissions (1 pending)')
    const own = item('Lanternwick Compact', 'Gorvax the Unlit')
    expect(own.getByRole('button', { name: 'Approve' })).toBeDisabled()
    expect(own.getByRole('button', { name: 'Reject' })).toBeDisabled()
    expect(own.getByText('You are in this guild, so another curator or an admin must decide this.')).toBeInTheDocument()
  })

  it('shows a 403 detail when the server still refuses a decision', async () => {
    stub({ decide: { status: 403, body: { detail: 'You cannot decide a submission from your own guild.' } } })
    renderPage()
    await screen.findByText('Kill submissions (3 pending)')
    const first = item('Lanternwick Compact', 'Gorvax the Unlit')
    await userEvent.click(first.getByRole('button', { name: 'Approve' }))
    expect(await first.findByText('You cannot decide a submission from your own guild.')).toBeInTheDocument()
  })
})

describe('ProgressionManagePage admin-only tools', () => {
  it('hides Reopen, Removed and Activity from a curator who is not an admin', async () => {
    stub()
    renderPage()
    await screen.findByText('Kill submissions (3 pending)')
    await userEvent.click(screen.getByRole('button', { name: 'Approved' }))
    await screen.findByText('Embercairn Watch')
    expect(screen.queryByRole('button', { name: /^Reopen/ })).not.toBeInTheDocument()
    expect(screen.queryByText(/^Removed/)).not.toBeInTheDocument()
    expect(screen.queryByText('Activity')).not.toBeInTheDocument()
  })

  it('reopens an approved submission after a confirm that warns about the kill', async () => {
    const posts = stub({ admin: true, roles: [] })
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    renderPage()
    await screen.findByText('Kill submissions (3 pending)')
    await userEvent.click(screen.getByRole('button', { name: 'Approved' }))
    await screen.findByText('Embercairn Watch')
    expect(screen.getByText('Reopening removes the kill this approval recorded.')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: "Reopen Embercairn Watch's Gorvax the Unlit" }))
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('Reopening removes the kill this approval recorded.'))
    await waitFor(() => expect(posts.some(p => p.url === '/api/admin/progression/submissions/20/reopen')).toBe(true))
    expect(await screen.findByText("Reopened Embercairn Watch's Gorvax the Unlit; it is pending again.")).toBeInTheDocument()
  })

  it('does not reopen when the confirm is cancelled, and has no kill note for a rejection', async () => {
    const posts = stub({ admin: true, roles: [] })
    vi.spyOn(window, 'confirm').mockReturnValue(false)
    renderPage()
    await screen.findByText('Kill submissions (3 pending)')
    await userEvent.click(screen.getByRole('button', { name: 'Rejected' }))
    await screen.findByText('Saltglass Company')
    expect(screen.queryByText('Reopening removes the kill this approval recorded.')).not.toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: "Reopen Saltglass Company's Gorvax the Unlit" }))
    expect(posts.some(p => p.url.endsWith('/reopen'))).toBe(false)
  })

  it('lists removed specials and kills with who removed them, and restores one', async () => {
    const posts = stub({ admin: true, roles: [] })
    renderPage()
    expect(await screen.findByText('The Avatar of Below')).toBeInTheDocument()
    expect(screen.getByText(`removed by Curator Wrenna · ${fmtLocalDateTimeSeconds(1765300000)}`)).toBeInTheDocument()
    expect(screen.getByText(`removed · ${fmtLocalDateTimeSeconds(1765400000)}`)).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: "Restore Tidewrack Covenant's kill of Gorvax the Unlit" }))
    await waitFor(() => expect(posts.some(p => p.url === '/api/admin/progression/kills/81/restore')).toBe(true))
    expect(await screen.findByText("Restored Tidewrack Covenant's kill of Gorvax the Unlit.")).toBeInTheDocument()
  })

  it('shows a 409 detail when a restore conflicts', async () => {
    stub({ admin: true, roles: [], restore: { status: 409, body: { detail: 'A special with that name exists again.' } } })
    renderPage()
    await userEvent.click(await screen.findByRole('button', { name: 'Restore special The Avatar of Below' }))
    expect(await screen.findByText('A special with that name exists again.')).toBeInTheDocument()
  })

  it('says when nothing has been removed', async () => {
    stub({ admin: true, roles: [], removed: { specials: [], kills: [] } })
    renderPage()
    expect(await screen.findByText('Nothing has been removed.')).toBeInTheDocument()
  })

  it('shows the activity log in plain words, with details, and loads more', async () => {
    const calls = stub({ admin: true, roles: [] })
    renderPage()
    expect(await screen.findByText("approved Tidewrack Covenant's kill of Zarrakon")).toBeInTheDocument()
    expect(screen.getByText('removed the special The Avatar of Below')).toBeInTheDocument()
    expect(screen.getByText('Reason: Wrong zone')).toBeInTheDocument()
    expect(screen.getByText(
      `Kill time ${fmtLocalDateTimeSeconds(1765000000)} → ${fmtLocalDateTimeSeconds(1765000060)}`,
    )).toBeInTheDocument()
    expect(screen.getByText(fmtLocalDateTimeSeconds(1765500000))).toBeInTheDocument()
    expect(calls.gets).toContain('/api/admin/progression/activity?limit=100')

    await userEvent.click(screen.getByRole('button', { name: 'Load more' }))
    expect(await screen.findByText('mystery_action')).toBeInTheDocument()
    expect(calls.gets).toContain('/api/admin/progression/activity?limit=100&before=898')
    expect(screen.queryByRole('button', { name: 'Load more' })).not.toBeInTheDocument()
    // Earlier entries stay above the new page.
    expect(screen.getByText("approved Tidewrack Covenant's kill of Zarrakon")).toBeInTheDocument()
  })
})
