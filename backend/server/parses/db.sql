-- SQL for backend/server/parses/db.py (psycopg, parses schema).
-- Schema DDL lives in db/migrations/0002_parses.sql; this file is DML only.
-- The four insert blocks use %(name)s placeholders matched against the
-- models' as_db_params() dicts — change column ↔ field mappings there.

-- :name insert_encounter
INSERT INTO encounters (
    world, act_encid, title, zone,
    started_at, ended_at, duration_s,
    total_damage, encdps, kills, deaths, success_level,
    source_dsn, uploaded_by, guild_name, ingested_at, uploader_verified
) VALUES (
    %(world)s, %(act_encid)s, %(title)s, %(zone)s,
    %(started_at)s, %(ended_at)s, %(duration_s)s,
    %(total_damage)s, %(encdps)s, %(kills)s, %(deaths)s, %(success_level)s,
    %(source_dsn)s, %(uploaded_by)s, %(guild_name)s, %(ingested_at)s, %(uploader_verified)s
)
RETURNING id;

-- :name insert_combatant
INSERT INTO combatants (
    encounter_id, name, ally,
    started_at, ended_at, duration_s,
    damage, damage_perc, kills,
    healed, healed_perc, crit_heals, heals, cure_dispels,
    power_drain, power_replenish,
    dps, encdps, enchps,
    hits, crit_hits, blocked, misses, swings,
    heals_taken, damage_taken, deaths,
    to_hit, crit_dam_perc, crit_heal_perc, crit_types,
    threat_str, threat_delta,
    level, guild_name, cls, ilvl, cls_census, cls_source
) VALUES (
    %(encounter_id)s, %(name)s, %(ally)s,
    %(started_at)s, %(ended_at)s, %(duration_s)s,
    %(damage)s, %(damage_perc)s, %(kills)s,
    %(healed)s, %(healed_perc)s, %(crit_heals)s, %(heals)s, %(cure_dispels)s,
    %(power_drain)s, %(power_replenish)s,
    %(dps)s, %(encdps)s, %(enchps)s,
    %(hits)s, %(crit_hits)s, %(blocked)s, %(misses)s, %(swings)s,
    %(heals_taken)s, %(damage_taken)s, %(deaths)s,
    %(to_hit)s, %(crit_dam_perc)s, %(crit_heal_perc)s, %(crit_types)s,
    %(threat_str)s, %(threat_delta)s,
    %(level)s, %(guild_name)s, %(cls)s, %(ilvl)s, %(cls_census)s, %(cls_source)s
)
RETURNING id;

-- The background Census fill. A class decided from the fight (cls_source
-- 'parse') is kept: Census only fills cls where the fight did not say.
-- :name update_combatant_snapshot
UPDATE combatants SET
    level = %(level)s, guild_name = %(guild_name)s, ilvl = %(ilvl)s,
    cls_census = %(cls)s,
    cls = CASE WHEN cls_source = 'parse' THEN cls ELSE %(cls)s END,
    cls_source = CASE
        WHEN cls_source = 'parse' THEN cls_source
        WHEN %(cls)s::text IS NULL THEN NULL
        ELSE 'census'
    END
WHERE encounter_id = %(encounter_id)s AND name = %(name)s;

-- :name update_combatant_is_player
UPDATE combatants SET is_player = %s WHERE id = %s;

-- Only ally rows carry a classification (enemies are NULL by design), and
-- rows already NULL need no write — every skipped row is a heap tuple plus
-- seven index entries not rewritten.
-- :name invalidate_is_player_cache
UPDATE combatants SET is_player = NULL
WHERE ally = 1 AND is_player IS NOT NULL;

-- :name invalidate_is_player_for_zone
UPDATE combatants SET is_player = NULL
WHERE ally = 1 AND is_player IS NOT NULL
  AND encounter_id IN (SELECT id FROM encounters WHERE lower(zone) = lower(%s));

