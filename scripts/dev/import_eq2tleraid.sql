-- SQL for scripts/dev/import_eq2tleraid.py: the raw snapshot table
-- (parses.progression_imports, migration 0032) and the one specials lookup
-- the board's own sidecar lacks. Manual kills, activity rows and specials
-- are written with backend/server/api/raid_progression.sql's blocks.

-- :name insert_import_row
-- One record of one collection of one fetch; re-storing a fetch is a no-op.
INSERT INTO progression_imports (world, source, fetched_at, collection, key, payload)
VALUES (%s, %s, %s, %s, %s, %s::jsonb)
ON CONFLICT (world, source, fetched_at, collection, key) DO NOTHING;

-- :name latest_fetched_at
SELECT max(fetched_at) AS fetched_at
FROM progression_imports
WHERE world = %s AND source = %s;

-- :name load_snapshot
SELECT collection, key, payload
FROM progression_imports
WHERE world = %s AND source = %s AND fetched_at = %s
ORDER BY collection, key;

-- :name select_live_special_by_key
SELECT id, name, expansion_short
FROM progression_specials
WHERE world = %s AND name_key = %s AND deleted_at IS NULL;
