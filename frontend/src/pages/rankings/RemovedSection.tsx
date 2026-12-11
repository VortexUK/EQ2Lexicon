/**
 * RemovedSection — admin-only list of removed progression specials and
 * hand-recorded kills (/rankings/progression/manage), with who removed each
 * and when, and a Restore button (a 409 `detail`, e.g. a name now taken, is
 * shown). Routes: GET /api/admin/progression/removed,
 * POST …/specials/{id}/restore, POST …/kills/{id}/restore.
 */
import { useEffect, useState } from 'react'

import { Badge, Button } from '../../components/ui'
import { fmtLocalDateTimeSeconds, possessive } from '../../formatters'
import { useFetch } from '../../hooks/useFetch'
import { toErrorMessage } from '../../lib/errors'
import { SECTION_TITLE_CLS } from '../admin/types'
import { expectOk, JSON_POST } from './killForm'
import type { RemovedKill, RemovedSpecial } from './types'

function removedBy(name: string | null, at: number): string {
  return `removed${name ? ` by ${name}` : ''} · ${fmtLocalDateTimeSeconds(at)}`
}

export function RemovedSection({ reloadKey = 0, onChange }: { reloadKey?: number; onChange?: () => void }) {
  const { data, error, refetch } = useFetch<{ specials: RemovedSpecial[]; kills: RemovedKill[] }>('/api/admin/progression/removed')
  useEffect(() => { if (reloadKey) refetch() }, [reloadKey, refetch])
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState<string | null>(null)
  const specials = data?.specials ?? []
  const kills = data?.kills ?? []

  async function restore(url: string, label: string) {
    setBusy(true)
    setMsg(null)
    try {
      await expectOk(await fetch(url, { ...JSON_POST, body: '{}' }))
      setMsg(`Restored ${label}.`)
      refetch()
      onChange?.()
    } catch (err) {
      setMsg(toErrorMessage(err))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div>
      <p className={SECTION_TITLE_CLS}>Removed{data ? ` (${specials.length + kills.length})` : ''}</p>
      <div className="card flex flex-col gap-3">
        {msg && <p className="m-0 text-[0.8rem] text-text">{msg}</p>}
        {error && <p className="m-0 text-[0.8rem] text-danger">{error}</p>}
        {data && specials.length === 0 && kills.length === 0 && (
          <p className="m-0 text-[0.8rem] text-text-muted">Nothing has been removed.</p>
        )}
        {specials.length > 0 && (
          <table className="w-full text-[0.82rem]">
            <thead>
              <tr className="text-left text-text-muted">
                <th className="py-1 pr-3">Special</th>
                <th className="py-1 pr-3">Points</th>
                <th className="py-1 pr-3">Removed</th>
                <th className="py-1" />
              </tr>
            </thead>
            <tbody>
              {specials.map(s => (
                <tr key={s.id} className="border-t border-border align-top">
                  <td className="py-1 pr-3">
                    {s.name} <span className="text-text-muted text-[0.75rem]">{s.expansion_short}</span>
                  </td>
                  <td className="py-1 pr-3 text-text-muted tabular-nums">{s.points_top} → {s.points_floor}</td>
                  <td className="py-1 pr-3 text-text-muted tabular-nums">{removedBy(s.deleted_by_name, s.deleted_at)}</td>
                  <td className="py-1 text-right">
                    <Button
                      variant="secondary"
                      size="sm"
                      disabled={busy}
                      aria-label={`Restore special ${s.name}`}
                      onClick={() => restore(`/api/admin/progression/specials/${s.id}/restore`, `the special ${s.name}`)}
                    >
                      Restore
                    </Button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {kills.length > 0 && (
          <table className="w-full text-[0.82rem]">
            <thead>
              <tr className="text-left text-text-muted">
                <th className="py-1 pr-3">Guild</th>
                <th className="py-1 pr-3">Boss</th>
                <th className="py-1 pr-3">Killed at</th>
                <th className="py-1 pr-3">Removed</th>
                <th className="py-1" />
              </tr>
            </thead>
            <tbody>
              {kills.map(k => {
                const boss = k.special_name ?? k.boss ?? '—'
                return (
                  <tr key={k.id} className="border-t border-border align-top">
                    <td className="py-1 pr-3">{k.guild_name}</td>
                    <td className="py-1 pr-3">
                      {boss}{' '}
                      {k.special_id != null
                        ? <Badge variant="gold">Special</Badge>
                        : <span className="text-text-muted text-[0.75rem]">{k.zone}</span>}
                    </td>
                    <td className="py-1 pr-3 text-text-muted tabular-nums whitespace-nowrap">{fmtLocalDateTimeSeconds(k.killed_at)}</td>
                    <td className="py-1 pr-3 text-text-muted tabular-nums">{removedBy(k.deleted_by_name, k.deleted_at)}</td>
                    <td className="py-1 text-right">
                      <Button
                        variant="secondary"
                        size="sm"
                        disabled={busy}
                        aria-label={`Restore ${possessive(k.guild_name)} kill of ${boss}`}
                        onClick={() => restore(`/api/admin/progression/kills/${k.id}/restore`, `${possessive(k.guild_name)} kill of ${boss}`)}
                      >
                        Restore
                      </Button>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        )}
      </div>
    </div>
  )
}
