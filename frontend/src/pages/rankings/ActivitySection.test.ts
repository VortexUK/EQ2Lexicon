/**
 * describeActivity / describeDetail — the plain-words activity log lines.
 * All names are invented.
 */
import { describe, it, expect } from 'vitest'

import { fmtLocalDateTimeSeconds } from '../../formatters'
import { describeActivity, describeDetail } from './ActivitySection'

const e = (action: string, guild_name: string | null = 'Tidewrack Covenant', target: string | null = 'Zarrakon') =>
  ({ action, guild_name, target })

describe('describeActivity', () => {
  it('words every known action', () => {
    expect(describeActivity(e('submission_created'))).toBe("submitted Tidewrack Covenant's kill of Zarrakon")
    expect(describeActivity(e('submission_approved'))).toBe("approved Tidewrack Covenant's kill of Zarrakon")
    expect(describeActivity(e('submission_rejected'))).toBe("rejected Tidewrack Covenant's kill of Zarrakon")
    expect(describeActivity(e('submission_reopened'))).toBe("reopened Tidewrack Covenant's submission for Zarrakon")
    expect(describeActivity(e('submission_purged'))).toBe("purged Tidewrack Covenant's submission for Zarrakon")
    expect(describeActivity(e('special_added', null, 'The Avatar of Below'))).toBe('added the special The Avatar of Below')
    expect(describeActivity(e('special_removed', null, 'The Avatar of Below'))).toBe('removed the special The Avatar of Below')
    expect(describeActivity(e('special_restored', null, 'The Avatar of Below'))).toBe('restored the special The Avatar of Below')
    expect(describeActivity(e('kill_recorded', 'Saltglass Company', 'Digg'))).toBe('recorded a kill of Digg for Saltglass Company')
    expect(describeActivity(e('kill_imported', 'Saltglass Company', 'Digg'))).toBe('imported a kill of Digg for Saltglass Company')
    expect(describeActivity(e('kill_removed'))).toBe("removed Tidewrack Covenant's kill of Zarrakon")
    expect(describeActivity(e('kill_restored'))).toBe("restored Tidewrack Covenant's kill of Zarrakon")
  })

  it('uses a bare apostrophe for a guild name ending in s', () => {
    expect(describeActivity(e('submission_approved', 'The Gilded Ferrets'))).toBe("approved The Gilded Ferrets' kill of Zarrakon")
    expect(describeActivity(e('kill_removed', 'The Gilded Ferrets'))).toBe("removed The Gilded Ferrets' kill of Zarrakon")
  })

  it('renders an unknown action as its raw text', () => {
    expect(describeActivity(e('something_new'))).toBe('something_new')
  })

  it('copes with a missing guild or target', () => {
    expect(describeActivity(e('kill_removed', null, null))).toBe("removed a guild's kill of a boss")
  })
})

describe('describeDetail', () => {
  it('is null without a detail or anything it knows', () => {
    expect(describeDetail(null)).toBeNull()
    expect(describeDetail({ unrelated: 1 })).toBeNull()
  })

  it('shows the reason, a changed time, a single time and points', () => {
    expect(describeDetail({ reason: 'Wrong zone' })).toBe('Reason: Wrong zone')
    expect(describeDetail({ old_killed_at: 1765000000, new_killed_at: 1765000060 })).toBe(
      `Kill time ${fmtLocalDateTimeSeconds(1765000000)} → ${fmtLocalDateTimeSeconds(1765000060)}`,
    )
    expect(describeDetail({ killed_at: 1765000000, points: 87 })).toBe(`Killed ${fmtLocalDateTimeSeconds(1765000000)} · 87 points`)
  })
})
