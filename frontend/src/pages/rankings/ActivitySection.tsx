/**
 * ActivitySection — admin-only log of progression curation
 * (/rankings/progression/manage): newest first, time to the second, who,
 * and a plain-words description built from the action, guild and target,
 * plus the reason or changed time from `detail`. "Load more" pages back with
 * `next_before`. Unknown actions render as their raw action text.
 * Route: GET /api/admin/progression/activity?limit=100&before=<id>.
 */
import { useCallback, useEffect, useRef, useState } from 'react'

import { Button } from '../../components/ui'
import { fmtLocalDateTimeSeconds, fmtNum, possessive } from '../../formatters'
import { handle } from '../../lib/api'
import { toErrorMessage } from '../../lib/errors'
import { SECTION_TITLE_CLS } from '../admin/types'
import type { ActivityEntry } from './types'

const PAGE = 100

/** Plain-words description of an activity entry, without the actor. */
export function describeActivity(e: Pick<ActivityEntry, 'action' | 'guild_name' | 'target'>): string {
  const guild = e.guild_name ?? 'a guild'
  const guilds = possessive(e.guild_name ?? 'a guild')
  const target = e.target ?? 'a boss'
  switch (e.action) {
    case 'submission_created': return `submitted ${guilds} kill of ${target}`
    case 'submission_approved': return `approved ${guilds} kill of ${target}`
    case 'submission_rejected': return `rejected ${guilds} kill of ${target}`
    case 'submission_reopened': return `reopened ${guilds} submission for ${target}`
    case 'submission_purged': return `purged ${guilds} submission for ${target}`
    case 'special_added': return `added the special ${target}`
    case 'special_removed': return `removed the special ${target}`
    case 'special_restored': return `restored the special ${target}`
    case 'kill_recorded': return `recorded a kill of ${target} for ${guild}`
    case 'kill_imported': return `imported a kill of ${target} for ${guild}`
    case 'kill_removed': return `removed ${guilds} kill of ${target}`
    case 'kill_restored': return `restored ${guilds} kill of ${target}`
    default: return e.action
  }
}

const num = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) ? v : null)
const str = (v: unknown): string | null => (typeof v === 'string' && v.trim() ? v : null)

/** The reason, changed kill time and points carried in `detail`, if any. */
export function describeDetail(detail: Record<string, unknown> | null): string | null {
  if (!detail) return null
  const parts: string[] = []
  const reason = str(detail.reason)
  if (reason) parts.push(`Reason: ${reason}`)
  const oldAt = num(detail.old_killed_at)
  const newAt = num(detail.new_killed_at)
  const at = num(detail.killed_at)
  if (oldAt != null && newAt != null) {
    parts.push(`Kill time ${fmtLocalDateTimeSeconds(oldAt)} → ${fmtLocalDateTimeSeconds(newAt)}`)
  } else if (newAt != null || at != null) {
    parts.push(`Killed ${fmtLocalDateTimeSeconds((newAt ?? at)!)}`)
  }
  const points = num(detail.points)
  if (points != null) parts.push(`${fmtNum(points)} points`)
  return parts.length ? parts.join(' · ') : null
}

export function ActivitySection({ reloadKey = 0 }: { reloadKey?: number }) {
  const [entries, setEntries] = useState<ActivityEntry[]>([])
  const [nextBefore, setNextBefore] = useState<number | null>(null)
  const [loaded, setLoaded] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const seq = useRef(0)

  const load = useCallback(async (before: number | null) => {
    const mine = ++seq.current
    setLoading(true)
    setError(null)
    try {
      const url = `/api/admin/progression/activity?limit=${PAGE}${before != null ? `&before=${before}` : ''}`
      const d = await handle<{ entries: ActivityEntry[]; next_before: number | null }>(await fetch(url, { credentials: 'include' }))
      if (mine !== seq.current) return
      setEntries(prev => (before == null ? d.entries : [...prev, ...d.entries]))
      setNextBefore(d.next_before)
      setLoaded(true)
    } catch (err) {
      if (mine === seq.current) setError(toErrorMessage(err))
    } finally {
      if (mine === seq.current) setLoading(false)
    }
  }, [])

  useEffect(() => { void load(null) }, [load, reloadKey])

  return (
    <div>
      <p className={SECTION_TITLE_CLS}>Activity</p>
      <div className="card flex flex-col gap-3">
        {error && <p className="m-0 text-[0.8rem] text-danger">{error}</p>}
        {loaded && entries.length === 0 && <p className="m-0 text-[0.8rem] text-text-muted">No activity yet.</p>}
        {entries.length > 0 && (
          <table className="w-full text-[0.82rem]">
            <thead>
              <tr className="text-left text-text-muted">
                <th className="py-1 pr-3">When</th>
                <th className="py-1 pr-3">Who</th>
                <th className="py-1">What</th>
              </tr>
            </thead>
            <tbody>
              {entries.map(e => {
                const extra = describeDetail(e.detail)
                return (
                  <tr key={e.id} className="border-t border-border align-top">
                    <td className="py-1 pr-3 tabular-nums whitespace-nowrap text-text-muted">{fmtLocalDateTimeSeconds(e.at)}</td>
                    <td className="py-1 pr-3 whitespace-nowrap">{e.actor_name ?? '—'}</td>
                    <td className="py-1">
                      {describeActivity(e)}
                      {e.zone && <span className="text-text-muted"> ({e.zone})</span>}
                      {extra && <span className="block text-[0.75rem] text-text-muted">{extra}</span>}
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        )}
        {loading && <p className="m-0 text-[0.8rem] text-text-muted">Loading…</p>}
        {nextBefore != null && !loading && (
          <div>
            <Button variant="secondary" size="sm" onClick={() => load(nextBefore)}>Load more</Button>
          </div>
        )}
      </div>
    </div>
  )
}
