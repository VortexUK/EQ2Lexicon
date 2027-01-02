# Rankings

Code: `backend/server/api/rankings.py` (+ `rankings.sql`). Consumers of the same
dataset: `backend/server/api/character/rankings.py` (the character page
Rankings tab), `backend/server/api/export.py` (the third-party export API) and
the parse page's per-class benchmark overlay (`benchmarks_for_boss`).

Rankings are computed on read from the parses tables. There is no separate
ranking store: one expensive step builds a per-world "kills dataset", and every
board is a cheap in-memory pass over it.

## The kills dataset

`_load_primary_boss_kills(world)` builds it:

1. **Select** every winning encounter for the world, with its player count.
   Hidden (soft-deleted) parses and uploads whose logger is not a character
   claimed by the uploading account are excluded in SQL.
2. **Classify lazily.** Combatants whose `is_player` flag is NULL (never
   classified, or reset by a curator edit — see below) are classified now, and
   the encounter's player count is re-read so the classified value decides the
   scope.
3. **Scope** by player count (`_scope_for`): 1 is solo and never ranks, 2–6 is
   `group`, 7+ is `raid`. Raid has no upper cap: ACT counts mercs, pets and
   swap-ins as players, so a 24-player raid routinely counts higher. The raid
   tuple's upper bound in `_SCOPES` is display only.
4. **Resolve the boss** (`_resolve_boss`, below) and canonicalise zone + title.
5. **Mirror-group** uploads of the same fight (`_group_into_fights`, shared with
   the parses list) and keep the primary (longest) upload.
6. **Attach combatants** for every kept fight in one query.
7. **Cut-parse gate.** ACT can end an encounter the moment any mob dies, which
   cuts multi-mob boss fights short and inflates encDPS. A kill of a curated
   encounter with more than one mob ranks only if every curated mob is present
   and accounted for: it died at least once, or it took at least 70 %
   (`CUT_PARSE_MIN_DAMAGE_SHARE`) of the median damage that mob takes in the
   ranked kills where it did die (`_mob_damage_reference`, needs three dead
   samples, rebuilt with the dataset and reused by the per-upload sync). The
   damage form covers death lines the logger never saw and mobs a mechanic
   removes (Gynok Moltor's four adds: half of all loggers record no deaths for
   them). Mob timings cannot be used because the ACT plugin stamps every
   combatant with the encounter's own start and end. The hostile rows come from
   a separate small query (`get_hostile_mobs_for_encounters`) so the combatants
   read stays covered by its index. Excluded kills are logged once per
   encounter and reported to admins at `GET /api/rankings/excluded`.
8. **Era lock** (below).

## Boss resolution and curated-zone gating

The zones catalogue (curator-managed encounter rosters) is authoritative:

- A fight title matching a curated encounter mob is a boss, remapped to the
  canonical zone + encounter name. This collapses ACT zone-name variants and
  makes all mobs of a multi-mob encounter resolve to one entry.
- Any other title never ranks, in any zone. Until 2026-10-26 uncurated zones
  fell back to the `is_boss` capitalised-title guess and listed those kills
  under an "Other" expansion; it filled with named trash, public quests,
  contested bosses and instance-numbered zone names ("Sebilis 2"), so it was
  retired. A zone ranks once a curator adds its roster.

Name matching goes through `_normalise_boss_key` (NFC, lowercase, apostrophe
and space variants collapsed). The frontend mirror is `normaliseBossName` in
`RankingsPage.tsx`, and the desktop parser's raid-only filter uses the same key
shape (`GET /api/zones/raid-bosses`, built by `_raid_boss_names` from
`raid_x4`/`raid_x2` zones). Keep all three in step.

## Raid vs group trees

`_cached_zones_data()` returns two dropdown trees, keyed by **zone type**:

- **Raid tree** — zones typed `raid_x4`, with every curated boss listed even
  before anyone has killed it.
- **Dungeon tree** — zones with the `dungeon` overlay type (curated max-level
  group instances).

Kills never add to either tree, so `_build_filters()` reads the catalogue
alone. Kills in uncurated zones stay in the database; they just never rank.

The trees are split by type rather than "has encounters" because curated
dungeons have bosses too and must not appear under Raids.

