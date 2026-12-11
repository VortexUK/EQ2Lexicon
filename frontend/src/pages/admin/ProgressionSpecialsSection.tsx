/**
 * ProgressionSpecialsSection — curator upkeep for the guild progression board,
 * mounted on /rankings/progression/manage (ProgressionManagePage).
 *
 * A "special" is a boss the board cannot see from parses (a contested mob,
 * an event kill): curators name it, give it an expansion and a top/floor point
 * value, and record which guild killed it and when. The board scores those
 * kills on the same curve as parsed first kills. Recording a kill for a guild
 * that already has one replaces it.
 * Adding and removing a special is admin-only: the add form and each Remove
 * button show only when the list says `can_manage_specials` (or, from an
 * older API without the field, when the page says the user is an admin).
 * Curators still see the list and record or remove kills. A `shadowed`
 * special shares its name with a listed raid boss, so the board ignores it.
 * Routes: GET/POST /api/admin/progression/specials, DELETE …/specials/{id},
 * POST …/specials/{id}/kills, DELETE /api/admin/progression/kills/{id}.
 */
import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'

import { Badge, Button } from '../../components/ui'
import { fmtLocalDateTimeSeconds, possessive } from '../../formatters'
import { useFetch } from '../../hooks/useFetch'
import { handle } from '../../lib/api'
import { toErrorMessage } from '../../lib/errors'
import { GuildNameInput } from '../rankings/GuildNameInput'
import { datetimeLocalToEpoch, expectOk, JSON_POST, LABEL_CLS, LocalTimeHint, OWN_GUILD_REMOVE_NOTE } from '../rankings/killForm'
import { INPUT_CLS, SECTION_TITLE_CLS } from './types'

interface SpecialKill {
  id: number
  guild_name: string
  killed_at: number
  note: string | null
  /** False when the curator is in this guild. Missing = true (older API). */
  can_remove?: boolean
  recorded_by_name?: string | null
}
interface Special {
  id: number
  name: string
  expansion_short: string
  points_top: number
  points_floor: number
  created_by_name?: string | null
  /** Its name is now a listed raid boss, so the board ignores it. */
  shadowed?: boolean
  kills: SpecialKill[]
}
interface SpecialsList {
  specials: Special[]
  /** Admin-only: may add and remove specials. Missing on older APIs. */
  can_manage_specials?: boolean
}
interface ProgressionMeta { expansion: string; expansions: { short: string; name: string }[] }

