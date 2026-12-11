/**
 * ProgressionManagePage — /rankings/progression/manage, the progression
 * curator's desk (admins and holders of the `progression_curator` role; the
 * server enforces the same gate). No nav entry: reached from the "Manage"
 * link on the Rankings page's Progression view.
 *
 * Sections: officer kill submissions to approve or reject
 * (rankings/SubmissionsReview), specials (admin/ProgressionSpecialsSection),
 * kills recorded by hand (rankings/HandKillsSection), and for admins only
 * the removed specials and kills with Restore (rankings/RemovedSection) and
 * the activity log (rankings/ActivitySection). A change in one section bumps
 * `reloadKey` so the others re-read.
 */
import { useCallback, useState } from 'react'
import { Link } from 'react-router-dom'

import { isAdmin, isProgressionCurator, useAuth } from '../hooks/useAuth'
import { ProgressionSpecialsSection } from './admin/ProgressionSpecialsSection'
import { ActivitySection } from './rankings/ActivitySection'
import { HandKillsSection } from './rankings/HandKillsSection'
import { RemovedSection } from './rankings/RemovedSection'
import { SubmissionsReview } from './rankings/SubmissionsReview'

const SECTION_CLS = 'mb-10'

export default function ProgressionManagePage() {
  const auth = useAuth()
  const [reloadKey, setReloadKey] = useState(0)
  const changed = useCallback(() => setReloadKey(k => k + 1), [])

  if (auth.status === 'loading') {
    return (
      <main className="max-w-[960px] mx-auto my-12 px-4">
        <p className="text-text-muted">Loading…</p>
      </main>
    )
  }

  if (!isProgressionCurator(auth)) {
    return (
      <main className="max-w-[960px] mx-auto my-12 px-4">
        <p className="mt-8 text-danger">Access denied.</p>
      </main>
    )
  }

  const admin = isAdmin(auth)
  return (
    <main className="max-w-[1100px] mx-auto my-8 px-4">
      <Link to="/rankings?view=progression" className="text-text-muted text-[0.9rem]">← Progression</Link>
      <h1 className="mt-2.5 mb-1 font-heading">Progression curation</h1>
      <p className="text-text-muted text-[0.9rem] mb-7">
        Review guilds' kill submissions, keep the specials, and record kills the site has no parse for.
      </p>
      <div className={SECTION_CLS}><SubmissionsReview admin={admin} reloadKey={reloadKey} onChange={changed} /></div>
      <div className={SECTION_CLS}><ProgressionSpecialsSection admin={admin} reloadKey={reloadKey} onChange={changed} /></div>
      <div className={SECTION_CLS}><HandKillsSection reloadKey={reloadKey} onChange={changed} /></div>
      {admin && <div className={SECTION_CLS}><RemovedSection reloadKey={reloadKey} onChange={changed} /></div>}
      {admin && <div className={SECTION_CLS}><ActivitySection reloadKey={reloadKey} /></div>}
    </main>
  )
}
