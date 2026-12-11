create schema if not exists parses;
set search_path to parses, public;

-- Guild progression board (backend/server/api/raid_progression.py).
--
-- The board scores each guild's first kill of every curated raid boss of
-- an expansion from the rankings kills dataset. "Specials" are extra
-- bosses a curator adds to one server's board: contested bosses and other
-- named mobs the rankings never rank. A special counts from uploaded parses
-- (fights.title_key = boss_key(name)). Kills nobody uploaded are recorded
-- by hand (progression_manual_kills, for a special or a raid boss), either
-- directly by a curator or by approving an officer's submission
-- (progression_submissions, with screenshots). Submissions and their
-- screenshots are kept 90 days: a pending one 90 days from its submission
-- (or last reopening), a decided one's screenshots 90 days from the
-- decision (run_tombstone_sweeps purges both).
--
--   name_key         boss_key(name): the fights.title_key a parse of it carries.
--   points_top/floor the special's own scoring range (the board defaults
--                    are 100 and 50).
--   zone + boss      a raid-boss target: the canonical zone name and the
--                    curated encounter name. A row targets a special OR a
--                    raid boss, never both (the one_target checks).
--   *_by             a Discord id; an account erasure sets them to NULL
--                    (backend/server/db/erasure.py).
--   deleted_at/_by   soft delete: a curator's removal (or a replacement)
--                    only hides the row; an admin can restore it. Every
--                    read and every unique index ignores deleted rows.
--
-- progression_activity is the durable trail of every change, written in
-- the same transaction as the change.
--
-- New tables only, no backfill: nothing here locks an existing table.

CREATE TABLE IF NOT EXISTS progression_specials (
    id               bigint   GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    world            text     NOT NULL,
    name             text     NOT NULL,
    name_key         text     NOT NULL,
    expansion_short  text     NOT NULL,
    points_top       integer  NOT NULL DEFAULT 100,
    points_floor     integer  NOT NULL DEFAULT 50,
    created_by       text,
    created_at       bigint   NOT NULL,
    deleted_at       bigint,
    deleted_by       text,
    CHECK (points_floor >= 0 AND points_floor <= points_top)
);
ALTER TABLE progression_specials ENABLE ROW LEVEL SECURITY;

-- One live special per name per server (the insert's conflict target).
CREATE UNIQUE INDEX IF NOT EXISTS uq_progression_specials_live
    ON progression_specials (world, name_key)
    WHERE deleted_at IS NULL;

-- One live row per guild per target: recording the same guild again
-- soft-deletes the old row and inserts the new one.
CREATE TABLE IF NOT EXISTS progression_manual_kills (
    id           bigint  GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    special_id   bigint  REFERENCES progression_specials(id) ON DELETE CASCADE,
    zone         text,
    boss         text,
    world        text    NOT NULL,
    guild_name   text    NOT NULL,
    killed_at    bigint  NOT NULL,
    note         text,
    recorded_by  text,
    recorded_at  bigint  NOT NULL,
    deleted_at   bigint,
    deleted_by   text,
    CONSTRAINT progression_manual_kills_one_target CHECK (
        (special_id IS NOT NULL AND zone IS NULL AND boss IS NULL)
        OR (special_id IS NULL AND zone IS NOT NULL AND boss IS NOT NULL)
    )
);
ALTER TABLE progression_manual_kills ENABLE ROW LEVEL SECURITY;

CREATE UNIQUE INDEX IF NOT EXISTS uq_progression_manual_kills_special
    ON progression_manual_kills (special_id, lower(guild_name))
    WHERE special_id IS NOT NULL AND deleted_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_progression_manual_kills_boss
    ON progression_manual_kills (world, zone, boss, lower(guild_name))
    WHERE special_id IS NULL AND deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_progression_manual_kills_world
    ON progression_manual_kills (world);

-- A guild officer's claim of a kill, with screenshots, waiting for a
-- curator. Approval writes the manual kill (kill_id: the row it wrote, so
-- an admin's reopen removes exactly that; replaced_kill_id: the guild's
-- earlier live kill the approval soft-deleted, which a reopen restores
-- when the guild has no live kill of the target by then). A decided row's
-- images are purged 90 days after the decision; a pending row (with its
-- images) 90 days after it was submitted or last reopened.
CREATE TABLE IF NOT EXISTS progression_submissions (
    id               bigint  GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    world            text    NOT NULL,
    guild_name       text    NOT NULL,
    special_id       bigint  REFERENCES progression_specials(id) ON DELETE CASCADE,
    zone             text,
    boss             text,
    killed_at        bigint  NOT NULL,
    note             text,
    submitted_by     text,
    submitted_at     bigint  NOT NULL,
    status           text    NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending', 'approved', 'rejected')),
    decided_by       text,
    decided_at       bigint,
    decision_note    text,
    kill_id          bigint  REFERENCES progression_manual_kills(id) ON DELETE SET NULL,
    replaced_kill_id bigint  REFERENCES progression_manual_kills(id) ON DELETE SET NULL,
    reopened_at      bigint,
    CONSTRAINT progression_submissions_one_target CHECK (
        (special_id IS NOT NULL AND zone IS NULL AND boss IS NULL)
        OR (special_id IS NULL AND zone IS NOT NULL AND boss IS NOT NULL)
    )
);
ALTER TABLE progression_submissions ENABLE ROW LEVEL SECURITY;

CREATE INDEX IF NOT EXISTS idx_progression_submissions_queue
    ON progression_submissions (world, status, submitted_at);
-- At most one pending submission per guild per target.
CREATE UNIQUE INDEX IF NOT EXISTS uq_progression_submissions_pending
    ON progression_submissions (
        world, lower(guild_name), COALESCE(special_id, 0), COALESCE(zone, ''), COALESCE(boss, '')
    )
    WHERE status = 'pending';

-- The screenshots: WebP re-encodes (at most 1920 px a side), 1 to 4 per
-- submission, kept 90 days after the decision (a pending row's go with it
-- at its own 90-day purge).
CREATE TABLE IF NOT EXISTS progression_submission_images (
    id             bigint   GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    submission_id  bigint   NOT NULL REFERENCES progression_submissions(id) ON DELETE CASCADE,
    position       integer  NOT NULL,
    content_type   text     NOT NULL,
    data           bytea    NOT NULL,
    byte_size      integer  NOT NULL
);
ALTER TABLE progression_submission_images ENABLE ROW LEVEL SECURITY;

CREATE INDEX IF NOT EXISTS idx_progression_submission_images_submission
    ON progression_submission_images (submission_id, position);

-- Every change to the board's hand-kept data, newest first per server.
--   actor       the Discord id (NULL for the retention sweep); erasure
--               nulls it and actor_name.
--   actor_name  the display name at the time.
--   target      the boss or special name.
--   detail      small JSON: old and new kill times, a reason, points.
CREATE TABLE IF NOT EXISTS progression_activity (
    id             bigint  GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    world          text    NOT NULL,
    at             bigint  NOT NULL,
    actor          text,
    actor_name     text,
    action         text    NOT NULL,
    guild_name     text,
    target         text,
    zone           text,
    submission_id  bigint,
    kill_id        bigint,
    special_id     bigint,
    detail         jsonb
);
ALTER TABLE progression_activity ENABLE ROW LEVEL SECURITY;

-- The log reads newest first by id (id order is insertion order).
CREATE INDEX IF NOT EXISTS idx_progression_activity_world
    ON progression_activity (world, id DESC);
