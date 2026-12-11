/**
 * SubmissionsReview — the curator's queue of officer kill submissions
 * (/rankings/progression/manage).
 *
 * Pending: guild, boss (+ zone or a Special badge), the submitted kill time,
 * submitter, note and the screenshots (thumbnails linking to full size), an
 * editable kill time prefilled from the submission so the curator can
 * correct it from a screenshot, Approve, and Reject with an optional reason.
 * A submission for a boss the guild already has on the board carries a
 * warning (with the gap between the two times); one that would take the
 * server first carries a notice that other guilds' points drop. Decided
 * submissions leave the list. The Approved / Rejected filters show history
 * (who decided and when) with any screenshots not yet purged (the server
 * keeps them 90 days after a decision); a muted line shows the total stored
 * (`images_total_bytes`). Admins can
 * reopen a decided one (POST …/{id}/reopen). A curator in the submitting
 * guild (`can_decide` false) cannot approve or reject it.
 * Routes: GET /api/admin/progression/submissions?status=…, image bytes at
 * …/submissions/{id}/images/{image_id}, POST …/{id}/approve {killed_at},
 * POST …/{id}/reject {reason?}.
 */
import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'

import { Badge, Button } from '../../components/ui'
import { FilterPill } from '../../components/FilterPill'
import { fmtBytes, fmtGap, fmtLocalDateTimeSeconds, fmtUtcDateTimeSeconds, possessive } from '../../formatters'
import { useFetch } from '../../hooks/useFetch'
import { handle } from '../../lib/api'
import { toErrorMessage } from '../../lib/errors'
import { INPUT_CLS, SECTION_TITLE_CLS } from '../admin/types'
import {
  datetimeLocalToEpoch, epochToDatetimeLocal, expectOk, JSON_POST, LABEL_CLS, LocalTime, LocalTimeHint,
} from './killForm'
import { SUBMISSION_BADGE, type CuratorSubmission, type SubmissionStatus } from './types'

/** Under this gap a submission and the existing kill are most likely the same fight. */
const SAME_KILL_S = 6 * 3600

const STATUSES: SubmissionStatus[] = ['pending', 'approved', 'rejected']
export const OWN_GUILD_NOTE = 'You are in this guild, so another curator or an admin must decide this.'
const WARN_CLS = 'rounded-md border border-warning/40 bg-warning/10 px-3 py-2 text-[0.82rem] text-warning'

export const imageUrl = (submissionId: number, imageId: number) =>
  `/api/admin/progression/submissions/${submissionId}/images/${imageId}`

/** Screenshot thumbnails, each linking to the full image in a new tab; nothing once purged. */
function Thumbnails({ s, small = false }: { s: CuratorSubmission; small?: boolean }) {
  if (!s.images?.length) return null
  return (
    <div className="flex flex-wrap gap-2">
      {s.images.map((img, i) => (
        <a key={img.id} href={imageUrl(s.id, img.id)} target="_blank" rel="noreferrer" title="Open full size">
          <img
            src={imageUrl(s.id, img.id)}
            alt={`Screenshot ${i + 1} of ${s.images.length}`}
            className={`${small ? 'h-14 w-20' : 'h-28 w-40'} object-cover rounded-sm border border-border hover:border-gold/60`}
          />
        </a>
      ))}
    </div>
  )
}

function BossLabel({ s }: { s: CuratorSubmission }) {
  return (
    <>
      <span className="font-semibold text-text">{s.boss}</span>{' '}
      {s.kind === 'special'
        ? <Badge variant="gold">Special</Badge>
        : s.zone && <span className="text-text-muted text-[0.78rem]">{s.zone}</span>}
    </>
  )
}

/** The warnings a pending submission can carry. */
function Warnings({ s }: { s: CuratorSubmission }) {
  const ex = s.existing_kill
  return (
    <>
      {ex && (
        <div className={WARN_CLS}>
          <p className="m-0">
            This guild already has {ex.source === 'parse' ? 'a parse of this boss on the site' : 'a recorded kill of this boss'},
            killed <LocalTime at={ex.killed_at} />.
            {ex.encounter_id != null && (
              <>
                {' '}
                <Link to={`/parse/${ex.encounter_id}`} className="text-gold underline decoration-dotted underline-offset-2">View the parse</Link>
              </>
            )}
          </p>
          <p className="m-0 mt-1">
            {ex.delta_s === 0
              ? 'The submission is at the same time.'
              : `The submission is ${fmtGap(Math.abs(ex.delta_s))} ${ex.delta_s < 0 ? 'earlier' : 'later'}.`}
            {Math.abs(ex.delta_s) < SAME_KILL_S && ' Probably the same kill: usually reject.'}
          </p>
        </div>
      )}
      {s.would_be_server_first && (
        <div className={WARN_CLS}>
          Approving this makes it the server first and lowers other guilds' points for this boss.
          {s.server_first_at != null && <> The current server first is <LocalTime at={s.server_first_at} />.</>}
        </div>
      )}
    </>
  )
}

