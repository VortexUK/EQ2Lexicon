create schema if not exists parses;
set search_path to parses, public;

-- Where a combatant's class came from.
--
-- A character can play as another class (personas) while Census keeps
-- reporting one class for it, so combatants.cls is now decided from the
-- abilities used in the fight where they say, and from Census otherwise
-- (backend/server/parses/class_detection.py).
--
--   cls_census  what Census said at ingest, kept whichever one won
--   cls_source  'parse' or 'census'; NULL on rows from before this file,
--               where cls is the Census class
--
-- Both are nullable with no default: adding them rewrites nothing and holds
-- the table lock only for the catalogue change. Safe to run twice.
alter table combatants add column if not exists cls_census text;
alter table combatants add column if not exists cls_source text;
