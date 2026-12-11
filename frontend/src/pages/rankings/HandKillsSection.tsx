/**
 * HandKillsSection — kills a progression curator recorded by hand
 * (/rankings/progression/manage), for a raid boss or a special.
 *
 * Lists GET /api/admin/progression/kills with Remove (DELETE …/kills/{id})
 * and records one with POST /api/admin/progression/kills: `{zone, boss}` or
 * `{special_id}`, plus guild_name, killed_at (epoch seconds from a local
 * date-time to the second) and an optional note. The boss list comes from
 * GET /api/rankings/progression/submit-options for the chosen expansion.
 * Each kill shows who recorded it; a curator in that guild (`can_remove`
 * false) cannot remove it, and a 403 `detail` from the server is shown.
 */
import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'

import { Badge, Button } from '../../components/ui'
import { fmtLocalDateTimeSeconds, possessive } from '../../formatters'
import { useFetch } from '../../hooks/useFetch'
import { handle } from '../../lib/api'
import { toErrorMessage } from '../../lib/errors'
import { INPUT_CLS, SECTION_TITLE_CLS } from '../admin/types'
import { GuildNameInput } from './GuildNameInput'
import {
  BossSelect, datetimeLocalToEpoch, expectOk, JSON_POST, LABEL_CLS, LocalTimeHint, OWN_GUILD_REMOVE_NOTE, targetFields,
} from './killForm'
import type { HandKill, KillTarget, SubmitOptions } from './types'

interface ProgressionMeta { expansion: string; expansions: { short: string; name: string }[] }

