"""Account erasure (privacy policy section 8): ONE Postgres transaction
spanning the ``users`` and ``parses`` schemas, run from the routes via
``run_sync``.

- delete: rows that ARE the person (``users`` row + everything keyed to their
  Discord id, their voice observations, tamper reports about their uploads);
- tombstone: ``*_by`` author columns point at ``DELETED_USER_ID`` so FK /
  NOT NULL references stay valid;
- keep uploads as guild records: ``source_dsn`` -> ``plugin:deleted``,
  ``hidden_by`` cleared;
- character names are untouched (shared game data). In-memory caches are
  cleared by the route.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from psycopg.types.json import Json

from backend import pg
from backend.server import db as _users_db  # SCHEMA read at call time (tests re-point it)
from backend.server.parses import db as _parses_db  # SCHEMA read at call time (tests re-point it)

#: The placeholder users row every tombstoned reference points at.
DELETED_USER_ID = "deleted"
DELETED_SOURCE_DSN = "plugin:deleted"

# (table, column) pairs whose rows belong to the person and are deleted.
_OWNED_ROWS: tuple[tuple[str, str], ...] = (
    ("api_tokens", "user_id"),
    ("user_roles", "discord_id"),
    ("role_requests", "discord_id"),
    ("character_claims", "discord_id"),
    ("character_favorites", "discord_id"),
    ("download_events", "discord_id"),
    ("aa_plans", "discord_id"),
    ("user_availability", "discord_id"),
)

# (table, column) pairs that name the person as an actor; re-pointed at the
# tombstone. Nullable columns could be NULLed instead, but one rule for all
# keeps the audit meaning ("someone who has since left") consistent.
_AUTHOR_COLUMNS: tuple[tuple[str, str], ...] = (
    ("character_claims", "reviewed_by"),
    ("role_requests", "reviewed_by"),
    ("user_roles", "granted_by"),
    ("item_watch", "added_by"),
    ("raid_teams", "updated_by"),
    ("raid_roster_roles", "updated_by"),
    ("raid_placements", "updated_by"),
    ("character_availability", "set_by"),
    ("attendance_overrides", "set_by"),
    ("attendance_segments", "set_by"),
    ("discord_guild_links", "linked_by"),
    ("guild_settings", "updated_by"),
    # Recruitment: both author ids are tombstoned; the logo blob and the
    # profile text stay (guild assets, not the person's data). Contacts are
    # in-game character names — public Census game data, out of scope.
    ("guild_recruitment", "updated_by"),
    ("guild_recruitment", "logo_uploaded_by"),
)


@dataclass
class ErasureResult:
    found: bool
    deleted: dict[str, int] = field(default_factory=dict)
    tombstoned: dict[str, int] = field(default_factory=dict)
    parses_anonymised: int = 0
    tamper_reports_deleted: int = 0
    voice_observations_deleted: int = 0
    sessions_scrubbed: int = 0

    def as_dict(self) -> dict:
        return {
            "found": self.found,
            "deleted": self.deleted,
            "tombstoned": self.tombstoned,
            "parses_anonymised": self.parses_anonymised,
            "tamper_reports_deleted": self.tamper_reports_deleted,
            "voice_observations_deleted": self.voice_observations_deleted,
            "sessions_scrubbed": self.sessions_scrubbed,
        }


def _ensure_tombstone(conn, now: int) -> None:
    conn.execute(
        "INSERT INTO users (discord_id, discord_name, discord_username, avatar, first_seen, last_seen, "
        "access_status) VALUES (%s, 'Deleted user', 'deleted', NULL, %s, %s, 'denied') "
        "ON CONFLICT (discord_id) DO NOTHING",
        (DELETED_USER_ID, now, now),
    )


def erase_user_sync(
    discord_id: str,
    *,
    users_schema: str | None = None,
    parses_schema: str | None = None,
    now: int | None = None,
) -> ErasureResult:
    """Erase one Discord account from both schemas. Idempotent: a second
    call finds nothing and reports ``found=False``. The tombstone id itself
    can never be erased. The WHOLE erasure is one Postgres transaction with
    users constraints deferred,
    so a crash mid-way leaves nothing half-erased; migrations guarantee
    every table exists, so the per-table existence probes are gone."""
    if not discord_id or discord_id == DELETED_USER_ID:
        return ErasureResult(found=False)
    now = int(now if now is not None else time.time())
    result = ErasureResult(found=False)

    schema = users_schema if users_schema is not None else _users_db.SCHEMA
    with pg.connection(schema) as conn:
        # The users-referencing FKs are DEFERRABLE INITIALLY IMMEDIATE —
        # defer them all so statement order inside this transaction is free.
        conn.execute("SET CONSTRAINTS ALL DEFERRED")
        found_user = conn.execute("SELECT 1 FROM users WHERE discord_id = %s", (discord_id,)).fetchone()
        result.found = found_user is not None
        _ensure_tombstone(conn, now)
        for table, column in _AUTHOR_COLUMNS:
            cur = conn.execute(f"UPDATE {table} SET {column} = %s WHERE {column} = %s", (DELETED_USER_ID, discord_id))
            if cur.rowcount:
                result.tombstoned[f"{table}.{column}"] = cur.rowcount
        for table, column in _OWNED_ROWS:
            cur = conn.execute(f"DELETE FROM {table} WHERE {column} = %s", (discord_id,))
            if cur.rowcount:
                result.deleted[table] = cur.rowcount
        cur = conn.execute(
            "DELETE FROM attendance_observations WHERE kind = 'voice' AND character_name = %s", (discord_id,)
        )
        result.voice_observations_deleted = cur.rowcount
        # uploaders is jsonb: `?` is the key-exists operator (psycopg only
        # treats %s as a placeholder, so the bare ? passes through).
        rows = conn.execute(
            "SELECT id, uploaders FROM attendance_sessions WHERE uploaders ? %s", (discord_id,)
        ).fetchall()
        for row in rows:
            uploaders = row["uploaders"] or {}
            uploaders.pop(discord_id, None)
            conn.execute("UPDATE attendance_sessions SET uploaders = %s WHERE id = %s", (Json(uploaders), row["id"]))
            result.sessions_scrubbed += 1
        cur = conn.execute("DELETE FROM users WHERE discord_id = %s", (discord_id,))
        if cur.rowcount:
            result.deleted["users"] = cur.rowcount

        # ---- parses half: SAME transaction, schema switched in place with
        # SET LOCAL, so the whole erasure commits or rolls back as one unit
        # (a crash can't leave a half-erased account) and the connection's
        # remembered schema (pg.py) is still true once the transaction ends.
        conn.execute(pg.local_search_path_sql(parses_schema if parses_schema is not None else _parses_db.SCHEMA))
        dsn = f"plugin:{discord_id}"
        cur = conn.execute("UPDATE encounters SET source_dsn = %s WHERE source_dsn = %s", (DELETED_SOURCE_DSN, dsn))
        result.parses_anonymised = cur.rowcount
        conn.execute("UPDATE ingest_log SET source_dsn = %s WHERE source_dsn = %s", (DELETED_SOURCE_DSN, dsn))
        conn.execute("UPDATE encounters SET hidden_by = NULL WHERE hidden_by = %s", (discord_id,))
        cur = conn.execute("DELETE FROM tamper_reports WHERE uploader_discord_id = %s", (discord_id,))
        result.tamper_reports_deleted = cur.rowcount
        conn.execute("UPDATE tamper_reports SET acknowledged_by = NULL WHERE acknowledged_by = %s", (discord_id,))
        # Guild progression board: the admin who added a special or
        # recorded a kill. The rows stay (server records), the author goes.
        conn.execute("UPDATE progression_specials SET created_by = NULL WHERE created_by = %s", (discord_id,))
        conn.execute("UPDATE progression_manual_kills SET recorded_by = NULL WHERE recorded_by = %s", (discord_id,))
        # Kill submissions: the officer who sent one and the curator who
        # decided it. The submission rows stay for the curators' history.
        conn.execute("UPDATE progression_submissions SET submitted_by = NULL WHERE submitted_by = %s", (discord_id,))
        conn.execute("UPDATE progression_submissions SET decided_by = NULL WHERE decided_by = %s", (discord_id,))
        # Removals (soft deletes) and the activity log: the name at the
        # time identifies the person too, so it goes with the id.
        conn.execute("UPDATE progression_specials SET deleted_by = NULL WHERE deleted_by = %s", (discord_id,))
        conn.execute("UPDATE progression_manual_kills SET deleted_by = NULL WHERE deleted_by = %s", (discord_id,))
        conn.execute("UPDATE progression_activity SET actor = NULL, actor_name = NULL WHERE actor = %s", (discord_id,))
        conn.commit()

    return result
