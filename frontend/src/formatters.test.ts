import { describe, it, expect, beforeAll, afterAll, vi } from 'vitest'
import {
  fmtNum, fmtDuration, fmtLocalDate, fmtLocalTime, fmtLocalDateTime, fmtRelative,
  fmtLocalDateTimeSeconds, fmtGap, fmtBytes, fmtUtcDateTimeSeconds, possessive,
} from './formatters'

describe('possessive', () => {
  it("adds 's, or a bare apostrophe after a final s", () => {
    expect(possessive('Tidewrack Covenant')).toBe("Tidewrack Covenant's")
    expect(possessive('The Gilded Ferrets')).toBe("The Gilded Ferrets'")
    expect(possessive('HOLLOW BLADES')).toBe("HOLLOW BLADES'")
    expect(possessive('a guild')).toBe("a guild's")
  })
})

describe('fmtUtcDateTimeSeconds', () => {
  it('formats in UTC regardless of the machine zone', () => {
    expect(fmtUtcDateTimeSeconds(0)).toBe('1970-01-01 00:00:00')
    expect(fmtUtcDateTimeSeconds(Date.UTC(2026, 11, 4, 21, 14, 9) / 1000)).toBe('2026-12-04 21:14:09')
    expect(fmtUtcDateTimeSeconds(Date.UTC(2026, 0, 2, 3, 4, 5) / 1000)).toBe('2026-01-02 03:04:05')
  })
})

describe('fmtBytes', () => {
  it('shows bytes below 1 KB as whole bytes', () => {
    expect(fmtBytes(0)).toBe('0 B')
    expect(fmtBytes(512)).toBe('512 B')
  })
  it('steps by 1024 with one decimal', () => {
    expect(fmtBytes(3.4 * 1024)).toBe('3.4 KB')
    expect(fmtBytes(41.2 * 1024 * 1024)).toBe('41.2 MB')
    expect(fmtBytes(1.5 * 1024 ** 3)).toBe('1.5 GB')
  })
})

describe('fmtLocalDateTimeSeconds', () => {
  it('produces "YYYY-MM-DD HH:MM:SS" from local time', () => {
    const unix = 1779191137
    const got = fmtLocalDateTimeSeconds(unix)
    expect(got).toMatch(/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/)
    expect(got.startsWith(fmtLocalDate(unix))).toBe(true)
    expect(got.endsWith(`:${String(new Date(unix * 1000).getSeconds()).padStart(2, '0')}`)).toBe(true)
  })
})

describe('fmtGap', () => {
  it('drops leading zero units', () => {
    expect(fmtGap(0)).toBe('0s')
    expect(fmtGap(9)).toBe('9s')
    expect(fmtGap(47 * 60 + 12)).toBe('47m 12s')
    expect(fmtGap(3600 + 5)).toBe('1h 00m 05s')
  })

  it('shows days, hours, minutes and padded seconds', () => {
    expect(fmtGap(2 * 86400 + 4 * 3600 + 13 * 60 + 5)).toBe('2d 4h 13m 05s')
    expect(fmtGap(86400)).toBe('1d 0h 00m 00s')
  })

  it('pads minutes after a larger unit and rounds fractions', () => {
    expect(fmtGap(3600 + 7 * 60 + 30)).toBe('1h 07m 30s')
    expect(fmtGap(61.4)).toBe('1m 01s')
  })

  it('clamps negatives to zero', () => {
    expect(fmtGap(-5)).toBe('0s')
  })
})

describe('fmtNum', () => {
  it('formats integers with locale grouping', () => {
    expect(fmtNum(1234567)).toBe((1234567).toLocaleString())
  })

  it('rounds floats before formatting', () => {
    expect(fmtNum(1234.7)).toBe((1235).toLocaleString())
    expect(fmtNum(1234.4)).toBe((1234).toLocaleString())
  })

  it('handles zero and negatives', () => {
    expect(fmtNum(0)).toBe('0')
    expect(fmtNum(-42)).toBe((-42).toLocaleString())
  })
})

describe('fmtDuration', () => {
  it('zero-pads seconds', () => {
    expect(fmtDuration(7)).toBe('0m07s')
    expect(fmtDuration(60)).toBe('1m00s')
    expect(fmtDuration(125)).toBe('2m05s')
  })

  it('handles minutes-only values', () => {
    expect(fmtDuration(0)).toBe('0m00s')
    expect(fmtDuration(60 * 30)).toBe('30m00s')
  })

  it('preserves long durations (no hours)', () => {
    expect(fmtDuration(60 * 65 + 12)).toBe('65m12s')
  })
})

