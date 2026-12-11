/**
 * GuildNameInput — guild-name text input with a <datalist> of suggestions fed
 * by a debounced GET /api/guilds/search (2+ characters). A sequence counter
 * drops results that arrive after a newer keystroke. Shared by the curator
 * forms (specials kills, hand-recorded kills).
 */
import { useRef, useState } from 'react'

import { useDebounce } from '../../hooks/useDebounce'
import { INPUT_CLS } from '../admin/types'

export function GuildNameInput({ id, value, onChange }: { id: string; value: string; onChange: (v: string) => void }) {
  const [options, setOptions] = useState<string[]>([])
  const seqRef = useRef(0)

  const search = useDebounce((q: string) => {
    const seq = ++seqRef.current
    if (q.trim().length < 2) {
      setOptions([])
      return
    }
    fetch(`/api/guilds/search?name=${encodeURIComponent(q.trim())}`, { credentials: 'include' })
      .then(r => (r.ok ? r.json() : { results: [] }))
      .then((d: { results?: { name: string }[] }) => {
        if (seq === seqRef.current) setOptions((d.results ?? []).map(g => g.name))
      })
      .catch(() => { if (seq === seqRef.current) setOptions([]) })
  }, 300)

  return (
    <>
      <input
        className={INPUT_CLS}
        list={id}
        value={value}
        placeholder="Guild name"
        aria-label="Guild name"
        onChange={e => { onChange(e.target.value); search(e.target.value) }}
      />
      <datalist id={id}>
        {options.map(n => <option key={n} value={n} />)}
      </datalist>
    </>
  )
}
