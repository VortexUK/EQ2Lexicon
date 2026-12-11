-- SQL for scripts/dev/apply_zone_content.py (psycopg, raids schema): the
-- current overview / strategy rows the loader compares against before it
-- writes through the catalogue helpers.

-- :name select_raid_zone
SELECT id, overview_md, source, last_edited_by
FROM raid_zones WHERE zone_name_lower = %s;

-- :name list_raid_encounters_for_zone
SELECT id, mob_name, mob_name_lower, strategy_md, wiki_url, source, last_edited_by
FROM raid_encounters WHERE raid_zone_id = %s;
