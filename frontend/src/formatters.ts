// Shared display formatters.
//
// Until this file existed each page (ParsesPage, ParsePage, TokensPage, etc.)
// defined its own `fmtNum`, `fmtDuration`, `fmtLocalDate` etc. — multiplying
// the maintenance cost of design tweaks (e.g. locale changes). One source
// of truth now.

/** Locale-grouped integer string (rounds floats first). */
export function fmtNum(n: number): string {
  return Math.round(n).toLocaleString()
}

/** "5m23s" / "0m07s". */
export function fmtDuration(seconds: number): string {
  const m = Math.floor(seconds / 60)
  const s = seconds % 60
  return `${m}m${String(s).padStart(2, '0')}s`
}

/** "YYYY-MM-DD" in the browser's local timezone. */
export function fmtLocalDate(unixSeconds: number): string {
  const d = new Date(unixSeconds * 1000)
  const y = d.getFullYear()
  const mo = String(d.getMonth() + 1).padStart(2, '0')
  const da = String(d.getDate()).padStart(2, '0')
  return `${y}-${mo}-${da}`
}

/** "HH:MM" in the browser's local timezone (24-hour clock). */
export function fmtLocalTime(unixSeconds: number): string {
  const d = new Date(unixSeconds * 1000)
  const h = String(d.getHours()).padStart(2, '0')
  const m = String(d.getMinutes()).padStart(2, '0')
  return `${h}:${m}`
}

/** "YYYY-MM-DD HH:MM:SS" in the browser's local timezone (24-hour clock). */
export function fmtLocalDateTimeSeconds(unixSeconds: number): string {
  const d = new Date(unixSeconds * 1000)
  const s = String(d.getSeconds()).padStart(2, '0')
  return `${fmtLocalDate(unixSeconds)} ${fmtLocalTime(unixSeconds)}:${s}`
}

/** "YYYY-MM-DD HH:MM:SS" in UTC, whatever the browser's zone. */
export function fmtUtcDateTimeSeconds(unixSeconds: number): string {
  const d = new Date(unixSeconds * 1000)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getUTCFullYear()}-${p(d.getUTCMonth() + 1)}-${p(d.getUTCDate())} ${p(d.getUTCHours())}:${p(d.getUTCMinutes())}:${p(d.getUTCSeconds())}`
}

/**
 * Compact gap to the second, leading zero units dropped: "2d 4h 13m 05s",
 * "47m 12s", "9s". Minutes and seconds are zero-padded after a larger unit.
 */
export function fmtGap(seconds: number): string {
  let rest = Math.max(0, Math.round(seconds))
  const d = Math.floor(rest / 86400); rest -= d * 86400
  const h = Math.floor(rest / 3600); rest -= h * 3600
  const m = Math.floor(rest / 60)
  const s = rest - m * 60
  const parts: string[] = []
  if (d) parts.push(`${d}d`)
  if (d || h) parts.push(`${h}h`)
  if (d || h || m) parts.push(`${parts.length ? String(m).padStart(2, '0') : m}m`)
  parts.push(`${parts.length ? String(s).padStart(2, '0') : s}s`)
  return parts.join(' ')
}

/** English possessive of a name: "Tidewrack Covenant's", but "The Gilded Ferrets'". */
export function possessive(name: string): string {
  return /s$/i.test(name) ? `${name}'` : `${name}'s`
}

/** Byte count in 1024 steps with one decimal: "512 B", "3.4 KB", "41.2 MB", "1.5 GB". */
export function fmtBytes(bytes: number): string {
  const n = Math.max(0, bytes)
  if (n < 1024) return `${Math.round(n)} B`
  const units = ['KB', 'MB', 'GB', 'TB']
  let v = n / 1024
  let i = 0
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++ }
  return `${v.toFixed(1)} ${units[i]}`
}

/** "Mar 5, 2026, 3:42 PM" — uses the browser locale's medium date + short time. */
export function fmtLocalDateTime(unixSeconds: number): string {
  const d = new Date(unixSeconds * 1000)
  return d.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
}

/**
 * Relative time, terse — "just now" / "5m ago" / "2h ago" / "3d ago" / "2w ago".
 * For anything older than ~8 weeks falls back to fmtLocalDate, so a very old
 * kill reads as a date rather than a noisy "127w ago".
 */
export function fmtRelative(unixSeconds: number, now: number = Date.now() / 1000): string {
  const diff = Math.max(0, now - unixSeconds)
  if (diff < 60) return 'just now'
  if (diff < 60 * 60) return `${Math.floor(diff / 60)}m ago`
  if (diff < 60 * 60 * 24) return `${Math.floor(diff / 3600)}h ago`
  if (diff < 60 * 60 * 24 * 7) return `${Math.floor(diff / 86400)}d ago`
  if (diff < 60 * 60 * 24 * 56) return `${Math.floor(diff / (86400 * 7))}w ago`
  return fmtLocalDate(unixSeconds)
}

/** Same as fmtNum, but returns an em-dash for null/undefined. */
export function fmtNumOrDash(n: number | null | undefined): string {
  return n != null ? fmtNum(n) : '—'
}
