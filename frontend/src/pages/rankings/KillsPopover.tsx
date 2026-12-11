/**
 * KillsPopover — the per-zone hover panel of the progression board.
 *
 * Each zone (and the Specials) cell is a button: hovering, focusing or
 * tapping it opens one shared panel listing that guild's kills in the zone,
 * one row per boss in the zone's order (unkilled bosses muted). The panel is
 * portaled to <body> with fixed coordinates taken from the cell, because the
 * board's Card scrolls horizontally and would clip it; it flips left/up near
 * the viewport edge. It stays open while the pointer is inside it (small
 * close delay, no gap), closes on Escape, an outside tap, scroll or resize,
 * and only one is open at a time.
 *
 * Keyboard: focusing a cell opens its panel; Enter or ArrowDown moves focus
 * to the panel's first link (the panel itself when it has none); Tab past
 * the last link, Shift+Tab before the first, and Escape return focus to the
 * cell (Escape also closes the panel).
 *
 * The site's item tooltips (`useTooltipPosition`) anchor to the pointer with
 * a gap and are not interactive, so this anchors to the cell instead.
 */
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Link } from 'react-router-dom'

import { fmtGap, fmtLocalDateTimeSeconds, fmtNum } from '../../formatters'
import type { ProgressionKill, ProgressionZone, ZoneClear } from './types'

export const PANEL_ID = 'progression-kills-panel'
const CLOSE_DELAY_MS = 150

export interface PanelRow { boss: string; kill: ProgressionKill | null }

/** "Server first", or the gap and place: "47m 12s (#2)". */
export function fmtBehind(k: Pick<ProgressionKill, 'place' | 'behind_s'>): string {
  return k.place === 1 ? 'Server first' : `${fmtGap(k.behind_s)} (#${k.place})`
}

/** One row per boss of the zone, in order; without `bosses`, just the guild's kills there. */
export function zoneRows(zone: ProgressionZone, kills: ProgressionKill[]): PanelRow[] {
  const here = kills.filter(k => k.zone === zone.zone)
  if (!zone.bosses) return here.map(k => ({ boss: k.boss, kill: k }))
  return zone.bosses.map(b => ({ boss: b, kill: here.find(k => k.boss === b) ?? null }))
}

/** One row per special, in order; without `specials`, just the guild's special kills. */
export function specialRows(specials: { name: string }[] | undefined, kills: ProgressionKill[]): PanelRow[] {
  const mine = kills.filter(k => k.special)
  if (!specials) return mine.map(k => ({ boss: k.boss, kill: k }))
  return specials.map(s => ({ boss: s.name, kill: mine.find(k => k.boss === s.name) ?? null }))
}

/**
 * Fixed-position coords for a panel hung under `rect`: left-aligned with it,
 * flipped to end at its right edge when it would overflow the viewport, and
 * flipped above it when there is no room below but there is above.
 */
export function anchorPanel(
  rect: { left: number; right: number; top: number; bottom: number },
  width: number,
  height: number,
  viewW: number,
  viewH: number,
  margin = 8,
): { left: number; top: number } {
  let left = rect.left
  if (left + width > viewW - margin) left = rect.right - width
  left = Math.max(margin, left)
  let top = rect.bottom
  if (top + height > viewH - margin && rect.top - height >= margin) top = rect.top - height
  return { left, top }
}

interface OpenState { key: string; anchor: HTMLElement }

/** Focus the panel's first link or button, or the panel itself when it has none. */
function focusFirstIn(panel: HTMLElement | null) {
  if (!panel) return
  const first = panel.querySelector<HTMLElement>('a[href], button')
  ;(first ?? panel).focus()
}

