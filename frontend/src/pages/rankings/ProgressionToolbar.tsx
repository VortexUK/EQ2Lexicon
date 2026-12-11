/**
 * ProgressionToolbar — sits above the progression board.
 *
 * Officers (anyone GET …/submit-options returns guilds for) get "Submit a
 * kill" (SubmitKillModal) and a collapsible list of their guild's submissions
 * (GET …/submissions/mine) with each one's status and any rejection reason.
 * Progression curators get a "Manage" link to /rankings/progression/manage.
 * Renders nothing for everyone else.
 */
import { useState } from 'react'
import { Link } from 'react-router-dom'

import { Badge, Button, Card } from '../../components/ui'
import { fmtLocalDateTimeSeconds } from '../../formatters'
import { isProgressionCurator, useAuth } from '../../hooks/useAuth'
import { useFetch } from '../../hooks/useFetch'
import { SubmitKillModal } from './SubmitKillModal'
import { SUBMISSION_BADGE, type Submission, type SubmitOptions } from './types'

function MySubmissions({ data, loading, error }: { data: Submission[] | null; loading: boolean; error: string | null }) {
  if (loading) return <p className="m-0 text-sm text-text-muted">Loading…</p>
  if (error) return <p className="m-0 text-sm text-danger">Couldn't load your submissions: {error}</p>
  if (!data || data.length === 0) return <p className="m-0 text-sm text-text-muted">No submissions yet.</p>
  return (
    <Card className="p-0 overflow-x-auto">
      <table className="w-full text-[0.82rem]">
        <thead>
          <tr className="text-text-muted text-left text-[0.68rem] uppercase tracking-wide border-b border-border">
            <th className="px-3 py-2">Guild</th>
            <th className="px-3 py-2">Boss</th>
            <th className="px-3 py-2">Killed at</th>
            <th className="px-3 py-2">Status</th>
            <th className="px-3 py-2">Reason</th>
          </tr>
        </thead>
        <tbody>
          {data.map(s => (
            <tr key={s.id} className="border-b border-border/40 align-top">
              <td className="px-3 py-2">{s.guild_name}</td>
              <td className="px-3 py-2">
                {s.boss}{' '}
                {s.kind === 'special'
                  ? <Badge variant="gold">Special</Badge>
                  : s.zone && <span className="text-text-muted text-[0.75rem]">{s.zone}</span>}
              </td>
              <td className="px-3 py-2 tabular-nums whitespace-nowrap text-text-muted">{fmtLocalDateTimeSeconds(s.killed_at)}</td>
              <td className="px-3 py-2"><Badge variant={SUBMISSION_BADGE[s.status] ?? 'muted'}>{s.status}</Badge></td>
              <td className="px-3 py-2 text-text-muted">{s.status === 'rejected' && s.decision_note ? s.decision_note : ''}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </Card>
  )
}

export default function ProgressionToolbar({ xpac }: { xpac?: string }) {
  const auth = useAuth()
  const optionsUrl = `/api/rankings/progression/submit-options${xpac ? `?xpac=${encodeURIComponent(xpac)}` : ''}`
  const { data: options } = useFetch<SubmitOptions>(optionsUrl)
  const canSubmit = (options?.guilds?.length ?? 0) > 0
  const [formOpen, setFormOpen] = useState(false)
  const [mineOpen, setMineOpen] = useState(false)
  const [msg, setMsg] = useState<string | null>(null)
  const mine = useFetch<{ submissions: Submission[] }>(
    canSubmit && mineOpen ? '/api/rankings/progression/submissions/mine' : null,
  )
  const curator = isProgressionCurator(auth)

  if (!canSubmit && !curator) return null

  function submitted() {
    setFormOpen(false)
    setMsg('Submitted. A progression curator will review it.')
    if (mineOpen) mine.refetch()
    else setMineOpen(true)
  }

  return (
    <div className="mb-4 flex flex-col gap-2">
      <div className="flex items-center gap-3 flex-wrap">
        {canSubmit && (
          <>
            <Button variant="primary" size="sm" onClick={() => { setMsg(null); setFormOpen(true) }}>Submit a kill</Button>
            <button
              type="button"
              aria-expanded={mineOpen}
              onClick={() => setMineOpen(o => !o)}
              className="flex appearance-none items-center gap-1.5 border-0 bg-transparent p-0 text-sm text-gold cursor-pointer hover:text-gold-bright"
            >
              <span className={`text-[0.6rem] transition-transform duration-150 ${mineOpen ? 'rotate-90' : ''}`}>▶</span>
              Your guild's submissions
            </button>
          </>
        )}
        {curator && (
          <Link to="/rankings/progression/manage" className="ml-auto text-sm text-gold underline decoration-dotted underline-offset-2">
            Manage
          </Link>
        )}
      </div>
      {msg && <p className="m-0 text-sm text-text">{msg}</p>}
      {canSubmit && mineOpen && (
        <MySubmissions data={mine.data?.submissions ?? null} loading={mine.loading} error={mine.error} />
      )}
      {formOpen && options && (
        <SubmitKillModal options={options} onClose={() => setFormOpen(false)} onSubmitted={submitted} />
      )}
    </div>
  )
}
