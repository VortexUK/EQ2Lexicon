/**
 * ProgressionToolbar + SubmitKillModal — officer kill submissions on the
 * Progression view, the "Your guild's submissions" list and the curator's
 * Manage link. Every route is stubbed; all names are invented.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'

import { fmtUtcDateTimeSeconds } from '../../formatters'
import ProgressionToolbar from './ProgressionToolbar'
import { ImageDecodeError, ImageTooLargeError } from './shrinkImage'
import { MAX_ORIGINAL_BYTES } from './SubmitKillModal'
import type { Submission, SubmitOptions } from './types'

// jsdom has no canvas: the shrink step is replaced by a controllable mock that
// returns a small WebP named after the original's stem.
const { shrinkMock } = vi.hoisted(() => ({ shrinkMock: vi.fn() }))
vi.mock('./shrinkImage', async importOriginal => ({
  ...(await importOriginal<typeof import('./shrinkImage')>()),
  shrinkImage: shrinkMock,
}))
const shrunk = async (f: File) => new File(['y'], f.name.replace(/\.[^.]+$/, '') + '.webp', { type: 'image/webp' })

const OPTIONS: SubmitOptions = {
  guilds: ['Lanternwick Compact'],
  expansion: 'TSO',
  targets: [
    { kind: 'boss', zone: 'Hollow of Brambleglass', boss: 'Gorvax the Unlit' },
    { kind: 'boss', zone: 'Hollow of Brambleglass', boss: 'Selmira Thornwake' },
    { kind: 'special', special_id: 5, name: 'The Murk Tyrant' },
    { kind: 'boss', zone: 'Vault of Ashen Reeds', boss: 'Skorrimand' },
  ],
  existing: {
    'Lanternwick Compact': [{ kind: 'boss', zone: 'Hollow of Brambleglass', boss: 'Selmira Thornwake', killed_at: 1765000000 }],
  },
}

const MINE: Submission[] = [
  { id: 1, guild_name: 'Lanternwick Compact', kind: 'boss', zone: 'Hollow of Brambleglass', boss: 'Gorvax the Unlit',
    killed_at: 1765000000, note: null, status: 'pending', submitted_at: 1765000100, decided_at: null, decision_note: null },
  { id: 2, guild_name: 'Lanternwick Compact', kind: 'special', zone: null, boss: 'The Murk Tyrant',
    killed_at: 1765000000, note: null, status: 'rejected', submitted_at: 1765000100, decided_at: 1765100000,
    decision_note: 'Screenshot shows a different zone' },
]

interface Stub { options?: Partial<SubmitOptions>; admin?: boolean; roles?: string[]; submit?: { status: number; body: unknown } }

function stub({ options = {}, admin = false, roles = [], submit = { status: 200, body: { id: 9, status: 'pending' } } }: Stub = {}) {
  const posts: FormData[] = []
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const path = new URL(url, 'http://localhost').pathname
    const reply = (status: number, body: unknown) => ({ ok: status < 300, status, json: async () => body })
    if (path === '/api/auth/me') {
      return reply(200, { id: '1', username: 'u', global_name: null, avatar: null, is_admin: admin, access_status: 'approved', static_roles: roles })
    }
    if (path === '/api/rankings/progression/submit-options') return reply(200, { ...OPTIONS, ...options })
    if (path === '/api/rankings/progression/submissions/mine') return reply(200, { submissions: MINE })
    if (path === '/api/rankings/progression/submissions' && init?.method === 'POST') {
      posts.push(init.body as FormData)
      return reply(submit.status, submit.body)
    }
    return reply(404, { detail: 'not found' })
  })
  vi.stubGlobal('fetch', fn as unknown as typeof fetch)
  return { fn, posts }
}

function png(name: string, size = 1000): File {
  const f = new File(['x'], name, { type: 'image/png' })
  Object.defineProperty(f, 'size', { value: size })
  return f
}

const renderToolbar = (xpac?: string) => render(<MemoryRouter><ProgressionToolbar xpac={xpac} /></MemoryRouter>)

async function openForm() {
  await userEvent.click(await screen.findByRole('button', { name: 'Submit a kill' }))
  return within(screen.getByRole('dialog', { name: 'Submit a kill' }))
}

let created = 0
beforeEach(() => {
  vi.restoreAllMocks()
  shrinkMock.mockReset()
  shrinkMock.mockImplementation(shrunk)
  created = 0
  Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: vi.fn(() => `blob:shot-${++created}`) })
  Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: vi.fn() })
})
afterEach(() => vi.unstubAllGlobals())

describe('ProgressionToolbar', () => {
  it('renders nothing for a user who cannot submit and is not a curator', async () => {
    const { fn } = stub({ options: { guilds: [] } })
    const { container } = renderToolbar('TSO')
    await waitFor(() => expect(fn).toHaveBeenCalledWith('/api/rankings/progression/submit-options?xpac=TSO', expect.any(Object)))
    await waitFor(() => expect(fn).toHaveBeenCalledWith('/api/auth/me', expect.any(Object)))
    expect(screen.queryByRole('button', { name: 'Submit a kill' })).not.toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'Manage' })).not.toBeInTheDocument()
    expect(container).toBeEmptyDOMElement()
  })

  it('shows Manage to a curator who cannot submit', async () => {
    stub({ options: { guilds: [] }, roles: ['progression_curator'] })
    renderToolbar()
    expect(await screen.findByRole('link', { name: 'Manage' })).toHaveAttribute('href', '/rankings/progression/manage')
    expect(screen.queryByRole('button', { name: 'Submit a kill' })).not.toBeInTheDocument()
  })

  it('lists the guild submissions when expanded, with status and rejection reason', async () => {
    stub()
    renderToolbar()
    const toggle = await screen.findByRole('button', { name: /Your guild's submissions/ })
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByText('Gorvax the Unlit')).not.toBeInTheDocument()
    await userEvent.click(toggle)
    expect(await screen.findByText('Gorvax the Unlit')).toBeInTheDocument()
    expect(screen.getByText('pending')).toBeInTheDocument()
    expect(screen.getByText('rejected')).toBeInTheDocument()
    expect(screen.getByText('Screenshot shows a different zone')).toBeInTheDocument()
    expect(screen.getByText('Special')).toBeInTheDocument()
  })
})

describe('SubmitKillModal', () => {
  it('preselects the only guild, groups bosses by zone with specials last, and explains screenshot retention', async () => {
    stub()
    renderToolbar()
    const form = await openForm()
    expect((form.getByLabelText('Guild') as HTMLSelectElement).value).toBe('Lanternwick Compact')
    const groups = Array.from(form.getByLabelText('Boss').querySelectorAll('optgroup')).map(g => g.label)
    expect(groups).toEqual(['Hollow of Brambleglass', 'Vault of Ashen Reeds', 'Specials'])
    expect(form.getByText(/Screenshots are kept for 90 days, then deleted\./)).toBeInTheDocument()
    expect(form.getByRole('button', { name: 'Submit' })).toBeDisabled()
  })

  it('rejects a fifth screenshot and an oversize one, and removes a preview', async () => {
    stub()
    renderToolbar()
    const form = await openForm()
    const input = form.getByLabelText('Screenshots') as HTMLInputElement
    await userEvent.upload(input, [png('a.png'), png('b.png'), png('c.png'), png('d.png'), png('e.png')])
    expect(form.getAllByRole('img')).toHaveLength(4)
    expect(form.getByText(/At most 4 screenshots/)).toBeInTheDocument()

    await userEvent.click(form.getByRole('button', { name: 'Remove a.png' }))
    expect(form.getAllByRole('img')).toHaveLength(3)
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:shot-1')

    await userEvent.upload(input, [png('huge.png', MAX_ORIGINAL_BYTES + 1)])
    expect(form.getByText('huge.png is over 25 MB.')).toBeInTheDocument()
    expect(form.getAllByRole('img')).toHaveLength(3)
    expect(form.getByText('Screenshots (1–4)')).toBeInTheDocument()
  })

  it('shows Preparing screenshots while shrinking and keeps Submit disabled until done', async () => {
    let finish: (f: File) => void = () => {}
    shrinkMock.mockImplementation(() => new Promise<File>(resolve => { finish = resolve }))
    stub()
    renderToolbar()
    const form = await openForm()
    await userEvent.selectOptions(form.getByLabelText('Boss'), 'Gorvax the Unlit')
    fireEvent.change(form.getByLabelText('Killed at'), { target: { value: '2026-11-03T21:14:05' } })
    await userEvent.upload(form.getByLabelText('Screenshots'), [png('a.png')])
    expect(form.getByText('Preparing screenshots…')).toBeInTheDocument()
    expect(form.getByRole('button', { name: 'Submit' })).toBeDisabled()
    // The preview shows the original file while it is being prepared.
    expect(form.getByRole('img', { name: 'a.png' })).toHaveAttribute('src', 'blob:shot-1')

    finish(new File(['y'], 'a.webp', { type: 'image/webp' }))
    await waitFor(() => expect(form.queryByText('Preparing screenshots…')).not.toBeInTheDocument())
    expect(form.getByRole('button', { name: 'Submit' })).toBeEnabled()
  })

  it('drops a screenshot the browser cannot read or cannot shrink enough, with a message', async () => {
    shrinkMock.mockImplementation(async (f: File) => {
      if (f.name === 'broken.png') throw new ImageDecodeError(f.name)
      if (f.name === 'vast.png') throw new ImageTooLargeError(f.name)
      return shrunk(f)
    })
    stub()
    renderToolbar()
    const form = await openForm()
    await userEvent.upload(form.getByLabelText('Screenshots'), [png('broken.png'), png('vast.png'), png('ok.png')])
    expect(await form.findByText(/broken\.png is not an image the browser can read\./)).toBeInTheDocument()
    expect(form.getByText(/vast\.png is too large even after shrinking\./)).toBeInTheDocument()
    expect(form.getAllByRole('img').map(i => i.getAttribute('alt'))).toEqual(['ok.png'])
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:shot-1')
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:shot-2')
  })

  it('submits FormData with the target, epoch seconds, note and images, then shows the submissions', async () => {
    const { posts } = stub()
    renderToolbar()
    const form = await openForm()
    await userEvent.selectOptions(form.getByLabelText('Boss'), 'Gorvax the Unlit')
    fireEvent.change(form.getByLabelText('Killed at'), { target: { value: '2026-11-03T21:14:05' } })
    // Zone hint and live UTC read-back under the input.
    expect(form.getByText(/^Enter the time in your own local time \(.+, UTC[+-]\d{2}:\d{2}\)\.$/)).toBeInTheDocument()
    expect(form.getByText(`= ${fmtUtcDateTimeSeconds(new Date(2026, 10, 3, 21, 14, 5).getTime() / 1000)} UTC`)).toBeInTheDocument()
    await userEvent.type(form.getByLabelText('Note'), 'second pull')
    await userEvent.upload(form.getByLabelText('Screenshots'), [png('a.png'), png('b.png')])
    await userEvent.click(form.getByRole('button', { name: 'Submit' }))

    await waitFor(() => expect(posts).toHaveLength(1))
    const fd = posts[0]
    expect(fd.get('guild_name')).toBe('Lanternwick Compact')
    expect(fd.get('kind')).toBe('boss')
    expect(fd.get('zone')).toBe('Hollow of Brambleglass')
    expect(fd.get('boss')).toBe('Gorvax the Unlit')
    expect(fd.get('special_id')).toBeNull()
    expect(fd.get('killed_at')).toBe(String(new Date(2026, 10, 3, 21, 14, 5).getTime() / 1000))
    expect(fd.get('note')).toBe('second pull')
    // The shrunk copies are uploaded, not the originals.
    expect((fd.getAll('images') as File[]).map(f => f.name)).toEqual(['a.webp', 'b.webp'])
    expect(shrinkMock.mock.calls.map(([f]) => (f as File).name)).toEqual(['a.png', 'b.png'])

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(screen.getByText(/Submitted\. A progression curator will review it\./)).toBeInTheDocument()
    expect(await screen.findByText('Screenshot shows a different zone')).toBeInTheDocument()
  })

  it('sends special_id for a special', async () => {
    const { posts } = stub()
    renderToolbar()
    const form = await openForm()
    await userEvent.selectOptions(form.getByLabelText('Boss'), 'The Murk Tyrant')
    fireEvent.change(form.getByLabelText('Killed at'), { target: { value: '2026-11-03T21:14:05' } })
    await userEvent.upload(form.getByLabelText('Screenshots'), [png('a.png')])
    await userEvent.click(form.getByRole('button', { name: 'Submit' }))
    await waitFor(() => expect(posts).toHaveLength(1))
    expect(posts[0].get('kind')).toBe('special')
    expect(posts[0].get('special_id')).toBe('5')
    expect(posts[0].get('zone')).toBeNull()
    expect(posts[0].get('note')).toBeNull()
  })

  it('shows the server detail when the submission is refused and keeps the form open', async () => {
    stub({ submit: { status: 409, body: { detail: 'Your guild already has a submission pending for this boss.' } } })
    renderToolbar()
    const form = await openForm()
    await userEvent.selectOptions(form.getByLabelText('Boss'), 'Gorvax the Unlit')
    fireEvent.change(form.getByLabelText('Killed at'), { target: { value: '2026-11-03T21:14:05' } })
    await userEvent.upload(form.getByLabelText('Screenshots'), [png('a.png')])
    await userEvent.click(form.getByRole('button', { name: 'Submit' }))
    expect(await form.findByText('Your guild already has a submission pending for this boss.')).toBeInTheDocument()
    expect(screen.getByRole('dialog', { name: 'Submit a kill' })).toBeInTheDocument()
  })

  it('warns about a kill already recorded and only allows an earlier time', async () => {
    stub()
    renderToolbar()
    const form = await openForm()
    await userEvent.selectOptions(form.getByLabelText('Boss'), 'Selmira Thornwake')
    expect(form.getByText(/^Already recorded: .*\. Submit only if your kill was earlier\.$/)).toBeInTheDocument()
    await userEvent.upload(form.getByLabelText('Screenshots'), [png('a.png')])

    const d = new Date(1765000000 * 1000)
    const local = (offsetS: number) => {
      const t = new Date(d.getTime() + offsetS * 1000)
      const p = (n: number) => String(n).padStart(2, '0')
      return `${t.getFullYear()}-${p(t.getMonth() + 1)}-${p(t.getDate())}T${p(t.getHours())}:${p(t.getMinutes())}:${p(t.getSeconds())}`
    }
    const when = form.getByLabelText('Killed at')
    fireEvent.change(when, { target: { value: local(0) } })
    expect(form.getByRole('button', { name: 'Submit' })).toBeDisabled()
    fireEvent.change(when, { target: { value: local(-1) } })
    expect(form.getByRole('button', { name: 'Submit' })).toBeEnabled()

    // A boss with no recorded kill shows no warning.
    await userEvent.selectOptions(form.getByLabelText('Boss'), 'Gorvax the Unlit')
    expect(form.queryByText(/Already recorded/)).not.toBeInTheDocument()
  })
})