The filters endpoint also returns the raid expansions (newest first) and a
default expansion: the server's `current_xpac` (short code or full name) when it
has raids, otherwise the most recent expansion.

## Boards

| Metric | Scope | Board |
|---|---|---|
| `dps` / `hps` | raid, group | Per-character best encDPS/encHPS; optional class or archetype filter |
| `speed` | raid | Per-guild fastest clear |
| `speed` | group | Per-character fastest clear (dungeon groups are mixed-guild, so guild attribution is meaningless) |
| `guild_dps` | raid only | Per-guild best summed raid encDPS |

Percentiles are relative to the board leader *after* any class filter, so the
top displayed row always reads 100. Speed inverts the ratio (fastest / this).

Player rows use `_is_player_combatant` (an ally with a single-word name that is
not "Unknown"). The export API uses the same predicate so a ranked character
always appears there.

## Era lock

Once a server has rolled to a new expansion (`backend/server/xpac_rollover.py`
stamps `current_xpac_started_dt` with the *scheduled* rollover instant, not the
time the poller noticed), leaderboards for older expansions freeze: a kill in a
zone from an earlier expansion only ranks if it was ingested before that
cutoff. In-era zones, zones with no expansion info, and servers that have never
rolled over are untouched. Guild progression on the raids page reads parses
directly and is deliberately outside this filter.

## Caching and process locality

- **Kills cache** (`rankings_cache`, per world): ttl 2 hours, max_age 6
  hours, stale-while-revalidate. A stale board is served instantly while a
  background rebuild runs; only a completely cold cache blocks. The ttl is long
  on purpose: each rebuild reads every winning kill's combatants from Postgres
  (tens of MB of Supabase egress), so a short ttl under steady traffic can
  exhaust the monthly egress allowance. Fresh uploads reach the boards within
  about ten minutes.
- **One build per world.** The startup prewarm (`prewarm_rankings_kills`),
  stale background refreshes and cold-cache requests all await one shared task
  (`_kills_build_task`). `asyncio.shield` stops a navigation-aborted request
  from cancelling the build others are waiting on. `_rebuild_kills` writes the
  cache without reading it first, so the stale entry stays servable during the
  rebuild.
- **Filters never block on the scan** unless there is no curated catalogue at
  all (dev/tests), because the dropdowns' authoritative content is the
  catalogue, not the kills.
- **Benchmarks are cache-only** (`rankings_cache.peek`): the parse page must
  never trigger a rebuild inline; an empty overlay is the cold-cache behaviour.
- **Zone catalogue caches** (`_cached_zones_data`, `_zone_canonical_map`,
  `_encounter_required_mobs`, `_raid_boss_names`, the era-lock zone map) are
  per-process LRUs cleared by `invalidate_zones_cache()`. That only clears the
  worker that handled the curator edit, which is safe because a startup check
  in `backend/server/app.py` pins `WEB_CONCURRENCY=1`. Running more workers
  would need a shared invalidation channel or short TTLs.

`invalidate_zones_cache(zone_name, reclassify=...)` must be called after any
change to zones or encounter rosters. It clears the caches above and the parses
classifier map, and (when `reclassify`) resets `is_player` on that zone's
combatants so they reclassify on next read. The reset is a real UPDATE over
indexed rows, so curator edits pass their zone and run it via `run_sync`; edits
that cannot change classification (reorders, featured-raid curation) pass
`reclassify=False`.

## Worlds and threads

Each request resolves `current_world()` in the async handler and passes the
world down explicitly. Do not read `current_world()` inside executor threads
unless they were started with `run_sync` (which copies contextvars).

## Guild progression board

Code: `backend/server/api/raid_progression.py` (+ `.sql`), route
`GET /api/rankings/progression?xpac=<short>&scoring=time|place` (same login gate as the boards;
default expansion as `/api/rankings/filters` reports it).