export function HandKillsSection({ reloadKey = 0, onChange }: {
  /** Bumped by the page when another section changed something. */
  reloadKey?: number
  /** Told after this section changes something. */
  onChange?: () => void
} = {}) {
  const { data: meta } = useFetch<ProgressionMeta>('/api/rankings/progression')
  const [xpacPick, setXpacPick] = useState('')
  const xpac = xpacPick || meta?.expansion || ''
  const { data: options } = useFetch<SubmitOptions>(
    xpac ? `/api/rankings/progression/submit-options?xpac=${encodeURIComponent(xpac)}` : null,
  )
  const kills = useFetch<{ kills: HandKill[] }>('/api/admin/progression/kills')
  const { refetch } = kills
  useEffect(() => { if (reloadKey) refetch() }, [reloadKey, refetch])

  const [guild, setGuild] = useState('')
  const [target, setTarget] = useState<KillTarget | null>(null)
  const [when, setWhen] = useState('')
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState<string | null>(null)
  const killedAt = datetimeLocalToEpoch(when)
  const canRecord = !busy && !!guild.trim() && !!target && killedAt != null

  async function run(action: () => Promise<string>): Promise<boolean> {
    setBusy(true)
    setMsg(null)
    try {
      setMsg(await action())
      kills.refetch()
      onChange?.()
      return true
    } catch (err) {
      setMsg(toErrorMessage(err))
      return false
    } finally {
      setBusy(false)
    }
  }

  async function record() {
    if (!canRecord || !target || killedAt == null) return
    const name = target.kind === 'boss' ? target.boss : target.name
    const ok = await run(async () => {
      await handle<HandKill>(await fetch('/api/admin/progression/kills', {
        ...JSON_POST,
        body: JSON.stringify({ ...targetFields(target), guild_name: guild.trim(), killed_at: killedAt, note: note.trim() || null }),
      }))
      return `Recorded ${guild.trim()} on ${name}.`
    })
    if (ok) {
      setGuild('')
      setWhen('')
      setNote('')
    }
  }

  function remove(k: HandKill) {
    const name = k.special_name ?? k.boss ?? 'this kill'
    if (!window.confirm(`Remove ${possessive(k.guild_name)} kill of ${name}?`)) return
    void run(async () => {
      await expectOk(await fetch(`/api/admin/progression/kills/${k.id}`, { method: 'DELETE', credentials: 'include' }))
      return `Removed ${possessive(k.guild_name)} kill of ${name}.`
    })
  }

  const rows = kills.data?.kills ?? []
  return (
    <div>
      <p className={SECTION_TITLE_CLS}>Kills recorded by hand{kills.data ? ` (${rows.length})` : ''}</p>
      <div className="card flex flex-col gap-3">
        <p className="text-[0.8rem] text-text-muted m-0">
          Kills the site has no parse for, recorded by a curator. They score on the same curve as a parsed first kill.
        </p>

        <div className="flex items-end gap-2 flex-wrap">
          <label className={LABEL_CLS}>
            Expansion
            <select className={`${INPUT_CLS} cursor-pointer`} aria-label="Expansion" value={xpac} onChange={e => { setXpacPick(e.target.value); setTarget(null) }}>
              {(meta?.expansions ?? []).length === 0 && <option value="">—</option>}
              {(meta?.expansions ?? []).map(e => <option key={e.short} value={e.short}>{e.name}</option>)}
            </select>
          </label>
          <label className={`${LABEL_CLS} min-w-[220px]`}>
            Boss
            <BossSelect targets={options?.targets ?? []} value={target} onChange={setTarget} />
          </label>
          <label className={`${LABEL_CLS} min-w-[200px]`}>
            Guild
            <GuildNameInput id="progression-hand-kill-guilds" value={guild} onChange={setGuild} />
          </label>
          <label className={LABEL_CLS}>
            Killed at
            <input
              type="datetime-local"
              step="1"
              className={`${INPUT_CLS} [color-scheme:dark]`}
              aria-label="Killed at"
              value={when}
              onChange={e => setWhen(e.target.value)}
            />
          </label>
          <label className={`${LABEL_CLS} min-w-[180px]`}>
            Note
            <input className={INPUT_CLS} aria-label="Note" placeholder="Optional" value={note} onChange={e => setNote(e.target.value)} />
          </label>
          <Button variant="primary" size="sm" onClick={record} disabled={!canRecord}>Record kill</Button>
        </div>
        <LocalTimeHint value={when} />

        {msg && <p className="text-[0.8rem] text-text m-0">{msg}</p>}
        {kills.error && <p className="text-[0.8rem] text-danger m-0">{kills.error}</p>}
        {kills.data && rows.length === 0 && <p className="text-[0.8rem] text-text-muted m-0">No kills recorded by hand.</p>}
        {rows.length > 0 && (
          <table className="w-full text-[0.82rem]">
            <thead>
              <tr className="text-left text-text-muted">
                <th className="py-1 pr-3">Guild</th>
                <th className="py-1 pr-3">Boss</th>
                <th className="py-1 pr-3">Killed at</th>
                <th className="py-1 pr-3">Note</th>
                <th className="py-1" />
              </tr>
            </thead>
            <tbody>
              {rows.map(k => (
                <tr key={k.id} className="border-t border-border align-top">
                  <td className="py-1 pr-3">
                    <Link to={`/guild/${encodeURIComponent(k.guild_name)}`} className="text-gold">{k.guild_name}</Link>
                  </td>
                  <td className="py-1 pr-3">
                    {k.special_id != null ? (
                      <>{k.special_name} <Badge variant="gold">Special</Badge></>
                    ) : (
                      <>{k.boss} <span className="text-text-muted text-[0.75rem]">{k.zone}</span></>
                    )}
                  </td>
                  <td className="py-1 pr-3 tabular-nums whitespace-nowrap text-text-muted">
                    {fmtLocalDateTimeSeconds(k.killed_at)}
                    {k.recorded_by_name && <span className="block text-[0.72rem]">recorded by {k.recorded_by_name}</span>}
                  </td>
                  <td className="py-1 pr-3 text-text-muted">{k.note || '—'}</td>
                  <td className="py-1 text-right">
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => remove(k)}
                      disabled={busy || k.can_remove === false}
                      aria-label={`Remove ${possessive(k.guild_name)} kill of ${k.special_name ?? k.boss}`}
                    >
                      Remove
                    </Button>
                    {k.can_remove === false && (
                      <span className="block max-w-[14rem] text-left text-[0.72rem] text-text-muted">{OWN_GUILD_REMOVE_NOTE}</span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </div>
  )
}