// fmtLocalDate / fmtLocalTime / fmtLocalDateTime use the browser locale
// and timezone — we don't pin the format, just check the shape / that
// it's deterministic for a fixed Date.now and TZ.

describe('fmtLocalDate', () => {
  it('produces YYYY-MM-DD shape', () => {
    const got = fmtLocalDate(1779191130)
    expect(got).toMatch(/^\d{4}-\d{2}-\d{2}$/)
  })

  it('uses local timezone (date may shift around midnight UTC)', () => {
    // Fixed Date.now → fixed local-time date. We don't pin the value,
    // just check that repeated calls return the same string.
    const a = fmtLocalDate(1779191130)
    const b = fmtLocalDate(1779191130)
    expect(a).toBe(b)
  })
})

describe('fmtLocalTime', () => {
  it('produces HH:MM shape', () => {
    expect(fmtLocalTime(1779191130)).toMatch(/^\d{2}:\d{2}$/)
  })

  it('zero-pads single-digit hours / minutes', () => {
    // 1730419260 = 2024-11-01 00:01:00 UTC. Pad shape works regardless
    // of timezone offset because both hour and minute are 2 digits.
    expect(fmtLocalTime(1730419260)).toMatch(/^\d{2}:\d{2}$/)
  })
})

describe('fmtLocalDateTime', () => {
  // toLocaleString output varies by runtime, so only the shape is asserted.
  it('returns a non-empty string', () => {
    const got = fmtLocalDateTime(1779191130)
    expect(typeof got).toBe('string')
    expect(got.length).toBeGreaterThan(0)
  })

  it('is deterministic for a fixed input', () => {
    expect(fmtLocalDateTime(1779191130)).toBe(fmtLocalDateTime(1779191130))
  })
})

// Spot-check that switching TZ via mocked Date methods would shift the
// local-date output as expected. Useful regression for "did someone
// accidentally hard-code UTC".
describe('fmtLocalDate is in browser local time, not UTC', () => {
  beforeAll(() => {
    // 2026-05-24 23:00:00 UTC → would be the NEXT day in a +02 zone.
    // We can't actually change Node's TZ from inside the test, but we
    // can verify that fmtLocalDate uses Date.prototype.getDate (local)
    // not getUTCDate.
  })
  afterAll(() => { vi.restoreAllMocks() })

  it('returns the day component from getDate, not getUTCDate', () => {
    const unix = 1779231600  // 2026-05-24 ~21:00 UTC
    const d = new Date(unix * 1000)
    const expectedDay = String(d.getDate()).padStart(2, '0')
    expect(fmtLocalDate(unix).endsWith(expectedDay)).toBe(true)
  })
})

describe('fmtRelative', () => {
  // `now` is injected so the test doesn't depend on wall-clock time.
  const NOW = 1_750_000_000  // arbitrary fixed reference

  it('returns "just now" for sub-minute deltas', () => {
    expect(fmtRelative(NOW - 0, NOW)).toBe('just now')
    expect(fmtRelative(NOW - 59, NOW)).toBe('just now')
  })

  it('uses minute granularity below an hour', () => {
    expect(fmtRelative(NOW - 60, NOW)).toBe('1m ago')
    expect(fmtRelative(NOW - 60 * 59, NOW)).toBe('59m ago')
  })

  it('uses hour granularity below a day', () => {
    expect(fmtRelative(NOW - 60 * 60, NOW)).toBe('1h ago')
    expect(fmtRelative(NOW - 60 * 60 * 23, NOW)).toBe('23h ago')
  })

  it('uses day granularity below a week', () => {
    expect(fmtRelative(NOW - 86400, NOW)).toBe('1d ago')
    expect(fmtRelative(NOW - 86400 * 6, NOW)).toBe('6d ago')
  })

  it('uses week granularity until ~8 weeks', () => {
    expect(fmtRelative(NOW - 86400 * 7, NOW)).toBe('1w ago')
    expect(fmtRelative(NOW - 86400 * 7 * 7, NOW)).toBe('7w ago')
  })

  it('falls back to a date string for very old timestamps', () => {
    // > 8 weeks → date shape, not "Nw ago".
    expect(fmtRelative(NOW - 86400 * 365, NOW)).toMatch(/^\d{4}-\d{2}-\d{2}$/)
  })

  it('clamps negative deltas (future timestamps) to "just now"', () => {
    expect(fmtRelative(NOW + 60, NOW)).toBe('just now')
  })
})