**Scoring by time (default).** Each guild scores once per boss, from its own first kill. The
server first is the earliest kill by any guild. The step is the hour: with
`h = floor((guild_first - server_first) / 3600)` capped at 336 (14 days),
`points = round(top - (top - floor) * ln(1 + h/24) / ln(15))`: 100 for the
server first and anything under an hour behind, 99 at one hour, 93 at
twelve, 87 at a day, then 80, 74, … down to 50 from day 14. Timestamps stay
epoch seconds: each kill carries `behind_s` (seconds behind the server
first) and `place` (its order among the guilds' first kills of that boss,
by exact second; guilds tied to the second go by name; `server_first` is
place 1). A guild's total is the sum; ties go to the guild whose latest
scoring kill came first, then by name. The response also lists the
expansion's raid zones (`zones`: `{zone, bosses_total, bosses}`, the boss
names in encounter order, zones in the /raids featured-lane order, then by
name), its specials (`specials: [{name}]`, by name),
`specials_total`, and per guild `zone_kills` and `specials_killed`.

**Scoring by place.** `scoring=place` scores the same kills by finishing
order instead: `top` for the first guild, a tenth of `top` less for each
place after, never less than a tenth (100, 90, 80 … 10, 10). A special
scales from its own top; its floor applies to time scoring only. The gap in
time is ignored, ties and clears are unchanged. Anything other than `place`
means by time. The response's `scoring.mode` says which was used, `points`
(per kill and per guild) and `rank` follow it, every kill also carries
`points_time` and `points_place`, and the two boards are cached separately.
On the page the choice is the By time / By place tabs (`?scoring=place`).

**Clears.** A guild has cleared a zone when it has a first kill of every
boss in the zone's current list; the clear time is the latest of those
kills. Per guild, `zone_clears: {zone: {cleared_at, place, behind_s}}`, placed
by clear time, ties by guild name. A zone clear by itself carries no points
and specials are not part of any zone. A boss added to a zone later
un-clears it until the guild kills that boss too.

**Waves and the clear bonus.** Each board zone belongs to a wave: `launch`
(the zones the expansion shipped with) or `mid` (its mid-content update).
The wave is the zone's /raids lane: a featured category whose name reads
"Mid Content" in any spelling (`wave_of`: letters only, lower-case, equal to
`midcontent` or `mid`) is mid, every other category and the uncategorised
lane are launch, and so is a `raid_x4` zone that is not featured at all.
`zones[].wave` carries it and `waves: [{key, label, zones}]` lists the
waves that have zones, in order; the page draws a dotted divider before the
first mid-content column. A guild that has cleared every zone of a wave
earns that wave's clear bonus, scored like a kill from its own top
(`CLEAR_BONUS_TOP`: 200 for launch, 100 for mid) with the clear time being
the latest of the wave's zone clears: by time it falls over the same 14
days to half the top, by place it loses a tenth of the top per place and
never goes under a tenth. The bonus is added to the guild's `points` and
listed per guild as `wave_clears: {wave: {cleared_at, place, behind_s,
points, points_time, points_place}}`; the response's
`scoring.clear_bonus: {wave: {top, floor}}` gives the active system's
values. The board itemises the bonus in the Points cell and hangs a gold,
silver or bronze medal after the name of the first three guilds to clear
each wave (`wave_clears[wave].place` 1 to 3). A zone added to a wave later (a new mid-content zone, say) takes the
bonus away until the guild clears it too; `build_board` without a `waves`
map pays no bonus.

**Sources.**

- Raid bosses: the kills dataset above, raid scope only, for curated
  encounters of zones typed `raid_x4` in the expansion (x2 raids keep their
  per-boss rankings but are not on this board)
  (`_raid_bosses_by_expansion`, cleared by `invalidate_zones_cache`).
  Guildless kills are ignored and do not start the clock.
- Specials: bosses a curator adds per server (contested bosses and other
  mobs the rankings never rank), each with its own top and floor
  (`parses.progression_specials`, migration 0029). A special counts from the
  ranking upload of every fight whose `title_key` is `boss_key(name)` (guilded,
  7+ players) fought in a zone the catalogue places in the special's
  expansion (the fight's zone canonicalised through the zones names and
  aliases; a zone the catalogue does not know never counts) and, when that
  expansion is the server's current one and its start is known (the era
  lock `rankings._era_lock_for`), started at or after that start
  (`_special_parse_kill_counts`). A curated encounter mob or encounter name
  cannot be a special (409); a special whose name later becomes one is
  "shadowed": the board and the submit targets ignore it (that boss ranks as
  itself) and the curator list marks it `shadowed: true`.