-- :name insert_damage_type
INSERT INTO damage_types (
    combatant_id, grouping_label, damage_type,
    started_at, ended_at, duration_s,
    damage, encdps, char_dps, dps,
    average, median, min_hit, max_hit,
    hits, crit_hits, blocked, misses, swings,
    to_hit, average_delay, crit_perc, crit_types
) VALUES (
    %(combatant_id)s, %(grouping_label)s, %(damage_type)s,
    %(started_at)s, %(ended_at)s, %(duration_s)s,
    %(damage)s, %(encdps)s, %(char_dps)s, %(dps)s,
    %(average)s, %(median)s, %(min_hit)s, %(max_hit)s,
    %(hits)s, %(crit_hits)s, %(blocked)s, %(misses)s, %(swings)s,
    %(to_hit)s, %(average_delay)s, %(crit_perc)s, %(crit_types)s
);

-- :name insert_attack_type
INSERT INTO attack_types (
    combatant_id, victim, swing_type, attack_name,
    started_at, ended_at, duration_s,
    damage, encdps, char_dps, dps,
    average, median, min_hit, max_hit, resist,
    hits, crit_hits, blocked, misses, swings,
    to_hit, average_delay, crit_perc, crit_types
) VALUES (
    %(combatant_id)s, %(victim)s, %(swing_type)s, %(attack_name)s,
    %(started_at)s, %(ended_at)s, %(duration_s)s,
    %(damage)s, %(encdps)s, %(char_dps)s, %(dps)s,
    %(average)s, %(median)s, %(min_hit)s, %(max_hit)s, %(resist)s,
    %(hits)s, %(crit_hits)s, %(blocked)s, %(misses)s, %(swings)s,
    %(to_hit)s, %(average_delay)s, %(crit_perc)s, %(crit_types)s
);

-- :name mark_ingested
INSERT INTO ingest_log (world, act_encid, encounter_id, ingested_at, source_dsn)
VALUES (%s, %s, %s, %s, %s)
ON CONFLICT (world, act_encid) DO NOTHING;

-- The (world, act_encid) primary key is the insert lock: claim it FIRST in
-- the ingest transaction (encounter_id NULL), then bind the encounter id.
-- A concurrent retry loses the claim and reports 'skipped' instead of a
-- UNIQUE violation mid-transaction.
-- :name claim_encid
INSERT INTO ingest_log (world, act_encid, encounter_id, ingested_at, source_dsn)
VALUES (%s, %s, NULL, %s, %s)
ON CONFLICT (world, act_encid) DO NOTHING
RETURNING act_encid;

-- :name bind_ingest_log
UPDATE ingest_log SET encounter_id = %s WHERE world = %s AND act_encid = %s;

-- Tombstones (encounter purged) expire after their window.
-- :name expire_ingest_tombstones
DELETE FROM ingest_log WHERE encounter_id IS NULL AND ingested_at < %s;

-- :name expire_tamper_reports
DELETE FROM tamper_reports
WHERE reported_at < %s OR (acknowledged_at IS NOT NULL AND acknowledged_at < %s);

-- ---------------------------------------------------------------------------
-- Lookup helpers
-- ---------------------------------------------------------------------------

-- :name check_is_ingested
SELECT 1 FROM ingest_log WHERE world = %s AND act_encid = %s LIMIT 1;

-- :name find_encounter_by_act_encid
SELECT * FROM encounters WHERE world = %s AND act_encid = %s LIMIT 1;

-- :name recent_encounters_by_zone
SELECT * FROM encounters
WHERE world = %s AND zone = %s
ORDER BY started_at DESC
LIMIT %s;

-- :name recent_encounters_all
SELECT * FROM encounters WHERE world = %s ORDER BY started_at DESC LIMIT %s;

-- The admin view's player count of encounter e: allied single-word names.
-- An expression, not a statement: list_encounters_for_admin selects it and
-- its min-players filter compares it, so both read the same number.
-- :name admin_player_count
(SELECT COUNT(*) FROM combatants c
   WHERE c.encounter_id = e.id AND c.ally = 1
     AND c.name != '' AND c.name != 'Unknown'
     AND strpos(c.name, ' ') = 0)

-- {where} = "WHERE …" and {player_count} = the admin_player_count block,
-- both composed in Python. (Comment kept OUTSIDE the block — the composed
-- fragment contains %s and psycopg counts placeholders inside comments.)
-- :name list_encounters_for_admin
SELECT e.id, e.title, e.zone, e.guild_name, e.uploaded_by, e.started_at,
       e.duration_s, e.success_level, e.hidden_at, e.hidden_by, e.client_warnings,
       {player_count} AS player_count
