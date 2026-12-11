/**
 * Role helpers in useAuth: each is "admin OR holds the DB role", and false
 * for anyone not signed in.
 */
import { describe, it, expect } from 'vitest'

import { isProgressionCurator, type AuthState, type User } from './useAuth'

function authed(over: Partial<User> = {}): AuthState {
  return {
    status: 'authenticated',
    user: {
      id: '1', username: 'someone', global_name: null, avatar: null,
      is_admin: false, access_status: 'approved', static_roles: [], ...over,
    },
  }
}

describe('isProgressionCurator', () => {
  it('is true for an admin', () => {
    expect(isProgressionCurator(authed({ is_admin: true }))).toBe(true)
  })

  it('is true for a holder of the progression_curator role', () => {
    expect(isProgressionCurator(authed({ static_roles: ['progression_curator'] }))).toBe(true)
  })

  it('is false for a plain user or another role', () => {
    expect(isProgressionCurator(authed())).toBe(false)
    expect(isProgressionCurator(authed({ static_roles: ['contributor'] }))).toBe(false)
  })

  it('is false while loading or signed out', () => {
    expect(isProgressionCurator({ status: 'loading' })).toBe(false)
    expect(isProgressionCurator({ status: 'unauthenticated' })).toBe(false)
  })
})
