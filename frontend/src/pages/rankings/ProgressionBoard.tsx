/**
 * ProgressionBoard — the guild progression view of the Rankings page.
 *
 * Guilds earn points for their first kill of each raid boss in an expansion:
 * full points for the server first, falling (each hour when
 * `scoring.step === 'hour'`) to the floor from day `scoring.days` on.
 * Admin-defined "specials" (contested bosses and the like) score the same
 * way. The table has one `killed/total` column per raid zone, in the order
 * the API sends `zones`, plus Specials; hovering, focusing or tapping a cell
 * opens a panel with that guild's kills there (KillsPopover.tsx).
 * Data: GET /api/rankings/progression?xpac=<short> (xpac omitted = the
 * server's current expansion).
 */
import { Link } from 'react-router-dom'

import { Card } from '../../components/ui'
import { useFetch } from '../../hooks/useFetch'
import { fmtNum } from '../../formatters'
import { KillsCell, KillsPanel, specialRows, useKillsPopover, zoneRows } from './KillsPopover'
import type { ProgressionResponse } from './types'

export { fmtBehind } from './KillsPopover'
export type { ProgressionGuild, ProgressionKill, ProgressionResponse } from './types'

/** Cell key: [guild, zone] — zone null for the Specials column. */
const cellKey = (guild: string, zone: string | null) => JSON.stringify([guild, zone])

function scoringRule({ top, floor, days, step }: ProgressionResponse['scoring']): string {
  return step === 'hour'
    ? `${top} points for the server first, falling each hour to ${floor} from day ${days}.`
    : `${top} points for a kill within a day of the server first, falling to ${floor} from day ${days}.`
}

/** Narrow header for a count column; long zone names wrap to at most three lines. */
function CountTh({ label }: { label: string }) {
  return (
    <th className="px-1 py-2 text-center align-bottom min-w-[3.25rem] max-w-[5.5rem] text-[0.6rem] leading-tight whitespace-normal" title={label}>
      <span className="line-clamp-3">{label}</span>
    </th>
  )
}

/** The panel for whichever cell is open. */
function OpenPanel({ data, popover }: { data: ProgressionResponse; popover: ReturnType<typeof useKillsPopover> }) {
  if (!popover.open) return null
  const [guildName, zoneName] = JSON.parse(popover.open.key) as [string, string | null]
  const guild = data.guilds.find(g => g.guild_name === guildName)
  if (!guild) return null
  if (zoneName == null) {
    return <KillsPanel title="Specials" rows={specialRows(data.specials, guild.kills)} popover={popover} />
  }
  const zone = (data.zones ?? []).find(z => z.zone === zoneName)
  if (!zone) return null
  return (
    <KillsPanel
      title={zone.zone}
      rows={zoneRows(zone, guild.kills)}
      clear={{ clear: guild.zone_clears?.[zone.zone], killed: guild.zone_kills?.[zone.zone] ?? 0, total: zone.bosses_total }}
      popover={popover}
    />
  )
}

export default function ProgressionBoard({ xpac }: { xpac?: string }) {
  const url = xpac
    ? `/api/rankings/progression?xpac=${encodeURIComponent(xpac)}`
    : '/api/rankings/progression'
  const { data, loading, error } = useFetch<ProgressionResponse>(url)
  const popover = useKillsPopover()

  if (loading) return <p className="text-text-muted">Loading…</p>
  if (error) return <p className="text-danger">Couldn't load the progression board: {error}</p>
  if (!data) return null

  const zones = data.zones ?? []
  const showSpecials = (data.specials_total ?? 0) > 0
  return (
    <>
      <p className="mb-3 text-sm text-text-muted">{scoringRule(data.scoring)}</p>
      {data.guilds.length === 0 ? (
        <p className="text-text-muted">No kills recorded for this expansion yet.</p>
      ) : (
        <Card className="p-0 overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="text-text-muted text-left text-[0.72rem] uppercase tracking-wide border-b border-border">
                <th className="px-3 py-2 align-bottom">Rank</th>
                <th className="px-3 py-2 align-bottom">Guild</th>
                {zones.map(z => <CountTh key={z.zone} label={z.zone} />)}
                {showSpecials && <CountTh label="Specials" />}
                <th className="px-3 py-2 align-bottom text-right">Points</th>
                <th className="px-3 py-2 align-bottom text-right">Server firsts</th>
              </tr>
            </thead>
            <tbody>
              {data.guilds.map(g => (
                <tr key={g.guild_name} className="border-b border-border/40 hover:bg-surface/60">
                  <td className="px-3 py-2 tabular-nums">{g.rank}</td>
                  <td className="px-3 py-2">
                    <Link to={`/guild/${encodeURIComponent(g.guild_name)}`} className="text-text underline decoration-dotted underline-offset-2">
                      {g.guild_name}
                    </Link>
                  </td>
                  {zones.map(z => (
                    <KillsCell
                      key={z.zone}
                      cellKey={cellKey(g.guild_name, z.zone)}
                      label={`${g.guild_name} — ${z.zone}`}
                      killed={g.zone_kills?.[z.zone] ?? 0}
                      total={z.bosses_total}
                      popover={popover}
                    />
                  ))}
                  {showSpecials && (
                    <KillsCell
                      cellKey={cellKey(g.guild_name, null)}
                      label={`${g.guild_name} — Specials`}
                      killed={g.specials_killed ?? 0}
                      total={data.specials_total}
                      popover={popover}
                    />
                  )}
                  <td className="px-3 py-2 text-right tabular-nums font-bold text-gold">{fmtNum(g.points)}</td>
                  <td className="px-3 py-2 text-right tabular-nums">{g.server_firsts}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </Card>
      )}
      <OpenPanel data={data} popover={popover} />
    </>
  )
}