FROM encounters e
{where}
ORDER BY e.started_at DESC, e.id DESC
LIMIT %s;

-- :name delete_encounter
DELETE FROM encounters WHERE id = %s;

-- :name soft_delete_encounter
UPDATE encounters SET hidden_at = %s, hidden_by = %s WHERE id = %s AND hidden_at IS NULL;

-- :name unhide_encounter
UPDATE encounters SET hidden_at = NULL, hidden_by = NULL WHERE id = %s AND hidden_at IS NOT NULL;

-- :name set_encounter_guild_name
UPDATE encounters SET guild_name = %s WHERE id = %s;

-- :name select_unverified_uploads
-- One account's uploads as one character that were stored before the claim on
-- it was approved, with the guild and level frozen on that character's own row.
SELECT e.id, e.guild_name, c.guild_name AS snapshot_guild, c.level AS snapshot_level
FROM encounters e
LEFT JOIN LATERAL (
    SELECT guild_name, level FROM combatants
    WHERE encounter_id = e.id AND LOWER(name) = LOWER(e.uploaded_by)
    ORDER BY id LIMIT 1
) c ON TRUE
WHERE e.world = %s AND e.source_dsn = %s AND LOWER(e.uploaded_by) = LOWER(%s)
  AND e.uploader_verified = 0 AND e.ingested_at >= %s
ORDER BY e.started_at ASC, e.id ASC;

-- :name verify_upload
UPDATE encounters SET uploader_verified = 1, guild_name = %s
WHERE id = %s AND uploader_verified = 0;

-- :name get_combatants_for_encounter
SELECT * FROM combatants WHERE encounter_id = %s ORDER BY damage DESC;

-- Batched form of get_combatants_for_encounter: the rankings rebuild fetches
-- every primary kill's combatants in ONE query (= ANY). Narrowed to exactly
-- the columns the rankings / export / character-rankings pipelines read, and
-- shaped to be COVERED by idx_combatants_rankings_cover so the rankings read
-- is index-only (SELECT * would random-page ~150k wide rows).
-- :name get_combatants_for_encounters
SELECT encounter_id, name, ally, is_player, cls, level, ilvl, guild_name,
       encdps, enchps, damage, healed, deaths
FROM combatants WHERE encounter_id = ANY(%s) ORDER BY encounter_id, damage DESC;

-- :name get_hostile_mobs_for_encounters
-- The rankings' cut-parse gate: every non-ally row of the given uploads with
-- the columns the gate reads. Kept separate from get_combatants_for_encounters
-- so that query stays covered by idx_combatants_rankings_cover.
SELECT encounter_id, name, deaths, damage_taken
FROM combatants WHERE encounter_id = ANY(%s) AND ally = 0;

-- :name get_top_attacks_by_swing_type
SELECT * FROM attack_types
WHERE combatant_id = %s AND swing_type = ANY(%s)
ORDER BY damage DESC
LIMIT %s;

-- :name get_top_cures
SELECT * FROM attack_types
WHERE combatant_id = %s AND swing_type = ANY(%s)
ORDER BY hits DESC, damage DESC
LIMIT %s;

-- :name get_top_threats
SELECT * FROM attack_types
WHERE combatant_id = %s
  AND swing_type = ANY(%s)
  AND attack_name <> 'All'
ORDER BY damage DESC
LIMIT %s;

-- :name get_damage_types_for_combatant
SELECT * FROM damage_types
WHERE combatant_id = %s
ORDER BY damage DESC;

-- Bulk variants for the parse detail page: one statement per table for
-- every combatant in the encounter instead of five per combatant (a
-- 30-combatant raid parse was ~150 round trips). ROW_NUMBER() applies the
-- same per-combatant ordering + LIMIT as the single-row blocks above.

-- :name get_top_attacks_bulk
SELECT * FROM (
    SELECT a.*, ROW_NUMBER() OVER (PARTITION BY combatant_id ORDER BY damage DESC) AS rn
    FROM attack_types a
    WHERE combatant_id = ANY(%s) AND swing_type = ANY(%s)
) t WHERE rn <= %s
ORDER BY combatant_id, rn;