/** Shared open/close state for the board's cells: one panel at a time, delayed close. */
export function useKillsPopover() {
  const [open, setOpen] = useState<OpenState | null>(null)
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null)
  /** Set while focus is handed back to a cell, so that focus does not reopen the panel. */
  const suppressFocusOpen = useRef(false)
  /** Set when a keyboard open should move focus into the panel once it is shown. */
  const focusInto = useRef(false)

  const cancelClose = useCallback(() => {
    if (timer.current) clearTimeout(timer.current)
    timer.current = null
  }, [])
  const show = useCallback((key: string, anchor: HTMLElement) => {
    cancelClose()
    setOpen(prev => (prev && prev.key === key && prev.anchor === anchor ? prev : { key, anchor }))
  }, [cancelClose])
  const hideSoon = useCallback(() => {
    cancelClose()
    timer.current = setTimeout(() => setOpen(null), CLOSE_DELAY_MS)
  }, [cancelClose])
  const hide = useCallback(() => {
    cancelClose()
    setOpen(null)
  }, [cancelClose])
  /** Close and put focus back on the cell without reopening it. */
  const hideToAnchor = useCallback((anchor: HTMLElement) => {
    cancelClose()
    setOpen(null)
    if (document.activeElement !== anchor) {
      suppressFocusOpen.current = true
      anchor.focus()
    }
  }, [cancelClose])

  useEffect(() => cancelClose, [cancelClose])
  return { open, show, hideSoon, hide, hideToAnchor, cancelClose, suppressFocusOpen, focusInto }
}

export type KillsPopoverState = ReturnType<typeof useKillsPopover>

/** A `killed/total` cell: gold when complete, muted when nothing is down; opens the panel. */
export function KillsCell({ cellKey, label, killed, total, popover }: {
  cellKey: string
  /** Accessible name, e.g. "Guild — Zone". */
  label: string
  killed: number
  total: number
  popover: KillsPopoverState
}) {
  const isOpen = popover.open?.key === cellKey
  const tone = total > 0 && killed >= total ? 'text-gold font-bold' : killed === 0 ? 'text-text-muted' : 'text-text'
  const show = (e: { currentTarget: HTMLElement }) => popover.show(cellKey, e.currentTarget)
  const onFocus = (e: { currentTarget: HTMLElement }) => {
    if (popover.suppressFocusOpen.current) {
      popover.suppressFocusOpen.current = false
      return
    }
    show(e)
  }
  // Enter / ArrowDown move focus into the panel (opening it first if needed).
  const onKeyDown = (e: React.KeyboardEvent<HTMLButtonElement>) => {
    if (e.key !== 'Enter' && e.key !== 'ArrowDown') return
    e.preventDefault()
    if (isOpen) focusFirstIn(document.getElementById(PANEL_ID))
    else {
      popover.focusInto.current = true
      show(e)
    }
  }
  return (
    <td className="px-1 py-0 text-center">
      <button
        type="button"
        aria-label={`${label}: ${killed} of ${total}`}
        aria-expanded={isOpen}
        aria-describedby={isOpen ? PANEL_ID : undefined}
        onMouseEnter={show}
        onMouseLeave={popover.hideSoon}
        onFocus={onFocus}
        onBlur={popover.hideSoon}
        onClick={show}
        onKeyDown={onKeyDown}
        className={`w-full appearance-none border-0 bg-transparent px-1 py-2 cursor-pointer tabular-nums whitespace-nowrap text-sm hover:bg-gold/10 ${tone}`}
      >
        {killed}/{total}
      </button>
    </td>
  )
}

/** The guild's standing for a whole zone, under the panel heading. */
function ClearLine({ clear, killed, total }: { clear: ZoneClear | undefined; killed: number; total: number }) {
  if (!clear) return <p className="m-0 mb-2 text-[0.75rem] text-text-muted">Not cleared ({killed}/{total})</p>
  const when = fmtLocalDateTimeSeconds(clear.cleared_at)
  if (clear.place === 1) {
    return <p className="m-0 mb-2 text-[0.75rem] text-gold">Server first zone clear · {when}</p>
  }
  return (
    <p className="m-0 mb-2 text-[0.75rem] text-text">
      Zone clear #{clear.place} · {when} · {fmtGap(clear.behind_s)} behind
    </p>
  )
}

