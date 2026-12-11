/**
 * Modal — centred Card over a dimmed, blurred backdrop, portaled to <body>.
 *
 * The same overlay pattern ZonePickerModal uses (portal so z-modal escapes any
 * ancestor stacking context), as a reusable primitive with a title bar and
 * close button. Backdrop click and Escape call `onClose`.
 */
import { useEffect, type ReactNode } from 'react'
import { createPortal } from 'react-dom'

import { Button } from './Button'
import { Card } from './Card'

interface ModalProps {
  title: string
  onClose: () => void
  children: ReactNode
  /** Width/height classes for the card (default `max-w-lg`). */
  className?: string
}

export function Modal({ title, onClose, children, className = 'max-w-lg' }: ModalProps) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose() }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [onClose])

  return createPortal(
    <div
      className="fixed inset-0 z-modal flex items-center justify-center bg-bg/70 backdrop-blur-sm p-4"
      role="dialog"
      aria-modal="true"
      aria-label={title}
      onClick={onClose}
    >
      <div onClick={e => e.stopPropagation()} className="contents">
        <Card className={`w-full max-h-[90vh] overflow-y-auto flex flex-col ${className}`}>
          <div className="flex items-center justify-between mb-3">
            <h2 className="m-0 font-heading text-gold text-[1.1rem]">{title}</h2>
            <Button variant="ghost" size="icon" aria-label="Close" onClick={onClose}>×</Button>
          </div>
          {children}
        </Card>
      </div>
    </div>,
    document.body,
  )
}
