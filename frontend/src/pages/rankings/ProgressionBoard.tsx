/**
 * ProgressionBoard — the guild progression view of the Rankings page.
 *
 * Guilds earn points for their first kill of each raid boss in an expansion.
 * Two scoring systems, switched by the By time / By place tabs (`scoring`
 * prop, owned by the page so it can live in the URL): by time (default) is
 * full points for the server first, falling (each hour when
 * `scoring.step === 'hour'`) to the floor from day `scoring.days` on; by
 * place is full points for the first guild and `scoring.step_points` fewer
 * for each place after, never below the floor.
 * Admin-defined "specials" (contested bosses and the like) score the same
 * way. The table has one `killed/total` column per raid zone, in the order
 * the API sends `zones`, plus Specials; hovering, focusing or tapping a cell
 * opens a panel with that guild's kills there (KillsPopover.tsx).
 * Data: GET /api/rankings/progression?xpac=<short>&scoring=place (xpac
 * omitted = the server's current expansion; scoring omitted = by time).
 */
import { Link } from 'react-router-dom'

import { Card } from '../../components/ui'
import { TabButton } from '../../components/ui/TabButton'
import { useFetch } from '../../hooks/useFetch'
import { fmtNum } from '../../formatters'
import { KillsCell, KillsPanel, specialRows, useKillsPopover, zoneRows } from './KillsPopover'
import type { ProgressionResponse, ScoringMode } from './types'

export { fmtBehind } from './KillsPopover'
export type { ProgressionGuild, ProgressionKill, ProgressionResponse, ScoringMode } from './types'

/** Cell key: [guild, zone] — zone null for the Specials column. */
const cellKey = (guild: string, zone: string | null) => JSON.stringify([guild, zone])

function scoringRule({ mode, top, floor, days, step, step_points }: ProgressionResponse['scoring']): string {
  if (mode === 'place') {
    return `${top} points for the first guild to kill a boss, ${step_points ?? 10} fewer for each place after, never less than ${floor}.`
  }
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

const SCORING_TABS: { mode: ScoringMode; label: string }[] = [
  { mode: 'time', label: 'By time' },
  { mode: 'place', label: 'By place' },
]

interface Props {
  xpac?: string
  /** Active scoring system; the page owns it. Default by time. */
  scoring?: ScoringMode
  /** Omit to hide the tabs. */
  onScoring?: (mode: ScoringMode) => void
}

export default function ProgressionBoard({ xpac, scoring = 'time', onScoring }: Props) {
  const query = new URLSearchParams()
  if (xpac) query.set('xpac', xpac)
  if (scoring !== 'time') query.set('scoring', scoring)
  const qs = query.toString()
  const { data, loading, error } = useFetch<ProgressionResponse>(`/api/rankings/progression${qs ? `?${qs}` : ''}`)
  const popover = useKillsPopover()

  const tabs = onScoring && (
    <div className="mb-3 flex border-b border-border" role="group" aria-label="Scoring system">
      {SCORING_TABS.map(t => (
        <TabButton key={t.mode} active={scoring === t.mode} onClick={() => onScoring(t.mode)}>
          {t.label}
        </TabButton>
      ))}
    </div>
  )

  if (loading) return <>{tabs}<p className="text-text-muted">Loading…</p></>
  if (error) return <>{tabs}<p className="text-danger">Couldn't load the progression board: {error}</p></>
  if (!data) return null

  const zones = data.zones ?? []
  const showSpecials = (data.specials_total ?? 0) > 0
  return (
    <>
      {tabs}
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
