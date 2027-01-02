create schema if not exists parses;
set search_path to parses, public;

-- Raw snapshots of third-party progression data the board's manual kills
-- were imported from (scripts/dev/import_eq2tleraid.py). One row per
-- record of one collection of one fetch: the exact JSON the source served,
-- so an import can be re-run, audited or redone from what was actually
-- read rather than from a file on someone's disk.
--
--   source      the site ('eq2tleraid').
--   fetched_at  epoch seconds of the fetch; every row of one fetch shares it.
--   collection  the source's own grouping ('expansion', 'zone', 'boss', 'guild').
--   key         the record's id in the source.
--   payload     the record as served.
--
-- New table only, no backfill: nothing here locks an existing table.

CREATE TABLE IF NOT EXISTS progression_imports (
    id          bigint  GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    world       text    NOT NULL,
    source      text    NOT NULL,
    fetched_at  bigint  NOT NULL,
    collection  text    NOT NULL,
    key         text    NOT NULL,
    payload     jsonb   NOT NULL,
    UNIQUE (world, source, fetched_at, collection, key)
);
ALTER TABLE progression_imports ENABLE ROW LEVEL SECURITY;