-- :name get_top_cures_bulk
SELECT * FROM (
    SELECT a.*, ROW_NUMBER() OVER (PARTITION BY combatant_id ORDER BY hits DESC, damage DESC) AS rn
    FROM attack_types a
    WHERE combatant_id = ANY(%s) AND swing_type = ANY(%s)
) t WHERE rn <= %s
ORDER BY combatant_id, rn;

-- :name get_top_threats_bulk
SELECT * FROM (
    SELECT a.*, ROW_NUMBER() OVER (PARTITION BY combatant_id ORDER BY damage DESC) AS rn
    FROM attack_types a
    WHERE combatant_id = ANY(%s) AND swing_type = ANY(%s) AND attack_name <> 'All'
) t WHERE rn <= %s
ORDER BY combatant_id, rn;

-- :name get_damage_types_bulk
SELECT * FROM damage_types
WHERE combatant_id = ANY(%s)
ORDER BY combatant_id, damage DESC;

-- ---------------------------------------------------------------------------
-- client_warnings + tamper_reports
-- ---------------------------------------------------------------------------

-- :name set_encounter_client_warnings
UPDATE encounters SET client_warnings = %s WHERE id = %s;

-- :name insert_tamper_report
INSERT INTO tamper_reports (
    world, act_encid, title, zone,
    started_at, ended_at, duration_s,
    total_damage, encdps,
    reason, reported_at,
    uploader_logger_name, uploader_discord_id, uploader_discord_name,
    guild_name, payload_json
) VALUES (
    %s, %s, %s, %s,
    %s, %s, %s,
    %s, %s,
    %s, %s,
    %s, %s, %s,
    %s, %s
)
ON CONFLICT (world, act_encid, uploader_discord_id) DO UPDATE SET
    reason = excluded.reason,
    reported_at = excluded.reported_at,
    payload_json = excluded.payload_json,
    acknowledged_at = NULL,
    acknowledged_by = NULL
RETURNING id;

-- {where} composed in Python (filters: world / reason / pending|ack|all).
-- Comment kept OUTSIDE the block — see list_encounters_for_admin.
-- :name list_tamper_reports
SELECT id, world, act_encid, title, zone,
       started_at, ended_at, duration_s,
       total_damage, encdps,
       reason, reported_at,
       uploader_logger_name, uploader_discord_id, uploader_discord_name,
       guild_name, payload_json,
       acknowledged_at, acknowledged_by
FROM tamper_reports
{where}
ORDER BY reported_at DESC
LIMIT %s;

-- The admin panel's listing for one server: that server's reports, then the
-- "unrouted" ones. A report is unrouted when its stored world is not one of
-- the served worlds (the tamper-report route does not gate logger_server),
-- so no server's panel would list it; every panel lists it instead, flagged.
-- Params: active world (flag), active world, served worlds, [extra], limit.
-- The server's own rows sort first so unrouted rows can never push them out
-- of the LIMIT. payload_json is left out: the panel does not show it and a
-- row's payload can be half a megabyte. {extra} is composed in Python
-- (reason / pending|ack). Comment kept OUTSIDE the block, as above.
-- :name list_tamper_reports_for_panel
SELECT id, world, act_encid, title, zone,
       started_at, ended_at, duration_s,
       total_damage, encdps,
       reason, reported_at,
       uploader_logger_name, uploader_discord_id, uploader_discord_name,
       guild_name,
       acknowledged_at, acknowledged_by,
       (world <> %s) AS unrouted
FROM tamper_reports
WHERE (world = %s OR world <> ALL(%s)){extra}
ORDER BY unrouted, reported_at DESC
LIMIT %s;

-- Pending reports stored under a world no server serves (see above).
-- :name count_pending_unrouted_tamper_reports
SELECT COUNT(*) AS n FROM tamper_reports WHERE acknowledged_at IS NULL AND world <> ALL(%s);

-- :name acknowledge_tamper_report
UPDATE tamper_reports
   SET acknowledged_at = %s, acknowledged_by = %s
 WHERE id = %s AND acknowledged_at IS NULL;

-- :name acknowledge_tamper_reports_bulk
UPDATE tamper_reports
   SET acknowledged_at = %s, acknowledged_by = %s
 WHERE id = ANY(%s) AND acknowledged_at IS NULL;

-- :name count_pending_tamper_reports
SELECT COUNT(*) AS n FROM tamper_reports WHERE acknowledged_at IS NULL;

