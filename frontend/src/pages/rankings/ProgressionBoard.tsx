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
 * way. Clearing every zone of a wave (the zones the expansion launched with,
 * or its mid content) adds a bonus scored the same way from
 * `scoring.clear_bonus[wave]`; it is in the guild's `points`, itemised in the
 * Points cell, which also carries the guild's server-first count in brackets
 * (hover lists the bosses). The first three guilds to clear a wave wear a
 * gold, silver or bronze medal after their name (hover says for what).
 * The table has one `killed/total` column per raid zone, in the
 * order the API sends `zones`, a dotted divider before the first mid-content
 * zone, plus Specials; hovering, focusing or tapping a cell opens a panel
 * with that guild's kills there (KillsPopover.tsx).
 * Data: GET /api/rankings/progression?xpac=<short>&scoring=place (xpac
 * omitted = the server's current expansion; scoring omitted = by time).
 */
import { useLayoutEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'

import { Card } from '../../components/ui'
import { TabButton } from '../../components/ui/TabButton'
import { useFetch } from '../../hooks/useFetch'
import { fmtLocalDate, fmtNum } from '../../formatters'
import { KillsCell, KillsPanel, specialRows, useKillsPopover, zoneRows } from './KillsPopover'
import type { ProgressionGuild, ProgressionResponse, ProgressionWave, ScoringMode, Wave } from './types'
import { WAVE_LABELS, WAVE_ORDER, WAVE_ZONES, clearBonusRule, waveDividerIndex } from './waves'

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

/** The clear bonuses in a guild's total, for the Points cell: [sum, itemised title]. */
function clearBonuses(g: ProgressionGuild, waves: ProgressionWave[] | undefined): [number, string] {
  const clears = WAVE_ORDER.flatMap(k => (g.wave_clears?.[k] ? [[k, g.wave_clears[k]!] as const] : []))
  if (clears.length === 0) return [0, '']
  const label = (k: Wave) => (waves?.find(w => w.key === k)?.label ?? WAVE_LABELS[k]).toLowerCase()
  const bonus = clears.reduce((n, [, c]) => n + c.points, 0)
  const parts = clears.map(([k, c]) => `${fmtNum(c.points)} for clearing the ${label(k)} (${c.place === 1 ? 'server first' : `#${c.place}`})`)
  return [bonus, `${fmtNum(g.points - bonus)} from kills + ${parts.join(' + ')}`]
}

/** The bosses a guild killed first on the server, for the bracketed count's hover. */
function serverFirstsTitle(g: ProgressionGuild): string {
  return `Server firsts: ${g.kills.filter(k => k.server_first ?? k.place === 1).map(k => k.boss).join(', ')}`
}

const MEDALS = [
  { glyph: '\u{1F947}', name: 'Gold', ordinal: 'first' },
  { glyph: '\u{1F948}', name: 'Silver', ordinal: 'second' },
  { glyph: '\u{1F949}', name: 'Bronze', ordinal: 'third' },
]

/** A medal per wave the guild was among the first three to clear, after its name. */
function Medals({ g }: { g: ProgressionGuild }) {
  const earned = WAVE_ORDER.flatMap(k => {
    const c = g.wave_clears?.[k]
    return c && c.place <= MEDALS.length ? [[k, c] as const] : []
  })
  if (earned.length === 0) return null
  return (
    <span className="ml-1.5 whitespace-nowrap" data-medals>
      {earned.map(([k, c]) => {
        const medal = MEDALS[c.place - 1]
        const what = `${medal.name} medal: ${medal.ordinal} to clear ${WAVE_ZONES[k]}`
        return (
          <span key={k} role="img" className="cursor-help" aria-label={what} title={`${what}, on ${fmtLocalDate(c.cleared_at)}`}>
            {medal.glyph}
          </span>
        )
      })}
    </span>
  )
}

/** Narrow header for a count column; long zone names wrap to at most three lines. `divider` marks the column the wave line sits before. */
function CountTh({ label, divider }: { label: string; divider?: boolean }) {
  return (
    <th
      className="px-1 py-2 text-center align-bottom min-w-[3.25rem] max-w-[5.5rem] text-[0.6rem] leading-tight whitespace-normal"
      title={label}
      data-divider={divider || undefined}
    >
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

  // Two full-height overlays, each one element over the whole table so it
  // is continuous (a border or background per cell restarts in every row):
  // the dotted line between the launch and mid-content zones, and the band
  // that sets the Points column apart. Both are placed from the measured
  // header cells.
  const zones = data?.zones ?? []
  const divideAt = waveDividerIndex(zones)
  const tableRef = useRef<HTMLTableElement>(null)
  const [overlay, setOverlay] = useState<{ divider: number | null; points: { left: number; width: number } | null }>({
    divider: null,
    points: null,
  })
  useLayoutEffect(() => {
    const table = tableRef.current
    if (!table) {
      setOverlay({ divider: null, points: null })
      return
    }
    const measure = () => {
      const divider = divideAt < 0 ? null : table.querySelector<HTMLElement>('thead th[data-divider]')
      const points = table.querySelector<HTMLElement>('thead th[data-points]')
      setOverlay({
        divider: divider ? divider.offsetLeft : null,
        points: points ? { left: points.offsetLeft, width: points.offsetWidth } : null,
      })
    }
    measure()
    if (typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(measure)
    observer.observe(table)
    return () => observer.disconnect()
  }, [divideAt, data])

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

  const showSpecials = (data.specials_total ?? 0) > 0
  const bonusRule = clearBonusRule(data.scoring, data.waves)
  return (
    <>
      {tabs}
      <p className={`${bonusRule ? 'mb-1' : 'mb-3'} text-sm text-text-muted`}>{scoringRule(data.scoring)}</p>
      {bonusRule && <p className="mb-3 text-sm text-text-muted">{bonusRule}</p>}
      {data.guilds.length === 0 ? (
        <p className="text-text-muted">No kills recorded for this expansion yet.</p>
      ) : (
        <Card className="p-0 overflow-x-auto">
          <div className="relative">
            {overlay.points && (
              <div
                aria-hidden
                data-points-band
                className="pointer-events-none absolute inset-y-0 bg-gold/5 border-0 border-l border-border"
                style={{ left: overlay.points.left, width: overlay.points.width }}
              />
            )}
            {overlay.divider != null && (
              <div
                aria-hidden
                data-wave-divider
                className="pointer-events-none absolute inset-y-0 w-0 border-0 border-l-2 border-dotted border-text-muted/60"
                style={{ left: overlay.divider }}
              />
            )}
            <table ref={tableRef} className="w-full text-sm">
              <thead>
                <tr className="text-text-muted text-left text-[0.72rem] uppercase tracking-wide border-b border-border">
                  <th className="px-3 py-2 align-bottom">Rank</th>
                  <th className="px-3 py-2 align-bottom">Guild</th>
                  {zones.map((z, i) => <CountTh key={z.zone} label={z.zone} divider={i === divideAt} />)}
                  {showSpecials && <CountTh label="Specials" />}
                  <th className="px-3 py-2 align-bottom text-center text-gold" data-points>
                    Points
                  </th>
                </tr>
              </thead>
              <tbody>
                {data.guilds.map(g => {
                  const [bonus, bonusTitle] = clearBonuses(g, data.waves)
                  return (
                    <tr key={g.guild_name} className="border-b border-border/40 hover:bg-surface/60">
                      <td className="px-3 py-2 tabular-nums">{g.rank}</td>
                      <td className="px-3 py-2">
                        <Link to={`/guild/${encodeURIComponent(g.guild_name)}`} className="text-text underline decoration-dotted underline-offset-2">
                          {g.guild_name}
                        </Link>
                        <Medals g={g} />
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
                      <td className="px-3 py-2 text-center tabular-nums font-bold text-gold whitespace-nowrap" title={bonusTitle || undefined}>
                        {fmtNum(g.points)}
                        {g.server_firsts > 0 && (
                          <>
                            {' '}
                            <span
                              className="font-normal text-text-muted text-[0.8em] cursor-help"
                              aria-label={`${g.server_firsts} server firsts`}
                              title={serverFirstsTitle(g)}
                            >
                              ({g.server_firsts})
                            </span>
                          </>
                        )}
                        {bonus > 0 && (
                          <div className="text-[0.62rem] font-normal leading-none text-text-muted">+{fmtNum(bonus)} clears</div>
                        )}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </Card>
      )}
      <OpenPanel data={data} popover={popover} />
    </>
  )
}