function SpecialBlock({ special, busy, run, xpacName, canManage }: {
  special: Special
  busy: boolean
  run: (action: () => Promise<string>) => Promise<boolean>
  xpacName: string
  canManage: boolean
}) {
  const [guild, setGuild] = useState('')
  const [date, setDate] = useState('')
  const [note, setNote] = useState('')
  const killedAt = datetimeLocalToEpoch(date)

  async function record() {
    if (!guild.trim() || killedAt == null) return
    const ok = await run(async () => {
      const r = await fetch(`/api/admin/progression/specials/${special.id}/kills`, {
        ...JSON_POST,
        body: JSON.stringify({ guild_name: guild.trim(), killed_at: killedAt, note: note.trim() || null }),
      })
      await handle<SpecialKill>(r)
      return `Recorded ${guild.trim()} on ${special.name}.`
    })
    if (ok) {
      setGuild('')
      setDate('')
      setNote('')
    }
  }

  function removeSpecial() {
    if (!window.confirm(`Remove ${special.name} and its ${special.kills.length} recorded kill(s)?`)) return
    void run(async () => {
      await expectOk(await fetch(`/api/admin/progression/specials/${special.id}`, { method: 'DELETE', credentials: 'include' }))
      return `Removed ${special.name}.`
    })
  }

  function removeKill(k: SpecialKill) {
    if (!window.confirm(`Remove ${possessive(k.guild_name)} kill of ${special.name}?`)) return
    void run(async () => {
      await expectOk(await fetch(`/api/admin/progression/kills/${k.id}`, { method: 'DELETE', credentials: 'include' }))
      return `Removed ${possessive(k.guild_name)} kill of ${special.name}.`
    })
  }

  return (
    <div className="border-t border-border pt-3 flex flex-col gap-2">
      <div className="flex items-baseline gap-3 flex-wrap">
        <span className="font-semibold text-text">{special.name}</span>
        <span className="text-[0.8rem] text-text-muted">{xpacName}</span>
        <span className="text-[0.8rem] text-text-muted">{special.points_top} → {special.points_floor} points</span>
        {special.created_by_name && <span className="text-[0.8rem] text-text-muted">added by {special.created_by_name}</span>}
        {special.shadowed && <Badge variant="warning">Now a listed boss: ignored on the board</Badge>}
        {canManage && (
          <Button variant="ghost" size="sm" className="ml-auto" onClick={removeSpecial} disabled={busy} aria-label={`Remove special ${special.name}`}>
            Remove
          </Button>
        )}
      </div>

      {special.kills.length === 0 ? (
        <p className="text-[0.8rem] text-text-muted m-0">No kills recorded.</p>
      ) : (
        <table className="w-full text-[0.82rem]">
          <thead>
            <tr className="text-left text-text-muted">
              <th className="py-1 pr-3">Guild</th>
              <th className="py-1 pr-3">Killed at</th>
              <th className="py-1 pr-3">Note</th>
              <th className="py-1" />
            </tr>
          </thead>
          <tbody>
            {special.kills.map(k => (
              <tr key={k.id} className="border-t border-border/40 align-top">
                <td className="py-1 pr-3">
                  <Link to={`/guild/${encodeURIComponent(k.guild_name)}`} className="text-gold">{k.guild_name}</Link>
                </td>
                <td className="py-1 pr-3 text-text-muted whitespace-nowrap tabular-nums">
                  {fmtLocalDateTimeSeconds(k.killed_at)}
                  {k.recorded_by_name && <span className="block text-[0.72rem]">recorded by {k.recorded_by_name}</span>}
                </td>
                <td className="py-1 pr-3 text-text-muted">{k.note || '—'}</td>
                <td className="py-1 text-right">
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => removeKill(k)}
                    disabled={busy || k.can_remove === false}
                    aria-label={`Remove ${possessive(k.guild_name)} kill`}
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

      <div className="flex items-end gap-2 flex-wrap">
        <label className={`${LABEL_CLS} min-w-[200px]`}>
          Guild
          <GuildNameInput id={`progression-guilds-${special.id}`} value={guild} onChange={setGuild} />
        </label>
        <label className={LABEL_CLS}>
          Killed at
          <input
            type="datetime-local"
            step="1"
            className={`${INPUT_CLS} [color-scheme:dark]`}
            value={date}
            onChange={e => setDate(e.target.value)}
            aria-label="Kill date"
          />
        </label>
        <label className={`${LABEL_CLS} min-w-[200px]`}>
          Note
          <input className={INPUT_CLS} value={note} onChange={e => setNote(e.target.value)} placeholder="Optional" aria-label="Kill note" />
        </label>
        <Button variant="secondary" size="sm" onClick={record} disabled={busy || !guild.trim() || killedAt == null}>
          Record kill
        </Button>
      </div>
      <LocalTimeHint value={date} />
    </div>
  )
}

export function ProgressionSpecialsSection({ admin = false, reloadKey = 0, onChange }: {
  /** The user is an admin: the fallback when the list lacks `can_manage_specials`. */
  admin?: boolean
  /** Bumped by the page when another section changed something. */
  reloadKey?: number
  /** Told after this section changes something. */
  onChange?: () => void
} = {}) {
  const [data, setData] = useState<SpecialsList | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState<string | null>(null)
  const [name, setName] = useState('')
  const [xpacPick, setXpacPick] = useState('')
  const [top, setTop] = useState('100')
  const [floor, setFloor] = useState('50')
  const { data: meta } = useFetch<ProgressionMeta>('/api/rankings/progression')
  const expansions = meta?.expansions ?? []
  const xpac = xpacPick || meta?.expansion || ''
  const xpacName = (short: string) => expansions.find(e => e.short === short)?.name ?? short

  const load = useCallback(async () => {
    setError(null)
    try {
      const r = await fetch('/api/admin/progression/specials', { credentials: 'include' })
      setData(await handle<SpecialsList>(r))
    } catch (err) {
      setError(toErrorMessage(err))
    }
  }, [])

  useEffect(() => { void load() }, [load, reloadKey])

  /** Run one mutation, report its message (or the server's error) and reload. */
  const run = useCallback(async (action: () => Promise<string>): Promise<boolean> => {
    setBusy(true)
    setMsg(null)
    try {
      setMsg(await action())
      await load()
      onChange?.()
      return true
    } catch (err) {
      setMsg(toErrorMessage(err))
      return false
    } finally {
      setBusy(false)
    }
  }, [load, onChange])

  const canManage = data?.can_manage_specials ?? admin
  const topN = Number(top)
  const floorN = Number(floor)
  const canAdd = !!name.trim() && !!xpac && top !== '' && floor !== '' && Number.isFinite(topN) && Number.isFinite(floorN)

  async function add() {
    if (!canAdd) return
    const ok = await run(async () => {
      const r = await fetch('/api/admin/progression/specials', {
        ...JSON_POST,
        body: JSON.stringify({ name: name.trim(), expansion_short: xpac, points_top: topN, points_floor: floorN }),
      })
      const s = await handle<Special>(r)
      return `Added ${s.name}.`
    })
    if (ok) setName('')
  }

  return (
    <div>
      <p className={SECTION_TITLE_CLS}>
        Progression specials{data ? ` (${data.specials.length})` : ''}
      </p>
      <div className="card flex flex-col gap-3">
        <p className="text-[0.8rem] text-text-muted m-0">
          Bosses the progression board cannot see from parses. Record each guild's kill by hand; it scores on the
          same curve as a parsed first kill, from the top value down to the bottom value.
        </p>

        {canManage && <div className="flex items-end gap-2 flex-wrap">
          <label className={`${LABEL_CLS} min-w-[220px]`}>
            Name
            <input className={INPUT_CLS} value={name} onChange={e => setName(e.target.value)} placeholder="Boss name" aria-label="Special name" />
          </label>
          <label className={LABEL_CLS}>
            Expansion
            <select className={`${INPUT_CLS} cursor-pointer`} value={xpac} onChange={e => setXpacPick(e.target.value)} aria-label="Expansion">
              {expansions.length === 0 && <option value="">—</option>}
              {expansions.map(e => <option key={e.short} value={e.short}>{e.name}</option>)}
            </select>
          </label>
          <label className={`${LABEL_CLS} w-24`}>
            Top points
            <input type="number" className={INPUT_CLS} value={top} onChange={e => setTop(e.target.value)} aria-label="Top points" />
          </label>
          <label className={`${LABEL_CLS} w-24`}>
            Bottom points
            <input type="number" className={INPUT_CLS} value={floor} onChange={e => setFloor(e.target.value)} aria-label="Bottom points" />
          </label>
          <Button variant="primary" size="sm" onClick={add} disabled={busy || !canAdd}>Add special</Button>
        </div>}

        {msg && <p className="text-[0.8rem] text-text m-0">{msg}</p>}
        {error && <p className="text-[0.8rem] text-danger m-0">{error}</p>}

        {data && data.specials.length === 0 && (
          <p className="text-[0.8rem] text-text-muted m-0">No specials defined.</p>
        )}
        {data?.specials.map(s => (
          <SpecialBlock key={s.id} special={s} busy={busy} run={run} xpacName={xpacName(s.expansion_short)} canManage={canManage} />
        ))}
      </div>
    </div>
  )
}