-- :name count_pending_tamper_reports_for_world
SELECT COUNT(*) AS n FROM tamper_reports WHERE world = %s AND acknowledged_at IS NULL;

-- Ack EVERY pending report for a world in one statement — the spam-flood
-- escape hatch (a hammering uploader can create more than the 500-id batch
-- endpoint can clear in a sane number of round-trips).
-- :name acknowledge_all_pending_tamper_reports
UPDATE tamper_reports
   SET acknowledged_at = %s, acknowledged_by = %s
 WHERE world = %s AND acknowledged_at IS NULL;

-- Hard-delete already-reviewed reports for a world to reclaim space. Pending
-- rows are never touched.
-- :name delete_acknowledged_tamper_reports
DELETE FROM tamper_reports WHERE world = %s AND acknowledged_at IS NOT NULL;

-- ---------------------------------------------------------------------------
-- Tiered detail retention (cleanup sweep)
-- ---------------------------------------------------------------------------

-- Candidate encounters whose breakdown rows may be due for pruning: older
-- than the LONGEST tier, detail not yet pruned, not soft-deleted. The sweep
-- classifies each zone in Python (curated raid 30d / group-instance 14d /
-- other 7d) and prunes the subset whose tier cutoff has actually passed.
-- :name select_detail_prune_candidates
SELECT id, zone, started_at FROM encounters
WHERE detail_pruned_at IS NULL AND started_at < %s
ORDER BY started_at
LIMIT %s;

-- :name prune_detail_attack_types
DELETE FROM attack_types
WHERE combatant_id IN (SELECT id FROM combatants WHERE encounter_id = ANY(%s));

-- :name prune_detail_damage_types
DELETE FROM damage_types
WHERE combatant_id IN (SELECT id FROM combatants WHERE encounter_id = ANY(%s));

-- :name mark_detail_pruned
UPDATE encounters SET detail_pruned_at = %s WHERE id = ANY(%s);

-- ---------------------------------------------------------------------------
-- Spell audit (backend/server/spell_audit.py): flagged characters, scans,
-- and the parses they played in.
-- ---------------------------------------------------------------------------

-- :name select_flagged_character
SELECT world, name_lower, name, reason, details, flagged_at, flagged_by, cleared_at, cleared_by
FROM flagged_characters WHERE world = %s AND name_lower = %s;