function PendingItem({ s, onDecided }: { s: CuratorSubmission; onDecided: (msg: string) => void }) {
  const [when, setWhen] = useState(() => epochToDatetimeLocal(s.killed_at))
  const [reason, setReason] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const killedAt = datetimeLocalToEpoch(when)
  const warned = !!s.existing_kill || !!s.would_be_server_first
  const canDecide = s.can_decide !== false

  async function decide(action: 'approve' | 'reject') {
    setBusy(true)
    setError(null)
    try {
      const body = action === 'approve'
        ? { killed_at: killedAt }
        : reason.trim() ? { reason: reason.trim() } : {}
      const r = await handle<{ ok?: boolean; changed?: boolean }>(
        await fetch(`/api/admin/progression/submissions/${s.id}/${action}`, { ...JSON_POST, body: JSON.stringify(body) }),
      )
      if (action === 'reject') onDecided(`Rejected ${possessive(s.guild_name)} ${s.boss}.`)
      else if (r.changed === false) onDecided('Approved; the board did not change (an earlier kill already counts).')
      else onDecided(`Approved ${possessive(s.guild_name)} ${s.boss}.`)
    } catch (err) {
      setError(toErrorMessage(err))
      setBusy(false)
    }
  }

  return (
    <li
      aria-label={`${s.guild_name}: ${s.boss}`}
      className={`card flex flex-col gap-2 ${warned ? 'border-l-4 border-l-warning' : ''}`}
    >
      <div className="flex items-baseline gap-3 flex-wrap">
        <span className="text-gold font-semibold">{s.guild_name}</span>
        <span><BossLabel s={s} /></span>
        <span className="ml-auto text-[0.78rem] text-text-muted">
          submitted {fmtLocalDateTimeSeconds(s.submitted_at)}{s.submitted_by_name ? ` by ${s.submitted_by_name}` : ''}
        </span>
      </div>
      <p className="m-0 text-[0.82rem]">
        Kill time as submitted:{' '}
        <span className="tabular-nums">
          {fmtLocalDateTimeSeconds(s.killed_at)} local · {fmtUtcDateTimeSeconds(s.killed_at)} UTC
        </span>
      </p>
      {s.note && <p className="m-0 text-[0.82rem] text-text-muted">“{s.note}”</p>}
      <Warnings s={s} />
<Thumbnails s={s} />
      <div className="flex items-end gap-2 flex-wrap">
        <label className={LABEL_CLS}>
          Kill time
          <input
            type="datetime-local"
            step="1"
            className={`${INPUT_CLS} [color-scheme:dark]`}
            aria-label="Kill time"
            value={when}
            onChange={e => setWhen(e.target.value)}
          />
          <LocalTimeHint value={when} />
        </label>
        <Button variant="primary" size="sm" onClick={() => decide('approve')} disabled={busy || !canDecide || killedAt == null}>Approve</Button>
        <label className={`${LABEL_CLS} min-w-[220px] flex-1`}>
          Reason
          <input className={INPUT_CLS} aria-label="Rejection reason" placeholder="Optional" value={reason} onChange={e => setReason(e.target.value)} />
        </label>
        <Button variant="danger" size="sm" onClick={() => decide('reject')} disabled={busy || !canDecide}>Reject</Button>
      </div>
      {!canDecide && <p className="m-0 text-[0.8rem] text-text-muted">{OWN_GUILD_NOTE}</p>}
      {error && <p className="m-0 text-[0.8rem] text-danger">{error}</p>}
    </li>
  )
}

/** "approved by Name · time" (name and time omitted when unknown). */
export function decidedLine(s: Pick<CuratorSubmission, 'status' | 'decided_by_name' | 'decided_at'>): string {
  return [
    `${s.status}${s.decided_by_name ? ` by ${s.decided_by_name}` : ''}`,
    s.decided_at != null ? fmtLocalDateTimeSeconds(s.decided_at) : null,
  ].filter(Boolean).join(' · ')
}

