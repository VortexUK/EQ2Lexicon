/**
 * SubmitKillModal — an officer submits their guild's kill of a raid boss or
 * special, with 1–4 screenshots, for a progression curator to review.
 *
 * Sent as multipart FormData to POST /api/rankings/progression/submissions:
 * guild_name, kind, zone+boss or special_id, killed_at (epoch seconds, from
 * the local date-time input), optional note, images. The server takes at
 * most 3,000,000 bytes per image, so every chosen file is shrunk in the
 * browser first (shrinkImage: longest side 1920 px, WebP or JPEG) and the
 * shrunk copy is uploaded; Submit stays disabled while that runs. The count
 * and a 25 MB sanity bound on the original are checked here first; a file
 * that cannot be decoded or shrunk enough is dropped with a message. The
 * server's `detail` is shown on any refusal (403 not an officer, 409 already
 * pending or already counted, 413, 400 bad image). The server keeps
 * screenshots for 90 days after a decision, then purges them.
 * Previews show the original files; their object URLs are revoked on removal
 * and on unmount.
 */
import { useEffect, useRef, useState } from 'react'

import { Button, Modal } from '../../components/ui'
import { fmtLocalDateTimeSeconds } from '../../formatters'
import { handle } from '../../lib/api'
import { toErrorMessage } from '../../lib/errors'
import { INPUT_CLS } from '../admin/types'
import { BossSelect, datetimeLocalToEpoch, LABEL_CLS, LocalTimeHint, targetFields } from './killForm'
import { ImageDecodeError, ImageTooLargeError, shrinkImage } from './shrinkImage'
import type { ExistingKill, KillTarget, SubmitOptions } from './types'

export const MAX_IMAGES = 4
/** Sanity bound on the original file; the upload itself is the shrunk copy. */
export const MAX_ORIGINAL_BYTES = 25 * 1024 * 1024

/** A chosen screenshot: the original (for the preview) and, once shrunk, the copy to upload. */
interface Shot { file: File; url: string; upload: File | null }

const notReadable = (name: string) => new ImageDecodeError(name).message

/** The kill the board already counts for this guild and target, if any. */
export function existingKillFor(options: SubmitOptions, guild: string, target: KillTarget): ExistingKill | null {
  const list = options.existing?.[guild] ?? []
  return list.find(k => target.kind === 'boss'
    ? k.kind === 'boss' && k.zone === target.zone && k.boss === target.boss
    : k.kind === 'special' && k.boss === target.name) ?? null
}

