/**
 * Shared pieces of the progression kill forms (officer submission, curator
 * hand-recorded kill, specials, approvals): the boss/special select, the
 * local date-time conversions for `<input type="datetime-local" step="1">`,
 * and the local-zone hint with a live UTC read-back shown under those inputs.
 */
import { fmtLocalDateTimeSeconds, fmtUtcDateTimeSeconds } from '../../formatters'
import { handle } from '../../lib/api'
import { INPUT_CLS } from '../admin/types'
import type { KillTarget } from './types'

/** Field label style shared by the progression forms (matches the admin sections). */
export const LABEL_CLS = 'flex flex-col gap-1 text-[0.72rem] uppercase tracking-[0.06em] text-text-muted font-semibold'

/** Shown beside a Remove a curator may not use because they are in that guild (`can_remove` false). */
export const OWN_GUILD_REMOVE_NOTE = 'You are in this guild, so another curator or an admin must remove this.'

/** fetch init for a JSON POST with the session cookie. */
export const JSON_POST = { method: 'POST', credentials: 'include', headers: { 'Content-Type': 'application/json' } } as const

/** Throw the server's `detail` on a non-2xx; ignore any body otherwise (DELETEs may send none). */
export async function expectOk(r: Response): Promise<void> {
  if (!r.ok) await handle<unknown>(r)
}

/** "YYYY-MM-DDTHH:MM[:SS]" in local time → epoch seconds; null when not a full date-time. */
export function datetimeLocalToEpoch(value: string): number | null {
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?/.exec(value)
  if (!m) return null
  const [, y, mo, d, h, mi, s] = m
  const t = new Date(Number(y), Number(mo) - 1, Number(d), Number(h), Number(mi), Number(s ?? 0)).getTime()
  return Number.isFinite(t) ? Math.floor(t / 1000) : null
}

/** Epoch seconds → "YYYY-MM-DDTHH:MM:SS" in local time, for a datetime-local input. */
export function epochToDatetimeLocal(unixSeconds: number): string {
  const d = new Date(unixSeconds * 1000)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
}

/** "UTC+01:00" / "UTC-05:30" / "UTC+00:00" from minutes east of UTC. */
export function utcOffsetLabel(minutesEast: number): string {
  const sign = minutesEast < 0 ? '-' : '+'
  const abs = Math.abs(minutesEast)
  const p = (n: number) => String(n).padStart(2, '0')
  return `UTC${sign}${p(Math.floor(abs / 60))}:${p(abs % 60)}`
}

/** The browser's IANA zone name, or "your browser's zone" when unavailable. */
function browserZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "your browser's zone"
  } catch {
    return "your browser's zone"
  }
}

/**
 * Under a datetime-local kill-time input: which zone the value is read in
 * (with that date's offset, so DST is right) and the same moment in UTC.
 */
export function LocalTimeHint({ value }: { value: string }) {
  const epoch = datetimeLocalToEpoch(value)
  const at = epoch != null ? new Date(epoch * 1000) : new Date()
  const offset = utcOffsetLabel(-at.getTimezoneOffset())
  return (
    <span className="flex flex-col text-[0.72rem] normal-case tracking-normal font-normal text-text-muted">
      <span>Enter the time in your own local time ({browserZone()}, {offset}).</span>
      {epoch != null && <span className="tabular-nums">= {fmtUtcDateTimeSeconds(epoch)} UTC</span>}
    </span>
  )
}

/** A local date-time with the same moment in UTC as its tooltip. */
export function LocalTime({ at }: { at: number }) {
  return <span className="tabular-nums" title={`${fmtUtcDateTimeSeconds(at)} UTC`}>{fmtLocalDateTimeSeconds(at)}</span>
}

/** The request fields naming a target: `{zone, boss}` or `{special_id}`. */
export function targetFields(t: KillTarget): { zone: string; boss: string } | { special_id: number } {
  return t.kind === 'boss' ? { zone: t.zone, boss: t.boss } : { special_id: t.special_id }
}

/** Boss select grouped by zone (<optgroup>, in the targets' order), specials in their own group. */
export function BossSelect({ targets, value, onChange, label = 'Boss' }: {
  targets: KillTarget[]
  value: KillTarget | null
  onChange: (t: KillTarget | null) => void
  label?: string
}) {
  const groups: { key: string; name: string; items: { t: KillTarget; i: number }[] }[] = []
  const specials: { t: KillTarget; i: number }[] = []
  targets.forEach((t, i) => {
    if (t.kind === 'special') {
      specials.push({ t, i })
      return
    }
    let g = groups.find(x => x.name === t.zone)
    if (!g) groups.push(g = { key: `zone:${t.zone}`, name: t.zone, items: [] })
    g.items.push({ t, i })
  })
  // Specials last, whatever order the API sent.
  if (specials.length) groups.push({ key: 'specials', name: 'Specials', items: specials })
  const selected = value ? targets.indexOf(value) : -1

  return (
    <select
      className={`${INPUT_CLS} cursor-pointer`}
      aria-label={label}
      value={selected >= 0 ? String(selected) : ''}
      onChange={e => onChange(e.target.value === '' ? null : targets[Number(e.target.value)] ?? null)}
    >
      <option value="">Choose a boss…</option>
      {groups.map(g => (
        <optgroup key={g.key} label={g.name}>
          {g.items.map(({ t, i }) => (
            <option key={i} value={String(i)}>{t.kind === 'boss' ? t.boss : t.name}</option>
          ))}
        </optgroup>
      ))}
    </select>
  )
}