-- :name upsert_flagged_character
-- Re-flagging a cleared character re-activates it with a fresh flagged_at;
-- re-flagging an active one keeps the original flagged_at.
INSERT INTO flagged_characters (world, name_lower, name, reason, details, flagged_at, flagged_by)
VALUES (%s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (world, name_lower) DO UPDATE SET
    name = excluded.name,
    reason = excluded.reason,
    details = excluded.details,
    flagged_at = CASE WHEN flagged_characters.cleared_at IS NULL THEN flagged_characters.flagged_at ELSE excluded.flagged_at END,
    flagged_by = excluded.flagged_by,
    cleared_at = NULL,
    cleared_by = NULL;

-- :name clear_flagged_character
UPDATE flagged_characters SET cleared_at = %s, cleared_by = %s
WHERE world = %s AND name_lower = %s AND cleared_at IS NULL;

-- :name list_flagged_characters
-- Active first (newest flag first), then cleared.
SELECT world, name_lower, name, reason, details, flagged_at, flagged_by, cleared_at, cleared_by
FROM flagged_characters
WHERE world = %s AND (%s OR cleared_at IS NULL)
ORDER BY (cleared_at IS NOT NULL), flagged_at DESC;

-- :name select_active_flags_among
SELECT name_lower FROM flagged_characters
WHERE world = %s AND cleared_at IS NULL AND name_lower = ANY(%s);

-- :name record_spell_scan
INSERT INTO spell_audit_scans (world, name_lower, scanned_at, result)
VALUES (%s, %s, %s, %s)
ON CONFLICT (world, name_lower) DO UPDATE SET scanned_at = excluded.scanned_at, result = excluded.result;

-- :name select_spell_scan_candidates
-- Players in winning kills since the cutoff, not scanned since the rescan
-- bound. Sticky flags (out-of-era spells, manual) are never re-scanned; a
-- census_hidden flag is, so it can lift itself once the character shows.
SELECT lower(c.name) AS name_lower, min(c.name) AS name, max(f.reason) AS active_reason
FROM combatants c
JOIN encounters e ON e.id = c.encounter_id
LEFT JOIN flagged_characters f
       ON f.world = e.world AND f.name_lower = lower(c.name) AND f.cleared_at IS NULL
WHERE e.world = %s AND e.success_level = 1 AND c.is_player = 1 AND e.started_at >= %s
  AND (f.name_lower IS NULL OR f.reason = 'census_hidden')
  AND NOT EXISTS (
      SELECT 1 FROM spell_audit_scans s
      WHERE s.world = e.world AND s.name_lower = lower(c.name) AND s.scanned_at >= %s)
GROUP BY lower(c.name)
ORDER BY lower(c.name)
LIMIT %s;

-- :name select_worlds_with_winning_kills_since
SELECT DISTINCT world FROM encounters WHERE success_level = 1 AND started_at >= %s;

-- :name select_encounters_with_player_since
-- Parses since the cutoff the character played in that still need the bar
-- or the tamper report. `reported` says the report already exists, so a
-- re-apply after a lift re-stamps without filing a second one.
SELECT DISTINCT e.id, e.act_encid, e.title, e.zone, e.started_at, e.ended_at, e.duration_s,
       e.total_damage, e.encdps, e.uploaded_by, e.source_dsn, e.guild_name, r.reported
FROM encounters e
JOIN combatants c ON c.encounter_id = e.id
CROSS JOIN LATERAL (
    SELECT EXISTS (
        SELECT 1 FROM tamper_reports t
        WHERE t.world = e.world AND t.act_encid = e.act_encid AND t.reason = %s) AS reported) r
WHERE e.world = %s AND c.is_player = 1 AND lower(c.name) = %s
  AND e.started_at >= %s
  AND (e.ranking_barred_at IS NULL OR NOT r.reported);

-- :name bar_window_encounters
-- Stamp every not-yet-barred parse started inside the incident window. The
-- upper bound is open while the window is (NULL).
UPDATE encounters SET ranking_barred_at = %s, ranking_barred_reason = %s
WHERE ranking_barred_at IS NULL AND started_at >= %s
  AND (%s::bigint IS NULL OR started_at < %s::bigint)
RETURNING fight_id;

-- :name select_active_flags_all
SELECT world, name_lower, details FROM flagged_characters
WHERE cleared_at IS NULL ORDER BY world, name_lower;

-- :name select_encounter_for_audit
SELECT e.id, e.act_encid, e.title, e.zone, e.started_at, e.ended_at, e.duration_s,
       e.total_damage, e.encdps, e.uploaded_by, e.source_dsn, e.guild_name
FROM encounters e WHERE e.id = %s AND e.world = %s;

-- :name select_encounters_barred_with_player
SELECT DISTINCT e.id, e.fight_id
FROM encounters e
JOIN combatants c ON c.encounter_id = e.id
WHERE e.world = %s AND c.is_player = 1 AND lower(c.name) = %s AND e.ranking_barred_reason = %s;

-- :name unbar_encounter
UPDATE encounters SET ranking_barred_at = NULL, ranking_barred_reason = NULL
WHERE id = %s AND ranking_barred_reason = %s;

-- :name select_other_active_flag_in_encounter
SELECT 1 AS hit
FROM combatants c
JOIN flagged_characters f ON f.world = %s AND f.name_lower = lower(c.name) AND f.cleared_at IS NULL
WHERE c.encounter_id = %s AND c.is_player = 1 AND f.name_lower <> %s
LIMIT 1;

-- :name bar_encounter_from_rankings
-- Permanent: never cleared by code (an admin would do it by hand, knowingly).
UPDATE encounters SET ranking_barred_at = %s, ranking_barred_reason = %s
WHERE id = %s AND ranking_barred_at IS NULL;

-- :name select_fights_with_audit_bars
SELECT DISTINCT fight_id FROM encounters
WHERE ranking_barred_reason = ANY(%s) AND fight_id IS NOT NULL;

-- :name unbar_all_for_reasons
UPDATE encounters SET ranking_barred_at = NULL, ranking_barred_reason = NULL
WHERE ranking_barred_reason = ANY(%s);