export function SubmitKillModal({ options, onClose, onSubmitted }: {
  options: SubmitOptions
  onClose: () => void
  onSubmitted: () => void
}) {
  const [guild, setGuild] = useState(options.guilds.length === 1 ? options.guilds[0] : '')
  const [target, setTarget] = useState<KillTarget | null>(null)
  const [when, setWhen] = useState('')
  const [note, setNote] = useState('')
  const [shots, setShots] = useState<Shot[]>([])
  const [fileError, setFileError] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const shotsRef = useRef(shots)
  shotsRef.current = shots
  useEffect(() => () => shotsRef.current.forEach(s => URL.revokeObjectURL(s.url)), [])

  const killedAt = datetimeLocalToEpoch(when)
  const existing = guild && target ? existingKillFor(options, guild, target) : null
  // A kill the board already counts can only be displaced by an earlier one.
  const beatsExisting = !existing || (killedAt != null && killedAt < existing.killed_at)
  const preparing = shots.some(s => !s.upload)
  const canSubmit = !busy && !preparing && !!guild && !!target && killedAt != null && beatsExisting
    && shots.length >= 1 && shots.length <= MAX_IMAGES

  function addFiles(list: FileList | null) {
    const problems: string[] = []
    const ok: File[] = []
    for (const f of Array.from(list ?? [])) {
      if (f.type && !f.type.startsWith('image/')) problems.push(notReadable(f.name))
      else if (f.size > MAX_ORIGINAL_BYTES) problems.push(`${f.name} is over 25 MB.`)
      else ok.push(f)
    }
    const room = MAX_IMAGES - shots.length
    if (ok.length > room) problems.push(`At most ${MAX_IMAGES} screenshots; the extra ones were left out.`)
    const added = ok.slice(0, Math.max(0, room)).map(file => ({ file, url: URL.createObjectURL(file), upload: null }))
    if (added.length) setShots(prev => [...prev, ...added])
    setFileError(problems.length ? problems.join(' ') : null)
    for (const shot of added) void prepare(shot)
  }

  /** Shrink one shot; on failure drop it and say why. */
  async function prepare(shot: Shot) {
    try {
      const upload = await shrinkImage(shot.file)
      setShots(prev => prev.map(s => (s.url === shot.url ? { ...s, upload } : s)))
    } catch (err) {
      URL.revokeObjectURL(shot.url)
      setShots(prev => prev.filter(s => s.url !== shot.url))
      const msg = err instanceof ImageTooLargeError || err instanceof ImageDecodeError
        ? err.message
        : notReadable(shot.file.name)
      setFileError(prev => (prev ? `${prev} ${msg}` : msg))
    }
  }

  function removeShot(i: number) {
    URL.revokeObjectURL(shots[i].url)
    setShots(prev => prev.filter((_, j) => j !== i))
    setFileError(null)
  }

  async function submit() {
    if (!canSubmit || !target || killedAt == null) return
    setBusy(true)
    setError(null)
    try {
      const fd = new FormData()
      fd.append('guild_name', guild)
      fd.append('kind', target.kind)
      for (const [k, v] of Object.entries(targetFields(target))) fd.append(k, String(v))
      fd.append('killed_at', String(killedAt))
      if (note.trim()) fd.append('note', note.trim())
      for (const s of shots) if (s.upload) fd.append('images', s.upload)
      await handle<{ id: number; status: string }>(
        await fetch('/api/rankings/progression/submissions', { method: 'POST', credentials: 'include', body: fd }),
      )
      onSubmitted()
    } catch (err) {
      setError(toErrorMessage(err))
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal title="Submit a kill" onClose={onClose}>
      <div className="flex flex-col gap-3">
        <p className="m-0 text-[0.8rem] text-text-muted">
          A progression curator checks each submission against its screenshots. Screenshots are kept for 90 days,
          then deleted.
        </p>
        <label className={LABEL_CLS}>
          Guild
          <select className={`${INPUT_CLS} cursor-pointer`} aria-label="Guild" value={guild} onChange={e => setGuild(e.target.value)}>
            {options.guilds.length !== 1 && <option value="">Choose a guild…</option>}
            {options.guilds.map(g => <option key={g} value={g}>{g}</option>)}
          </select>
        </label>
        <label className={LABEL_CLS}>
          Boss
          <BossSelect targets={options.targets} value={target} onChange={setTarget} />
        </label>
        {existing && (
          <p className="m-0 -mt-1 text-[0.8rem] text-warning">
            Already recorded: {fmtLocalDateTimeSeconds(existing.killed_at)}. Submit only if your kill was earlier.
          </p>
        )}
        <label className={LABEL_CLS}>
          Killed at (your local time)
          <input
            type="datetime-local"
            step="1"
            className={`${INPUT_CLS} [color-scheme:dark]`}
            aria-label="Killed at"
            value={when}
            onChange={e => setWhen(e.target.value)}
          />
          <LocalTimeHint value={when} />
        </label>
        <label className={LABEL_CLS}>
          Note
          <input className={INPUT_CLS} aria-label="Note" placeholder="Optional" value={note} onChange={e => setNote(e.target.value)} />
        </label>
        <label className={LABEL_CLS}>
          Screenshots (1–{MAX_IMAGES})
          <input
            type="file"
            accept="image/*"
            multiple
            aria-label="Screenshots"
            disabled={shots.length >= MAX_IMAGES}
            className="text-[0.8rem] text-text normal-case tracking-normal font-normal"
            onChange={e => { addFiles(e.target.files); e.target.value = '' }}
          />
        </label>
        {shots.length > 0 && (
          <ul className="m-0 p-0 list-none flex flex-wrap gap-2">
            {shots.map((s, i) => (
              <li key={s.url} className="flex flex-col items-center gap-1">
                <img src={s.url} alt={s.file.name} className="h-20 w-28 object-cover rounded-sm border border-border" />
                <Button variant="ghost" size="sm" onClick={() => removeShot(i)} aria-label={`Remove ${s.file.name}`}>Remove</Button>
              </li>
            ))}
          </ul>
        )}
        {preparing && <p className="m-0 text-[0.8rem] text-text-muted" role="status">Preparing screenshots…</p>}
        {fileError && <p className="m-0 text-[0.8rem] text-danger">{fileError}</p>}
        {error && <p className="m-0 text-[0.8rem] text-danger">{error}</p>}
        <div className="flex justify-end gap-2">
          <Button variant="ghost" size="sm" onClick={onClose}>Cancel</Button>
          <Button variant="primary" size="sm" onClick={submit} disabled={!canSubmit}>{busy ? 'Submitting…' : 'Submit'}</Button>
        </div>
      </div>
    </Modal>
  )
}
