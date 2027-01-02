// ── Shared types for the progression board, kill submissions and curation ────

export interface ProgressionKill {
  boss: string
  zone: string | null
  special: boolean
  killed_at: number
  /** Seconds behind the server first; 0 for the first. */
  behind_s: number
  /** 1 = server first, 2 = second guild to kill it, … */
  place: number
  /** Points under the board's active scoring system. */
  points: number
  /** Both systems' values. Absent from older API containers. */
  points_time?: number
  points_place?: number
  server_first?: boolean
  encounter_id: number | null
}

export interface ProgressionGuild {
  rank: number
  guild_name: string
  points: number
  server_firsts: number
  /** Kills per zone name; a missing zone is 0. */
  zone_kills: Record<string, number>
  specials_killed: number
  /** Only zones the guild has fully cleared. Absent from older API containers. */
  zone_clears?: Record<string, ZoneClear>
  /** Only waves (launch, mid) the guild has cleared every zone of; the bonus is in `points`. Absent from older API containers. */
  wave_clears?: Partial<Record<Wave, WaveClear>>
  kills: ProgressionKill[]
}

export interface ZoneClear {
  cleared_at: number
  /** 1 = server first clear. */
  place: number
  /** Seconds behind the first clear; 0 for the first. */
  behind_s: number
}

/** The zones an expansion launched with, and its mid-content update. */
export type Wave = 'launch' | 'mid'

export interface WaveClear extends ZoneClear {
  /** The clear bonus under the board's active scoring system, and both systems' values. */
  points: number
  points_time: number
  points_place: number
}

export interface ProgressionZone {
  zone: string
  bosses_total: number
  /** The zone's bosses in order. Absent from older API containers. */
  bosses?: string[]
  /** Absent from older API containers (then every zone is launch content). */
  wave?: Wave
}

export interface ProgressionWave {
  key: Wave
  label: string
  zones: string[]
}

/** How the board scores a kill: by hours behind the server first, or by finishing place. */
export type ScoringMode = 'time' | 'place'

export interface ProgressionScoring {
  /** Absent from older API containers, which only score by time. */
  mode?: ScoringMode
  top: number
  floor: number
  /** Time scoring: the floor applies from this day on. */
  days?: number
  step?: string
  /** Place scoring: points lost per place after the first. */
  step_points?: number
  /** The bonus for clearing every zone of a wave, under the active system. Absent from older API containers. */
  clear_bonus?: Partial<Record<Wave, { top: number; floor: number }>>
}

export interface ProgressionResponse {
  expansion: string
  expansions: { short: string; name: string }[]
  zones: ProgressionZone[]
  /** The waves that have zones, in order. Absent from older API containers. */
  waves?: ProgressionWave[]
  specials_total: number
  /** The specials in order. Absent from older API containers. */
  specials?: { name: string }[]
  scoring: ProgressionScoring
  guilds: ProgressionGuild[]
}

/** Something a kill can be recorded against: a raid boss or a special. */
export type KillTarget =
  | { kind: 'boss'; zone: string; boss: string }
  | { kind: 'special'; special_id: number; name: string }

export interface SubmitOptions {
  /** Guilds the user may submit for; empty = cannot submit. */
  guilds: string[]
  expansion: string
  targets: KillTarget[]
  /** Kills the board already counts, per guild the caller can submit for. */
  existing?: Record<string, ExistingKill[]>
}

export interface ExistingKill {
  kind: 'boss' | 'special'
  zone: string | null
  boss: string
  killed_at: number
}

export type SubmissionStatus = 'pending' | 'approved' | 'rejected'

export interface Submission {
  id: number
  guild_name: string
  kind: 'boss' | 'special'
  zone: string | null
  boss: string
  killed_at: number
  note: string | null
  status: SubmissionStatus
  submitted_at: number
  decided_at: number | null
  decision_note: string | null
}

export interface CuratorSubmission extends Submission {
  submitted_by_name: string | null
  /** Screenshots; kept 90 days after a decision, then purged (empty). */
  images: { id: number; byte_size: number }[]
  /** Pending only: the kill the board already counts for this guild and boss. */
  existing_kill?: {
    killed_at: number
    encounter_id: number | null
    source: 'parse' | 'manual'
    /** Submitted time minus existing time; negative = the submission is earlier. */
    delta_s: number
  } | null
  server_first_at?: number | null
  would_be_server_first?: boolean
  /** False when the curator is in the submitting guild. Missing = true (older API). */
  can_decide?: boolean
  decided_by_name?: string | null
}

/** An entry of the admin-only progression activity log. */
export interface ActivityEntry {
  id: number
  at: number
  actor_name: string | null
  action: string
  guild_name: string | null
  target: string | null
  zone: string | null
  detail: Record<string, unknown> | null
}

export interface RemovedSpecial {
  id: number
  name: string
  expansion_short: string
  points_top: number
  points_floor: number
  created_by_name?: string | null
  deleted_at: number
  deleted_by_name: string | null
}

export interface RemovedKill extends HandKill {
  deleted_at: number
  deleted_by_name: string | null
}

export interface HandKill {
  id: number
  guild_name: string
  killed_at: number
  note: string | null
  special_id: number | null
  special_name: string | null
  zone: string | null
  boss: string | null
  /** False when the curator is in this guild. Missing = true (older API). */
  can_remove?: boolean
  recorded_by_name?: string | null
}

export const SUBMISSION_BADGE: Record<SubmissionStatus, 'warning' | 'success' | 'danger'> = {
  pending: 'warning',
  approved: 'success',
  rejected: 'danger',
}
