-- SQL for backend/server/api/raid_progression.py — the guild progression board,
-- its specials, manual kills and officer kill submissions.
--
-- list_special_parse_kills needs the shared player_count subquery
-- interpolated via .format() (the same `_PLAYER_COUNT_SQL` rankings.sql
-- composes), so that block must contain no other braces.

-- ---------------------------------------------------------------------------
-- zones schema
-- ---------------------------------------------------------------------------

-- :name list_raid_bosses_by_expansion
-- Every curated encounter of a zone typed raid_x4 or raid_x2, with the
-- canonical zone name the rankings kills carry, in the zone's encounter
-- order.
SELECT z.expansion_short, z.name AS zone, e.encounter_name
FROM zone_encounters e
JOIN zones z ON z.id = e.zone_id
WHERE EXISTS (SELECT 1 FROM zone_types t WHERE t.zone_id = z.id AND t.type IN ('raid_x4', 'raid_x2'))
ORDER BY z.expansion_short, z.name, e.position, e.encounter_name;

-- :name list_raid_zones_ordered
-- Every raid_x4 / raid_x2 zone with a curated roster, in the order the
-- board lists them: featured zones as the /raids lanes show them (the
-- uncategorised lane first, then categories by their position, then each
-- zone's position), then the rest, x4 before x2, by name.
SELECT z.expansion_short, z.name AS zone,
       f.zone_id IS NOT NULL AS featured,
       CASE WHEN f.category IS NULL THEN -1 ELSE COALESCE(c.position, 2147483647) END AS lane,
       COALESCE(f.position, 0) AS lane_position,
       EXISTS (SELECT 1 FROM zone_types x WHERE x.zone_id = z.id AND x.type = 'raid_x4') AS is_x4
FROM zones z
LEFT JOIN featured_raid_zones f ON f.zone_id = z.id
LEFT JOIN featured_raid_categories c
       ON c.expansion_short = z.expansion_short AND c.name = f.category
WHERE EXISTS (SELECT 1 FROM zone_types t WHERE t.zone_id = z.id AND t.type IN ('raid_x4', 'raid_x2'))
  AND EXISTS (SELECT 1 FROM zone_encounters e WHERE e.zone_id = z.id)
ORDER BY z.expansion_short, featured DESC, lane, lane_position, is_x4 DESC, z.name;

-- :name find_expansion_short
-- The stored spelling of an expansion short code, matched case-insensitively.
SELECT expansion_short FROM zones
WHERE lower(expansion_short) = lower(%s)
LIMIT 1;

-- ---------------------------------------------------------------------------
-- parses schema — specials
-- ---------------------------------------------------------------------------

-- :name list_specials
SELECT id, name, name_key, expansion_short, points_top, points_floor, created_by
FROM progression_specials
WHERE world = %s AND deleted_at IS NULL
ORDER BY expansion_short, name;

-- :name list_specials_for_expansion
SELECT id, name, name_key, expansion_short, points_top, points_floor
FROM progression_specials
WHERE world = %s AND expansion_short = %s AND deleted_at IS NULL
ORDER BY name;

-- :name select_special
SELECT id, name, name_key, expansion_short, points_top, points_floor
FROM progression_specials
WHERE id = %s AND world = %s AND deleted_at IS NULL;

-- :name insert_special
-- Returns no row when the world already has a live special with this name_key.
INSERT INTO progression_specials
    (world, name, name_key, expansion_short, points_top, points_floor, created_by, created_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (world, name_key) WHERE deleted_at IS NULL DO NOTHING
RETURNING id, name, name_key, expansion_short, points_top, points_floor, created_by;

-- :name soft_delete_special
-- Its manual kills stay untouched; the board and lists skip them while
-- the special is removed.
UPDATE progression_specials
SET deleted_at = %s, deleted_by = %s
WHERE id = %s AND world = %s AND deleted_at IS NULL
RETURNING id, name, expansion_short, points_top, points_floor;

-- :name select_special_for_update
-- Any special of the world, live or removed.
SELECT id, name, name_key, expansion_short, points_top, points_floor, deleted_at
FROM progression_specials
WHERE id = %s AND world = %s
FOR UPDATE;

-- :name find_live_special_by_key
SELECT id FROM progression_specials
WHERE world = %s AND name_key = %s AND deleted_at IS NULL;

-- :name restore_special
UPDATE progression_specials
SET deleted_at = NULL, deleted_by = NULL
WHERE id = %s
RETURNING id, name, name_key, expansion_short, points_top, points_floor, created_by;

-- :name list_removed_specials
SELECT id, name, expansion_short, points_top, points_floor, created_by, deleted_at, deleted_by
FROM progression_specials
WHERE world = %s AND deleted_at IS NOT NULL
ORDER BY deleted_at DESC, id DESC
LIMIT 200;

-- ---------------------------------------------------------------------------
-- parses schema — manual kills
-- ---------------------------------------------------------------------------

-- :name list_special_manual_kills
SELECT id, special_id, guild_name, killed_at, note, recorded_by
FROM progression_manual_kills
WHERE world = %s AND special_id IS NOT NULL AND deleted_at IS NULL
ORDER BY killed_at, id;

-- :name list_manual_kills_all
-- Every live manual kill of the world, newest first, with the special's
-- name; kills of a removed special are hidden with it.
SELECT k.id, k.guild_name, k.killed_at, k.note, k.special_id, s.name AS special_name, k.zone, k.boss,
       k.recorded_by
FROM progression_manual_kills k
LEFT JOIN progression_specials s ON s.id = k.special_id
WHERE k.world = %s AND k.deleted_at IS NULL
  AND (k.special_id IS NULL OR s.deleted_at IS NULL)
ORDER BY k.killed_at DESC, k.id DESC;

-- :name list_removed_kills
SELECT k.id, k.guild_name, k.killed_at, k.note, k.special_id, s.name AS special_name, k.zone, k.boss,
       k.recorded_by, k.deleted_at, k.deleted_by
FROM progression_manual_kills k
LEFT JOIN progression_specials s ON s.id = k.special_id
WHERE k.world = %s AND k.deleted_at IS NOT NULL
ORDER BY k.deleted_at DESC, k.id DESC
LIMIT 200;

-- :name list_manual_kills_for_specials
SELECT id, special_id, guild_name, killed_at, note
FROM progression_manual_kills
WHERE world = %s AND special_id = ANY(%s) AND deleted_at IS NULL
ORDER BY killed_at, id;

-- :name list_manual_boss_kills
-- Raid-boss manual kills of the world; the board keeps those whose
-- (zone, boss) is in the expansion's current raid list.
SELECT id, zone, boss, guild_name, killed_at
FROM progression_manual_kills
WHERE world = %s AND special_id IS NULL AND deleted_at IS NULL
ORDER BY killed_at, id;

-- :name insert_manual_kill
-- The caller soft-deletes the guild's live row for the target first.
INSERT INTO progression_manual_kills
    (special_id, zone, boss, world, guild_name, killed_at, note, recorded_by, recorded_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
RETURNING id, special_id, zone, boss, guild_name, killed_at, note, recorded_by;

-- :name select_manual_kill_for_target
-- One guild's live manual kill of one target (a special, or zone + boss).
SELECT id, special_id, zone, boss, guild_name, killed_at, note, recorded_by
FROM progression_manual_kills
WHERE world = %s AND lower(guild_name) = lower(%s) AND deleted_at IS NULL
  AND COALESCE(special_id, 0) = COALESCE(%s, 0)
  AND COALESCE(zone, '') = COALESCE(%s, '')
  AND COALESCE(boss, '') = COALESCE(%s, '')
FOR UPDATE;

-- :name select_manual_kill_for_update
-- Any manual kill of the world, live or removed, with its special's name.
SELECT k.id, k.special_id, s.name AS special_name, k.zone, k.boss, k.guild_name, k.killed_at, k.note,
       k.recorded_by, k.deleted_at
FROM progression_manual_kills k
LEFT JOIN progression_specials s ON s.id = k.special_id
WHERE k.id = %s AND k.world = %s
FOR UPDATE OF k;

-- :name soft_delete_manual_kill
UPDATE progression_manual_kills
SET deleted_at = %s, deleted_by = %s
WHERE id = %s AND deleted_at IS NULL;

-- :name restore_manual_kill
UPDATE progression_manual_kills
SET deleted_at = NULL, deleted_by = NULL
WHERE id = %s
RETURNING id, special_id, zone, boss, guild_name, killed_at, note, recorded_by;

-- :name list_special_parse_kills
-- The ranking upload (longest visible, verified, winning) of every fight
-- keyed on one of the specials. A special is never a curated mob, so its
-- fights key on boss_key(title) (parses/fights.py fight_title_key). The
-- caller applies the 7-player floor after the lazy classification.
SELECT f.title_key, e.id, e.zone, e.guild_name, e.started_at,
       ({player_count_sql}) AS player_count
FROM fights f
JOIN encounters e ON e.id = f.primary_winning_encounter_id
WHERE f.world = %s
  AND f.title_key = ANY(%s)
  AND COALESCE(btrim(e.guild_name), '') <> '';

-- ---------------------------------------------------------------------------
-- parses schema — officer kill submissions
-- ---------------------------------------------------------------------------

-- :name find_pending_submission
SELECT id FROM progression_submissions
WHERE world = %s AND lower(guild_name) = lower(%s) AND status = 'pending'
  AND COALESCE(special_id, 0) = COALESCE(%s, 0)
  AND COALESCE(zone, '') = COALESCE(%s, '')
  AND COALESCE(boss, '') = COALESCE(%s, '')
LIMIT 1;

-- :name insert_submission
INSERT INTO progression_submissions
    (world, guild_name, special_id, zone, boss, killed_at, note, submitted_by, submitted_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
RETURNING id;

-- :name insert_submission_image
INSERT INTO progression_submission_images (submission_id, position, content_type, data, byte_size)
VALUES (%s, %s, %s, %s, %s);

-- :name list_submissions_for_guilds
-- The latest submissions of the given guilds (lowercased names).
SELECT p.id, p.guild_name, p.special_id, s.name AS special_name, p.zone, p.boss, p.killed_at, p.note,
       p.status, p.submitted_at, p.decided_at, p.decision_note
FROM progression_submissions p
LEFT JOIN progression_specials s ON s.id = p.special_id
WHERE p.world = %s AND lower(p.guild_name) = ANY(%s)
ORDER BY p.submitted_at DESC, p.id DESC
LIMIT 50;

-- :name list_submissions_oldest_first
-- The pending queue (the only status read with this block): oldest
-- submission first, so the longest-waiting claim is decided first.
SELECT p.id, p.guild_name, p.special_id, s.name AS special_name, p.zone, p.boss, p.killed_at, p.note,
       p.status, p.submitted_at, p.decided_at, p.decision_note, p.submitted_by, p.decided_by
FROM progression_submissions p
LEFT JOIN progression_specials s ON s.id = p.special_id
WHERE p.world = %s AND p.status = %s
ORDER BY p.submitted_at, p.id
LIMIT 200;

-- :name list_submissions_newest_first
-- Approved or rejected submissions: most recently SUBMITTED first (by
-- submitted_at, not by decided_at).
SELECT p.id, p.guild_name, p.special_id, s.name AS special_name, p.zone, p.boss, p.killed_at, p.note,
       p.status, p.submitted_at, p.decided_at, p.decision_note, p.submitted_by, p.decided_by
FROM progression_submissions p
LEFT JOIN progression_specials s ON s.id = p.special_id
WHERE p.world = %s AND p.status = %s
ORDER BY p.submitted_at DESC, p.id DESC
LIMIT 200;

-- :name list_images_for_submissions
SELECT id, submission_id, byte_size
FROM progression_submission_images
WHERE submission_id = ANY(%s)
ORDER BY submission_id, position, id;

-- :name select_submission_image
SELECT i.content_type, i.data
FROM progression_submission_images i
JOIN progression_submissions p ON p.id = i.submission_id
WHERE i.id = %s AND i.submission_id = %s AND p.world = %s;

-- :name select_submission_for_update
SELECT p.id, p.guild_name, p.special_id, s.name AS special_name, p.zone, p.boss, p.killed_at, p.status,
       p.kill_id, p.replaced_kill_id
FROM progression_submissions p
LEFT JOIN progression_specials s ON s.id = p.special_id
WHERE p.id = %s AND p.world = %s
FOR UPDATE OF p;

-- :name decide_submission
UPDATE progression_submissions
SET status = %s, decided_by = %s, decided_at = %s, decision_note = %s, kill_id = %s, replaced_kill_id = %s
WHERE id = %s;

-- :name reopen_submission
UPDATE progression_submissions
SET status = 'pending', decided_by = NULL, decided_at = NULL, decision_note = NULL, kill_id = NULL,
    replaced_kill_id = NULL, reopened_at = %s
WHERE id = %s;

-- :name delete_submission_images
DELETE FROM progression_submission_images WHERE submission_id = %s;

-- :name purge_stale_submissions
-- Undecided submissions past the retention window (counted from the
-- submission or its last reopening); their images cascade.
WITH gone AS (
    DELETE FROM progression_submissions
    WHERE status = 'pending' AND GREATEST(submitted_at, COALESCE(reopened_at, 0)) < %s
    RETURNING id, world, guild_name, special_id, zone, boss, killed_at, submitted_at
)
SELECT g.id, g.world, g.guild_name, g.special_id, g.zone, g.boss, g.killed_at, g.submitted_at,
       s.name AS special_name
FROM gone g
LEFT JOIN progression_specials s ON s.id = g.special_id;

-- :name purge_decided_images
-- Screenshots of decided submissions once their keep-after-decision
-- window has passed.
DELETE FROM progression_submission_images i
USING progression_submissions p
WHERE p.id = i.submission_id AND p.status <> 'pending' AND p.decided_at <= %s
RETURNING i.id;

-- ---------------------------------------------------------------------------
-- parses schema — the activity log
-- ---------------------------------------------------------------------------

-- :name insert_activity
INSERT INTO progression_activity
    (world, at, actor, actor_name, action, guild_name, target, zone, submission_id, kill_id, special_id, detail)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb);

-- :name list_activity
-- Newest first; before = the last id of the previous page (NULL: from the top).
SELECT id, at, actor_name, action, guild_name, target, zone, detail
FROM progression_activity
WHERE world = %s AND (%s::bigint IS NULL OR id < %s::bigint)
ORDER BY id DESC
LIMIT %s;

-- :name sum_image_bytes
-- Bytes of every stored screenshot of one server, any status.
SELECT COALESCE(sum(i.byte_size), 0)::bigint AS total
FROM progression_submission_images i
JOIN progression_submissions p ON p.id = i.submission_id
WHERE p.world = %s;

-- :name sum_image_bytes_all
SELECT COALESCE(sum(byte_size), 0)::bigint AS total
FROM progression_submission_images;

-- :name list_raid_expansions
-- Every expansion with a raid_x4 or raid_x2 zone that has a curated roster,
-- newest first (the rankings' own ordering: expansion_year).
SELECT z.expansion_short, max(z.expansion_name) AS expansion_name, max(z.expansion_year) AS expansion_year
FROM zones z
WHERE z.expansion_short IS NOT NULL
  AND EXISTS (SELECT 1 FROM zone_types t WHERE t.zone_id = z.id AND t.type IN ('raid_x4', 'raid_x2'))
  AND EXISTS (SELECT 1 FROM zone_encounters e WHERE e.zone_id = z.id)
GROUP BY z.expansion_short
ORDER BY max(z.expansion_year) DESC NULLS LAST, z.expansion_short;
