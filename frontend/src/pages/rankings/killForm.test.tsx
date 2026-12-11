/**
 * killForm — local date-time conversions and the grouped boss select shared
 * by the progression kill forms.
 */
import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import { fmtUtcDateTimeSeconds } from '../../formatters'
import {
  BossSelect, datetimeLocalToEpoch, epochToDatetimeLocal, LocalTime, LocalTimeHint, targetFields, utcOffsetLabel,
} from './killForm'

describe('utcOffsetLabel', () => {
  it('formats minutes east of UTC as UTC±hh:mm', () => {
    expect(utcOffsetLabel(0)).toBe('UTC+00:00')
    expect(utcOffsetLabel(60)).toBe('UTC+01:00')
    expect(utcOffsetLabel(330)).toBe('UTC+05:30')
    expect(utcOffsetLabel(-300)).toBe('UTC-05:00')
  })
})

describe('LocalTimeHint', () => {
  it('names the browser zone with the offset for the entered date', () => {
    vi.spyOn(Intl.DateTimeFormat.prototype, 'resolvedOptions').mockReturnValue(
      { timeZone: 'Invented/Brambleglass' } as Intl.ResolvedDateTimeFormatOptions,
    )
    const value = '2026-07-01T20:00:00'
    const offset = utcOffsetLabel(-new Date(datetimeLocalToEpoch(value)! * 1000).getTimezoneOffset())
    render(<LocalTimeHint value={value} />)
    expect(screen.getByText(`Enter the time in your own local time (Invented/Brambleglass, ${offset}).`)).toBeInTheDocument()
    vi.restoreAllMocks()
  })

  it('reads the entered value back in UTC, and shows no read-back when empty', () => {
    const { rerender } = render(<LocalTimeHint value="2026-11-03T21:14:05" />)
    const epoch = datetimeLocalToEpoch('2026-11-03T21:14:05')!
    expect(screen.getByText(`= ${fmtUtcDateTimeSeconds(epoch)} UTC`)).toBeInTheDocument()
    rerender(<LocalTimeHint value="" />)
    expect(screen.queryByText(/ UTC$/)).not.toBeInTheDocument()
  })
})

describe('LocalTime', () => {
  it('carries the UTC moment in its title', () => {
    render(<LocalTime at={1765000000} />)
    expect(screen.getByTitle(`${fmtUtcDateTimeSeconds(1765000000)} UTC`)).toBeInTheDocument()
  })
})
import type { KillTarget } from './types'

describe('datetimeLocalToEpoch', () => {
  it('reads local time to the second', () => {
    expect(datetimeLocalToEpoch('2026-11-03T21:14:05')).toBe(new Date(2026, 10, 3, 21, 14, 5).getTime() / 1000)
  })
  it('treats missing seconds as :00', () => {
    expect(datetimeLocalToEpoch('2026-11-03T21:14')).toBe(new Date(2026, 10, 3, 21, 14, 0).getTime() / 1000)
  })
  it('returns null for an empty or partial value', () => {
    expect(datetimeLocalToEpoch('')).toBeNull()
    expect(datetimeLocalToEpoch('2026-11-03')).toBeNull()
  })
})

describe('epochToDatetimeLocal', () => {
  it('round-trips with datetimeLocalToEpoch', () => {
    const t = new Date(2026, 0, 2, 3, 4, 5).getTime() / 1000
    expect(epochToDatetimeLocal(t)).toBe('2026-01-02T03:04:05')
    expect(datetimeLocalToEpoch(epochToDatetimeLocal(t))).toBe(t)
  })
})

const TARGETS: KillTarget[] = [
  { kind: 'special', special_id: 5, name: 'The Murk Tyrant' },
  { kind: 'boss', zone: 'Hollow of Brambleglass', boss: 'Gorvax the Unlit' },
  { kind: 'boss', zone: 'Vault of Ashen Reeds', boss: 'Skorrimand' },
  { kind: 'boss', zone: 'Hollow of Brambleglass', boss: 'Selmira Thornwake' },
]

describe('targetFields', () => {
  it('names a boss by zone and boss, a special by id', () => {
    expect(targetFields(TARGETS[1])).toEqual({ zone: 'Hollow of Brambleglass', boss: 'Gorvax the Unlit' })
    expect(targetFields(TARGETS[0])).toEqual({ special_id: 5 })
  })
})

describe('BossSelect', () => {
  it('groups bosses by zone in first-seen order with specials last, and reports the picked target', async () => {
    const onChange = vi.fn()
    render(<BossSelect targets={TARGETS} value={null} onChange={onChange} />)
    const select = screen.getByLabelText('Boss')
    const groups = Array.from(select.querySelectorAll('optgroup')).map(g => [g.label, Array.from(g.querySelectorAll('option')).map(o => o.textContent)])
    expect(groups).toEqual([
      ['Hollow of Brambleglass', ['Gorvax the Unlit', 'Selmira Thornwake']],
      ['Vault of Ashen Reeds', ['Skorrimand']],
      ['Specials', ['The Murk Tyrant']],
    ])
    await userEvent.selectOptions(select, 'Selmira Thornwake')
    expect(onChange).toHaveBeenLastCalledWith(TARGETS[3])
  })
})