- Manual kills (`parses.progression_manual_kills`): one live row per guild
  per target, the target being a special (`special_id`) or a listed raid boss
  (`zone` + `boss`, stored under the catalogue's spelling). Recorded by a
  curator or written by approving a submission; recording the same guild and
  target again soft-deletes the old row and inserts a new one (new id). When a guild has a parse and a
  manual kill of the same boss, the earlier wins (`encounter_id` is null when
  the manual one does; at the same second the parse wins and keeps its link).
  A manual kill of a boss that has left the curated list is ignored.
- Imported kills: Wuoshi's Echoes of Faydwer and Rise of Kunark first kills
  were imported from eq2tleraid.com on 2026-12-27 (`scripts/dev/import_eq2tleraid.py`),
  which read that site's openly readable Firebase collections and stored them raw
  in `parses.progression_imports` (migration 0032; one row per record per fetch)
  before writing them as manual kills (`recorded_by` null, note "Imported from
  eq2tleraid.com", activity action `kill_imported` with actor name "eq2tleraid
  import"). Per guild and target the earliest kill wins, so a curator's earlier
  row stays and a later one is soft-deleted; parse kills are untouched. The
  site's non-curated bosses became specials (Avatar of Growth / Fear / Mischief,
  The Pumpkin Headed Horseman and "Mayong Mistmoore (contested)" in EoF, The
  Tangrin in RoK), and Sawtooth the Ancient joined the Emerald Halls roster
  (which the import requires). Its timestamps are UTC to the minute: where a
  guild had also uploaded the kill, the two agreed to the minute.

**Curators.** The curator routes need the `curate_progression` capability:
the `progression_curator` role (migration 0030) or an admin. Their paths keep
the `/api/admin/progression/` prefix: `specials` (list; adding and removing
a special is admin-only, and the list's `can_manage_specials` says whether
the caller may), `specials/{id}/kills`, `kills` (`POST {special_id | zone+boss, guild_name,
killed_at, note?}`, `GET` newest first), `kills/{id}` (remove), and the
submission queue below. Lists carry display names (`created_by_name`,
`recorded_by_name`, `submitted_by_name`, `decided_by_name`), never Discord
ids. Every write drops the world's cached boards (otherwise 60 s) and bumps
the world's generation; a board build that started before a write does not
store its result. The expansion selector is every expansion with a curated
`raid_x4` zone (`_raid_expansions`, newest first); the default is the
server's current expansion, else the newest.

**Conflict of interest.** A curator who is not an admin may not approve or
reject a submission from a guild they belong to, nor record or remove a
manual kill for it (403: "You cannot decide a submission from your own
guild." / "You cannot record or remove kills for your own guild."). Belonging
is any of the caller's approved claims on the server being in that guild,
resolved from the character cache and census store like the officer check
(`_claim_guilds`); when a character's guild cannot be resolved, every guild is
refused. Admins (`ADMIN_DISCORD_IDS`) are exempt. The queue carries
`can_decide` and the kill lists `can_remove` so the page can disable buttons.

**Nothing removed is lost.** Specials and manual kills are soft-deleted
(`deleted_at`, `deleted_by`); every read, every list and the unique indexes
skip deleted rows. A removed special's kills stay untouched and drop off the
board with it. Admin-only (`require_admin`): `GET /api/admin/progression/removed`
(removed specials and kills, with `deleted_at` and `deleted_by_name`),
`POST .../specials/{id}/restore` (409 while a live special has the same name),
`POST .../kills/{id}/restore` (the guild's live kill of the same target is
removed in the same transaction) and `POST .../submissions/{id}/reopen` (back
to pending, decision cleared; reopening an approval removes the manual kill
that approval wrote, which the submission records as `kill_id`, and restores
the guild's earlier kill that approval replaced, `replaced_kill_id`, when the
guild has no live kill of the target by then: response
`{removed_kill_id, restored_kill_id}`, logged as `kill_restored`; 409 when
the guild already has another pending submission for the target). Approve,
kill restore and reopen answer 409 "This boss is no longer on the list."
when the target's special was removed or the boss left the curated list,
and approve answers 409 "Someone else just changed this kill; try again."
when a concurrent write took the guild's kill row first.

**Activity log.** `parses.progression_activity` gets one row, in the same
transaction, for every submission created, approved, rejected, reopened or
purged (no actor), special added, removed or restored, and manual kill
recorded (a replacement included), removed or restored, besides the
`audit_log` lines. Rows keep the actor's display name at the time; erasure
nulls the actor and the name. `detail` keys the page reads: `killed_at`,
`old_killed_at` + `new_killed_at` (a replaced kill, or a curator's corrected
time on approve), `reason` (a rejection), `points` (a special's top). Admin
only: `GET /api/admin/progression/activity?limit=100&before=<id>` returns
`{entries: [{id, at, actor_name, action, guild_name, target, zone, detail}],
next_before}`, newest first.

**Submissions.** An officer or leader of a guild (an approved claim on the
server whose roster rank is in the guild's officer ranks, rank 0 always;
served from the character cache, census store and roster cache, never a live
Census call) can submit a kill for that guild:

- `GET /api/rankings/progression/submit-options?xpac=` gives the guilds the
  caller may submit for, the expansion's targets (its raid bosses, then its
  specials) and `existing`: per guild, the kills the board already counts.
- `POST /api/rankings/progression/submissions` (multipart: `guild_name`,
  `kind` `boss` with `zone` + `boss` or `special` with `special_id`,
  `killed_at`, `note?`, 1 to 4 `images`; 10 an hour per session user, keyed
  on the session only (`session_user_rate_key`: an `Authorization` header,
  which this route never reads, does not change the bucket)). Refused with 409
  when the guild already has a pending submission for the target, or when the
  kill the board counts is at or before the submitted time (a later time would
  change nothing).
- `GET /api/rankings/progression/submissions/mine`: the latest 50 of the
  caller's guilds.

Screenshots: each file at most 3 MB raw (the app's 12 MiB request cap holds
four), PNG, JPEG, GIF, WebP or BMP only (Pillow may pick no other decoder),
at most 20 megapixels in total, re-encoded to WebP (quality 80, at most
1920 px a side, EXIF orientation applied, then no EXIF, ICC or other
metadata; an animated image keeps its first frame; a JPEG decodes straight
at the reduced size) one image at a time per process, and stored as `bytea` in
`progression_submission_images`. A generated noisy 1920x1080 frame comes out
at about 180 to 350 KB. They are kept for 90 days after the decision
(`IMAGE_RETENTION_AFTER_DECISION_S`; 0 would delete them in the decision's
transaction) and deleted by the retention sweep (`run_tombstone_sweeps`) once
`decided_at` + 90 days has passed. Undecided submissions are purged with their
images 90 days after `submitted_at` (or the last reopening), so a pending one
never loses its images sooner than a decided one. These purges run in their
own transaction after the tombstone and tamper sweeps, so a failure (logged
at WARNING) cannot roll the others back. The sweep's summary line
carries `progression_image_bytes`, the space the screenshots use. Curators see
the queue at `GET /api/admin/progression/submissions?status=pending|approved|rejected`
(pending oldest first, at most 200), with `images_total_bytes` for the server
and each entry's kept `images`. Each pending entry carries
`existing_kill` (the counted kill, its `source` parse or manual, and `delta_s`
= submitted minus existing, negative when the submission is earlier),
`server_first_at` and `would_be_server_first`. Images come from
`.../submissions/{id}/images/{image_id}` (`no-store`; 404 once purged). `POST .../approve`
(`{killed_at?, note?}`) writes the guild's manual kill, but never moves one on
record later, and returns `changed` (whether the board's counted kill moved);
`POST .../reject` (`{reason?}`) writes no kill. Both are one transaction and
409 once decided.

**Known limits.**

- Guilds are matched by name (trimmed, lowercased): a renamed guild is two
  guilds.
- Kill times are the uploader's clock (`started_at`).
- Deleting or hiding the parse of a guild's first kill moves its date to the
  next kill on record, and may move the server first for everyone.
- Kills made before a boss was curated count once a curator adds it: the
  board is recomputed from the parses, never frozen.
