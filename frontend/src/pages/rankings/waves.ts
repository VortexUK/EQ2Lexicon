/**
 * The progression board's waves: the zones an expansion launched with and
 * its mid content. Pure helpers for ProgressionBoard.tsx (kept out of the
 * component file so fast refresh keeps working).
 */
import type { ProgressionResponse, ProgressionWave, ProgressionZone, Wave } from './types'

export const WAVE_ORDER: Wave[] = ['launch', 'mid']
export const WAVE_LABELS: Record<Wave, string> = { launch: 'Launch', mid: 'Mid content' }
export const WAVE_ZONES: Record<Wave, string> = { launch: 'all the launch zones', mid: 'all the mid-content zones' }

/** The clear-bonus sentence, for the waves the board has; null when the API has no bonus. */
export function clearBonusRule(
  { mode, days, clear_bonus }: ProgressionResponse['scoring'],
  waves: ProgressionWave[] | undefined,
): string | null {
  if (!clear_bonus) return null
  const keys = (waves ? waves.map(w => w.key) : WAVE_ORDER).filter(k => clear_bonus[k])
  if (keys.length === 0) return null
  const adds = `A ${keys
    .map((k, i) => (i === 0 ? `${clear_bonus[k]!.top}-point bonus for clearing ${WAVE_ZONES[k]}` : `${clear_bonus[k]!.top} for clearing ${WAVE_ZONES[k]}`))
    .join(' and ')}`
  const floors = keys.map(k => clear_bonus[k]!.floor).join(' and ')
  return mode === 'place'
    ? `${adds}, a tenth less for each place after the first, never less than ${floors}.`
    : `${adds}, falling to ${floors} from day ${days ?? 14}.`
}

/** Index of the first mid-content zone that follows a launch zone: the divider goes before it. -1 = none. */
export function waveDividerIndex(zones: ProgressionZone[]): number {
  return zones.findIndex((z, i) => i > 0 && z.wave === 'mid' && zones[i - 1].wave !== 'mid')
}