function History({ rows, admin, onDecided }: { rows: CuratorSubmission[]; admin: boolean; onDecided: (msg: string) => void }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function reopen(s: CuratorSubmission) {
    const extra = s.status === 'approved' ? ' Reopening removes the kill this approval recorded.' : ''
    if (!window.confirm(`Reopen ${possessive(s.guild_name)} ${s.boss}? It goes back to pending.${extra}`)) return
    setBusy(true)
    setError(null)
    try {
      await expectOk(await fetch(`/api/admin/progression/submissions/${s.id}/reopen`, { ...JSON_POST, body: '{}' }))
      onDecided(`Reopened ${possessive(s.guild_name)} ${s.boss}; it is pending again.`)
    } catch (err) {
      setError(toErrorMessage(err))
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      {error && <p className="m-0 text-[0.8rem] text-danger">{error}</p>}
      <table className="w-full text-[0.82rem]">
        <thead>
          <tr className="text-left text-text-muted">
            <th className="py-1 pr-3">Guild</th>
            <th className="py-1 pr-3">Boss</th>
            <th className="py-1 pr-3">Killed at</th>
            <th className="py-1 pr-3">Submitted by</th>
            <th className="py-1 pr-3">Decided</th>
            <th className="py-1 pr-3">Note</th>
            {admin && <th className="py-1" />}
          </tr>
        </thead>
        <tbody>
          {rows.map(s => (
            <tr key={s.id} className="border-t border-border align-top">
              <td className="py-1 pr-3">{s.guild_name}</td>
              <td className="py-1 pr-3"><BossLabel s={s} /></td>
              <td className="py-1 pr-3 tabular-nums whitespace-nowrap">{fmtLocalDateTimeSeconds(s.killed_at)}</td>
              <td className="py-1 pr-3 text-text-muted">{s.submitted_by_name ?? '—'}</td>
              <td className="py-1 pr-3">
                <Badge variant={SUBMISSION_BADGE[s.status] ?? 'muted'}>{s.status}</Badge>
                <span className="block text-text-muted tabular-nums text-[0.75rem]">{decidedLine(s)}</span>
              </td>
              <td className="py-1 pr-3 text-text-muted">
                {s.decision_note || s.note || '—'}
                <Thumbnails s={s} small />
              </td>
              {admin && (
                <td className="py-1 text-right">
                  <Button variant="ghost" size="sm" onClick={() => reopen(s)} disabled={busy} aria-label={`Reopen ${possessive(s.guild_name)} ${s.boss}`}>
                    Reopen
                  </Button>
                  {s.status === 'approved' && (
                    <span className="block max-w-[14rem] text-[0.72rem] text-text-muted">Reopening removes the kill this approval recorded.</span>
                  )}
                </td>
              )}
            </tr>
          ))}
        </tbody>
      </table>
    </>
  )
}

export function SubmissionsReview({ admin = false, reloadKey = 0, onChange }: {
  /** Admins may reopen decided submissions. */
  admin?: boolean
  /** Bumped by the page when another section changed something. */
  reloadKey?: number
  /** Told after this section changes something. */
  onChange?: () => void
}) {
  const [status, setStatus] = useState<SubmissionStatus>('pending')
  const [msg, setMsg] = useState<string | null>(null)
  const { data, loading, error, refetch } = useFetch<{ submissions: CuratorSubmission[]; images_total_bytes?: number }>(
    `/api/admin/progression/submissions?status=${status}`,
  )
  const rows = data?.submissions ?? []
  useEffect(() => { if (reloadKey) refetch() }, [reloadKey, refetch])

  function decided(m: string) {
    setMsg(m)
    refetch()
    onChange?.()
  }

  return (
    <div>
      <p className={SECTION_TITLE_CLS}>
        Kill submissions{status === 'pending' && data ? ` (${rows.length} pending)` : ''}
      </p>
      <div className="card flex flex-col gap-3">
        {data?.images_total_bytes != null && (
          <p className="m-0 text-[0.75rem] text-text-muted">
            Screenshots stored: {fmtBytes(data.images_total_bytes)}
          </p>
        )}
        <div className="flex gap-1.5 flex-wrap">
          {STATUSES.map(s => (
            <FilterPill key={s} active={status === s} onClick={() => { setStatus(s); setMsg(null) }}>
              {s.charAt(0).toUpperCase() + s.slice(1)}
            </FilterPill>
          ))}
        </div>
        {msg && <p className="m-0 text-[0.8rem] text-text">{msg}</p>}
        {loading && <p className="m-0 text-[0.8rem] text-text-muted">Loading…</p>}
        {error && <p className="m-0 text-[0.8rem] text-danger">{error}</p>}
        {!loading && !error && data && rows.length === 0 && (
          <p className="m-0 text-[0.8rem] text-text-muted">
            {status === 'pending' ? 'No submissions waiting for review.' : `No ${status} submissions.`}
          </p>
        )}
        {!loading && rows.length > 0 && (status === 'pending' ? (
          <ul className="m-0 p-0 list-none flex flex-col gap-3">
            {rows.map(s => <PendingItem key={s.id} s={s} onDecided={decided} />)}
          </ul>
        ) : (
          <History rows={rows} admin={admin} onDecided={decided} />
        ))}
      </div>
    </div>
  )
}