/** The open panel, portaled to <body>. Render only while `popover.open` is set. */
export function KillsPanel({ title, rows, clear, popover }: {
  title: string
  rows: PanelRow[]
  /** Zone panels pass the standing line; the Specials panel passes nothing. */
  clear?: { clear: ZoneClear | undefined; killed: number; total: number }
  popover: KillsPopoverState
}) {
  const ref = useRef<HTMLDivElement>(null)
  const [pos, setPos] = useState<{ left: number; top: number } | null>(null)
  const open = popover.open
  const { hide, hideToAnchor, focusInto } = popover

  // A keyboard open asked to move focus in: do it once the panel is placed (visible).
  useEffect(() => {
    if (pos && focusInto.current) {
      focusInto.current = false
      focusFirstIn(ref.current)
    }
  }, [pos, focusInto])

  useLayoutEffect(() => {
    if (!open) return
    const el = ref.current
    setPos(anchorPanel(
      open.anchor.getBoundingClientRect(),
      el?.offsetWidth ?? 0,
      el?.offsetHeight ?? 0,
      window.innerWidth,
      window.innerHeight,
    ))
  }, [open])

  useEffect(() => {
    if (!open) return
    const inside = (t: EventTarget | null) =>
      t instanceof Node && (open.anchor.contains(t) || !!ref.current?.contains(t))
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      // From inside the panel, Escape hands focus back to the cell.
      if (ref.current?.contains(document.activeElement)) hideToAnchor(open.anchor)
      else hide()
    }
    const onDown = (e: Event) => { if (!inside(e.target)) hide() }
    const onScroll = (e: Event) => { if (!(e.target instanceof Node && ref.current?.contains(e.target))) hide() }
    document.addEventListener('keydown', onKey)
    document.addEventListener('pointerdown', onDown)
    window.addEventListener('scroll', onScroll, true)
    window.addEventListener('resize', hide)
    return () => {
      document.removeEventListener('keydown', onKey)
      document.removeEventListener('pointerdown', onDown)
      window.removeEventListener('scroll', onScroll, true)
      window.removeEventListener('resize', hide)
    }
  }, [open, hide, hideToAnchor])

  if (!open) return null

  // Tab past the last link (or Shift+Tab before the first) returns to the cell.
  const onKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    if (e.key !== 'Tab' || !ref.current) return
    const items = Array.from(ref.current.querySelectorAll<HTMLElement>('a[href], button'))
    const active = document.activeElement
    const atEnd = e.shiftKey
      ? items.length === 0 || active === items[0] || active === ref.current
      : items.length === 0 || active === items[items.length - 1]
    if (!atEnd) return
    e.preventDefault()
    open.anchor.focus()
  }

  return createPortal(
    <div
      ref={ref}
      id={PANEL_ID}
      role="dialog"
      aria-modal="false"
      aria-label={title}
      tabIndex={-1}
      onKeyDown={onKeyDown}
      onMouseEnter={popover.cancelClose}
      onMouseLeave={popover.hideSoon}
      onFocus={popover.cancelClose}
      onBlur={popover.hideSoon}
      style={{ position: 'fixed', left: pos?.left ?? 0, top: pos?.top ?? 0, visibility: pos ? 'visible' : 'hidden' }}
      className="z-tooltip min-w-[20rem] max-w-[calc(100vw-16px)] rounded-md border border-gold/40 bg-surface-raised p-3 text-[0.8rem] shadow-[0_14px_36px_rgba(0,0,0,0.7)]"
    >
      <p className="m-0 mb-1 font-heading text-[0.85rem] text-gold">{title}</p>
      {clear && <ClearLine {...clear} />}
      {rows.length === 0 ? (
        <p className="m-0 text-text-muted">No kills recorded.</p>
      ) : (
        <table className="w-full">
          <thead>
            <tr className="text-left text-[0.65rem] uppercase tracking-wide text-text-muted">
              <th className="py-1 pr-3">Boss</th>
              <th className="py-1 pr-3">Time killed</th>
              <th className="py-1 pr-3 text-right">Behind</th>
              <th className="py-1 pr-3 text-right">Points</th>
              <th className="py-1" />
            </tr>
          </thead>
          <tbody>
            {rows.map(({ boss, kill }) => (
              <tr key={boss} className={`border-t border-border/40 ${kill ? '' : 'text-text-muted'}`}>
                <td className="py-1 pr-3">{boss}</td>
                <td className="py-1 pr-3 tabular-nums whitespace-nowrap">{kill ? fmtLocalDateTimeSeconds(kill.killed_at) : '—'}</td>
                <td className={`py-1 pr-3 text-right tabular-nums whitespace-nowrap ${kill?.place === 1 ? 'text-gold' : ''}`}>
                  {kill ? fmtBehind(kill) : '—'}
                </td>
                <td className="py-1 pr-3 text-right tabular-nums">{kill ? fmtNum(kill.points) : '—'}</td>
                <td className="py-1 text-right">
                  {kill?.encounter_id != null && (
                    <Link to={`/parse/${kill.encounter_id}`} className="text-gold underline decoration-dotted underline-offset-2">
                      Parse
                    </Link>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>,
    document.body,
  )
}
