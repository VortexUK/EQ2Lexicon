"""Credit uploads made while a character claim was still waiting for approval.

Ingest stores an upload from an unclaimed character with no guild and
``uploader_verified = 0``: it is listed under "No Guild" and never ranks. A
new member usually claims, raids the same evening and is approved the next
day, so approval has to reach back to those uploads. Both approval routes
(admin and officer) schedule :func:`credit_claimed_uploads` after the response.

Only the claim owner's own uploads as that character on that world are
touched, never another account's uploads under the same name. Hidden and
ranking-barred uploads stay hidden and barred.
"""

from __future__ import annotations

import logging
import time

from backend.core.log_safety import scrub
from backend.server.api.parses import ingest
from backend.server.core.executor import run_sync
from backend.server.parses.db import store as parses_db

_log = logging.getLogger(__name__)

#: How far back an approval reaches. Bounded because crediting an upload
#: groups its fight again, and fights made before 2026-10-21 must keep the
#: key they were made with (see ``fights.fight_title_key``).
CREDIT_WINDOW_S = 30 * 86400


def _pending_sync(world: str, source_dsn: str, character: str) -> list[dict]:
    conn = parses_db.init_db()
    try:
        return parses_db.unverified_uploads(conn, world, source_dsn, character, int(time.time()) - CREDIT_WINDOW_S)
    finally:
        conn.close()


def _credit_sync(rows: list[dict], current_guild: str | None) -> list[int]:
    conn = parses_db.init_db()
    try:
        return [r["id"] for r in rows if parses_db.verify_upload(conn, r["id"], _guild_for(r, current_guild))]
    finally:
        conn.close()


def _guild_for(row: dict, current_guild: str | None) -> str | None:
    """The guild the character was in for that fight. Its own row froze it at
    ingest; a resolved row (it has a level) with no guild means unguilded.
    An unresolved row falls back to the character's guild today."""
    if row["snapshot_guild"] or row["snapshot_level"] is not None:
        return row["snapshot_guild"] or None
    return current_guild


async def credit_claimed_uploads(discord_id: str, character: str, world: str) -> int:
    """Verify, attribute and rank the uploads ``discord_id`` made as
    ``character`` before the claim was approved. Returns how many changed.
    Never raises: it runs after the approval was already answered."""
    try:
        rows = await run_sync(_pending_sync, world, f"plugin:{discord_id}", character)
        if not rows:
            return 0
        guild = await ingest._resolve_uploader_guild_async(character, world, allow_census=True)
        current_guild = guild if isinstance(guild, str) else None
        changed = await run_sync(_credit_sync, rows, current_guild)
        for encounter_id in changed:
            await ingest._sync_rankings_for_encounter(encounter_id)
        _log.info("[parses-claim] credited %d earlier uploads to %s (world=%s)", len(changed), scrub(character), world)
        return len(changed)
    except Exception as exc:
        _log.warning("[parses-claim] crediting earlier uploads of %s failed: %s", scrub(character), exc)
        return 0
