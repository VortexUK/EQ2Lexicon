"""POST /parses/ingest — ACT-plugin upload + HMAC validation + snapshot resolve.

The Pydantic ingest models live in models.py so they can be type-imported
without dragging these helpers along.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
from typing import Any

import psycopg
from fastapi import BackgroundTasks, Depends, HTTPException, Request

from backend.census.store import store as census_store
from backend.core.log_safety import scrub
from backend.server import spell_audit
from backend.server.api.parses import router
from backend.server.api.parses.list import _classify_zone
from backend.server.api.parses.models import (
    IngestAttackType,
    IngestCombatant,
    IngestDamageType,
    IngestEncounter,
    IngestRequest,
    IngestResponse,
)
from backend.server.auth_deps import require_user_session_or_token
from backend.server.cache import character_cache
from backend.server.config import ALLOWED_SERVERS as _ALLOWED_SERVERS
from backend.server.config import INGEST_SKIP_ZONES as _INGEST_SKIP_ZONES
from backend.server.config import WORLD as _WORLD
from backend.server.core.audit_log import audit_log
from backend.server.core.census_lifecycle import shared_census_client
from backend.server.core.client_throttle import client_throttle
from backend.server.core.executor import run_sync
from backend.server.core.log_coalesce import Coalescer
from backend.server.core.session_user import TokenUser
from backend.server.core.validation import sanitize_world as _sanitize_world
from backend.server.core.validation import validate_character_name as _validate_character_name
from backend.server.db import get_active_claims
from backend.server.limiter import client_ip, limiter, upload_rate_key
from backend.server.parses import class_detection, fights, plausibility
from backend.server.parses.db import store as parses_db
from backend.server.parses.models import (
    AttackType,
    Combatant,
    CombatantSnapshot,
    DamageType,
    Encounter,
    _to_bool_tf,
    _to_float,
    _to_int,
    _to_perc,
    _to_str_or_none,
    _to_ts,
    _to_unix,
)
from backend.server.parses.pet_detection import classify_combatants, is_known_pet_name

_log = logging.getLogger(__name__)

# One log line per skipped zone per window, however many uploads it drops.
_skip_zone_log = Coalescer()
_SKIP_ZONE_LOG_EVERY_S = 600

# The background snapshot resolver hits Census once per never-seen player
# name (serial). A real raid is ≤24 players + a few mercs, and the first
# never-seen name warms the whole guild roster, so this cap is generous for
# legitimate uploads while bounding a hostile payload's Census amplification.
_MAX_SNAPSHOT_NAMES = 40

# Pre-lowered comparison set so each ingest doesn't redo the work.
# Computed at module import — env changes need a process restart, same
# as ADMIN_DISCORD_IDS. ALLOWED_SERVERS itself stays in its original
# casing for display in /auth/whoami responses.
_ALLOWED_SERVERS_LOWER: frozenset[str] = frozenset(s.lower() for s in _ALLOWED_SERVERS)

# _sanitize_world and _validate_character_name are imported from backend.server.core.validation.


class _CensusUnavailable:
    """Sentinel — distinct from None.

    Signals "Census API/network error — try again later" as opposed to
    "character is genuinely unguilded" (None). Callers can schedule a
    background retry instead of permanently writing NULL as the guild.
    """

    __slots__ = ()


CENSUS_UNAVAILABLE = _CensusUnavailable()


#: Tests upload as fake users with no claims; the conftest turns the binding
#: off except where a test opts in (``uploader_claims_enforced``).
ENFORCE_UPLOADER_CLAIMS = True


async def _uploader_claimed(user_id: str, uploader: str, world: str) -> bool:
    """True when ``user_id`` holds an approved claim on ``uploader`` for ``world``.

    Uploads bind to the TOKEN OWNER's characters, not to whatever name the
    client puts in ``logger_name`` — otherwise any approved account can file
    fights (and attendance) under a rival guild's roster."""
    if not ENFORCE_UPLOADER_CLAIMS:
        return True
    claims = await get_active_claims(user_id, world=world)
    wanted = uploader.lower()
    return any(c["character_name"].lower() == wanted for c in claims["approved"])


async def _resolve_uploader_guild_async(
    uploader: str,
    world: str | None = None,
    *,
    allow_census: bool = False,
) -> str | None | _CensusUnavailable:
    """Uploader's guild: character_cache (any age), then census_store; Census
    only when ``allow_census`` (background tasks). The HTTP response path must
    never wait on Census — the plugin's HttpClient times out at 20 s.

    A guild learned from Census triggers a fire-and-forget roster prewarm.
    ``world`` (the upload's logger_server) is sanitised; empty or malformed
    falls back to EQ2_WORLD so nothing unvalidated reaches a Census URL.

    Returns:
      - ``str``                — guild name (character is in this guild)
      - ``None``               — character is genuinely unguilded (or 'local' uploader)
      - ``CENSUS_UNAVAILABLE`` — Census API/network error; caller should retry later
    """
    if not uploader or uploader == "local":
        return None

    effective_world = _sanitize_world(world) or _WORLD
    world_lower = effective_world.lower()
    # Delimiter stays as ":" to keep cache keys compatible with the
    # rest of the app (characters.py, character.py, guild.py prewarm,
    # etc.). Collision-via-world is blocked by _sanitize_world above;
    # collision-via-name is blocked by the EQ2-name regex applied to
    # logger_name on the way in to the ingest route.
    cache_key = f"{uploader.lower()}:{world_lower}"
    cached, _ = character_cache.get_stale(cache_key)
    if cached is not None:
        return getattr(cached, "guild_name", None) or None

    # Durable store — no Census. A known uploader (from any prior path) is
    # served from here forever; skip the prewarm since their roster is already
    # persisted and combatant resolution will hit the store.
    stored = await run_sync(_store_get_one_sync, uploader, effective_world)
    if stored is not None:
        return stored.get("guild_name") or None

    if not allow_census:
        return CENSUS_UNAVAILABLE

    try:
        async with shared_census_client() as client:
            guild_name = await client.get_character_guild_name(uploader, effective_world)
    except Exception as exc:
        _log.warning("Census guild lookup failed for %r: %s", scrub(uploader), exc)
        return CENSUS_UNAVAILABLE

    if not guild_name:
        return None

    # Background full-guild fetch — populates character_cache for every
    # member, so subsequent raid uploads from the same guild are
    # zero-Census. We don't await it; the encounter ingest can proceed
    # while the roster pre-warm runs.
    asyncio.create_task(_prewarm_guild_silently(guild_name, effective_world))
    return guild_name


async def _prewarm_guild_silently(guild_name: str, world: str) -> None:
    """Background roster pre-warm used by _resolve_uploader_guild_async.
    ``world`` is the upload's world (logger_server), never the request host's.
    Imports lazily to dodge the api.guild ↔ api.parses circular dependency,
    and never raises — pre-warm failure must not affect ingest success."""
    try:
        from backend.server.guild_cache import _fetch_and_cache_guild  # noqa: PLC0415

        await _fetch_and_cache_guild(guild_name, world)
    except Exception as exc:
        _log.warning("Background guild prewarm failed for %s: %s", guild_name, exc)


async def _resolve_combatant_snapshots(
    names: list[str],
    world: str | None = None,
) -> dict[str, CombatantSnapshot]:
    """Snapshot each player's level/guild/class/ilvl at ingest so later Census
    drift cannot rewrite history. Background-only: cache, then census_store,
    then Census for never-seen names (awaiting a full roster prewarm so the
    rest of the raid hits the store). Unresolved names are absent from the
    result (the combatant row keeps NULLs). Never raises.
    """
    # Same sanitisation as _resolve_uploader_guild_async — a malformed
    # logger_server can't end up in a Census URL.
    effective_world = _sanitize_world(world) or _WORLD
    world_lower = effective_world.lower()
    out: dict[str, CombatantSnapshot] = {}
    # Never hold a pooled connection across a Census await: the sync pool has
    # five slots, and a raid-night burst of resolvers parked on 30 s Census
    # calls would exhaust it and trip the idle-in-transaction timeout. Store
    # work runs in short executor hops; the semaphore caps how many resolvers
    # hit Census at once.
    async with _RESOLVER_SEM:
        stored = await run_sync(_store_lookup_sync, names, effective_world)
        async with shared_census_client() as client:
            for name in names:
                cache_key = f"{name.lower()}:{world_lower}"
                snap: CombatantSnapshot | None = None

                cached, _ = character_cache.get_stale(cache_key)
                if cached is not None:
                    snap = _snapshot_from_cache(cached)
                elif name.lower() in stored:
                    snap = _snapshot_from_store_data(stored[name.lower()])
                else:
                    # Never seen anywhere → learn the guild, then warm +
                    # persist the whole roster (awaited so the remaining
                    # names hit the cache/store). The thundering-herd guard
                    # in _fetch_and_cache_guild dedupes against the
                    # uploader's own prewarm for the same guild.
                    try:
                        guild_name = await client.get_character_guild_name(name, effective_world)
                    except Exception as exc:
                        _log.warning("Combatant guild lookup failed for %r: %s", name, exc)
                        guild_name = None
                    if guild_name:
                        await _prewarm_guild_silently(guild_name, effective_world)
                        cached, _ = character_cache.get_stale(cache_key)
                        if cached is not None:
                            snap = _snapshot_from_cache(cached)
                        else:
                            data = await run_sync(_store_get_one_sync, name, effective_world)
                            if data is not None:
                                snap = _snapshot_from_store_data(data)

                # iLvl backfill — only when we have a class but still no ilvl
                # (neither cache nor store had equipment). One Census fetch,
                # written through to the store so it's durable.
                if snap is not None and snap.cls and snap.ilvl is None:
                    try:
                        char = await client.get_character(name, effective_world)
                    except Exception as exc:
                        _log.warning("Combatant ilvl backfill failed for %r: %s", name, exc)
                        char = None
                    if char is not None:
                        from backend.server.api.character import (
                            _build_char_response,  # noqa: PLC0415 — local, avoid circular import
                        )

                        resp = _build_char_response(char)
                        character_cache.set(cache_key, resp)
                        await run_sync(_store_put_one_sync, name, effective_world, resp.model_dump())
                        snap = _snapshot_from_cache(resp)

                if snap is not None:
                    out[name] = snap
    return out


#: At most this many snapshot resolvers talk to Census concurrently.
_RESOLVER_SEM = asyncio.Semaphore(2)


def _store_lookup_sync(names: list[str], world: str) -> dict[str, dict]:
    """One batched census_store read; the connection is returned before any await."""
    conn = census_store.init_db()
    try:
        return census_store.get_characters(conn, names, world)
    finally:
        conn.close()


def _store_get_one_sync(name: str, world: str) -> dict | None:
    conn = census_store.init_db()
    try:
        rec = census_store.get_character(conn, name, world)
        return rec["data"] if rec is not None else None
    finally:
        conn.close()


def _store_put_one_sync(name: str, world: str, data: dict) -> None:
    conn = census_store.init_db()
    try:
        census_store.upsert_character(conn, name, world, data, resolved=True)
        conn.commit()
    finally:
        conn.close()


def _snapshot_from_cache(cached: object) -> CombatantSnapshot:
    """Build a CombatantSnapshot from a cached CharacterResponse-shaped object."""
    return CombatantSnapshot(
        level=getattr(cached, "level", None),
        guild_name=getattr(cached, "guild_name", None),
        cls=getattr(cached, "cls", None),
        ilvl=getattr(cached, "ilvl", None),
    )


def _snapshot_from_store_data(data: dict) -> CombatantSnapshot:
    """Build a CombatantSnapshot from a census_store record's ``data`` dict."""
    return CombatantSnapshot(
        level=data.get("level"),
        guild_name=data.get("guild_name"),
        cls=data.get("cls"),
        ilvl=data.get("ilvl"),
    )


def _cached_snapshots(names: list[str], world: str | None = None) -> dict[str, CombatantSnapshot]:
    """No-Census snapshot lookup for the ingest response path — never calls
    Census, so an upload can't block/time out on it. Checks the hot in-memory
    character_cache first, then falls back to the durable census_store (which
    keeps last-known character data forever). Anything absent from both is left
    to the background task to resolve."""
    effective_world = _sanitize_world(world) or _WORLD
    world_lower = effective_world.lower()
    out: dict[str, CombatantSnapshot] = {}
    store_conn = census_store.init_db()
    try:
        for name in names:
            cached, _ = character_cache.get_stale(f"{name.lower()}:{world_lower}")
            if cached is not None:
                out[name] = _snapshot_from_cache(cached)
                continue
            rec = census_store.get_character(store_conn, name, effective_world)
            if rec is not None:
                out[name] = _snapshot_from_store_data(rec["data"])
    finally:
        store_conn.close()
    return out


def _update_snapshots_sync(encounter_id: int, snapshots: dict[str, CombatantSnapshot]) -> None:
    conn = parses_db.init_db()
    try:
        parses_db.update_combatant_snapshots(conn, encounter_id, snapshots)
        # Re-classify pets/players because cls just changed. The
        # classifier is stage-5-driven by cls, so a fresh resolution can flip
        # an unconfirmed ally to player (or unblock a higher-rank slot in the
        # bucket-fill pool for a different unconfirmed contributor).
        rows = parses_db.get_combatants_for_encounter(conn, encounter_id)
        enc = conn.execute(
            "SELECT zone FROM encounters WHERE id = %s",
            (encounter_id,),
        ).fetchone()
        zone = enc["zone"] if enc else None
        zone_category = _classify_zone(zone)
        classification = classify_combatants(rows, zone_category)
        parses_db.update_combatant_is_player(conn, classification)
        conn.commit()
    finally:
        conn.close()


async def _sync_rankings_for_encounter(encounter_id: int) -> None:
    """Refresh just this upload's fight in the cached rankings dataset."""
    from backend.server.api.rankings import sync_encounter  # noqa: PLC0415 — local: avoid import cycle

    await sync_encounter(encounter_id)


async def _backfill_encounter_guild(encounter_id: int, uploader: str, world: str | None) -> None:
    """Background: retry a Census guild lookup that failed at ingest time.

    Called when _resolve_uploader_guild_async returns CENSUS_UNAVAILABLE —
    Census was transiently down and we committed the encounter with
    guild_name=NULL. A single retry after the response is sent is usually
    enough to resolve the guild once Census recovers.

    Never raises — guild attribution failure must not surface errors to
    the user after the parse was already accepted.
    """
    try:
        result = await _resolve_uploader_guild_async(uploader, world, allow_census=True)
        if isinstance(result, _CensusUnavailable):
            _log.info(
                "[parses-ingest] Background guild backfill for encounter %s: Census still unavailable, will retry on next opportunity",
                encounter_id,
            )
            return
        if result is None:
            _log.debug(
                "[parses-ingest] Background guild backfill for encounter %s: no guild (unguilded)",
                encounter_id,
            )
            return

        def _set_guild() -> None:
            conn = parses_db.init_db()
            try:
                parses_db.set_encounter_guild_name(conn, encounter_id, result)
            finally:
                conn.close()

        await run_sync(_set_guild)
        _log.info("Background guild backfill set encounter %s guild_name=%r", encounter_id, result)
        await _sync_rankings_for_encounter(encounter_id)  # the guild moved it to another fight
    except Exception as exc:
        _log.warning("Background guild backfill failed for encounter %s: %s", encounter_id, exc)


async def _resolve_and_update_snapshots(
    encounter_id: int, player_names: list[str], world: str | None, enc_title: str = ""
) -> None:
    """Background: do the full (Census-backed) snapshot resolution OFF the
    response path, then write the results onto the combatant rows. Never
    raises — best-effort enrichment."""
    try:
        snapshots = await _resolve_combatant_snapshots(player_names, world)
        if not snapshots:
            return
        await run_sync(_update_snapshots_sync, encounter_id, snapshots)
    except Exception as exc:
        _log.warning(
            "Background snapshot resolution failed for encounter %s (%s): %s",
            encounter_id,
            enc_title or "<title-unavailable>",
            exc,
        )


# Map raw ACT row dicts to our typed dataclasses. The handling mirrors
# `combatant_table.class` / `damagetype_table.combatant` /
# `attacktype_table.attacker` quirks observed against real ACT data — kept
# in the row coercion below because the plugin's JSON payload carries the
# same shape forward.


def _encounter_from_payload(p: IngestEncounter) -> Encounter | None:
    started = _to_ts(p.starttime)
    ended = _to_ts(p.endtime)
    if started is None or ended is None:
        return None
    # EQ2Parser up to v0.6.1 sends year 1 (.NET's empty date) as the end of
    # a fight in which no ally dealt damage: 1,780 such rows by 2026-10-22,
    # and attendance reconstruction crashed on one. A fight never ends
    # before it starts, so it ends where it started.
    if _to_unix(ended) < _to_unix(started):
        ended = started
    return Encounter(
        encid=p.encid,
        title=p.title or "",
        zone=_to_str_or_none(p.zone),
        started_at=started,
        ended_at=ended,
        duration_s=_to_int(p.duration),
        total_damage=_to_int(p.damage),
        encdps=_to_float(p.encdps),
        kills=_to_int(p.kills),
        deaths=_to_int(p.deaths),
        success_level=_to_int(p.success),
    )


def _combatants_from_payload(rows: list[IngestCombatant], encid: str) -> list[Combatant]:
    out: list[Combatant] = []
    for r in rows:
        name = str(r.name or "").strip()
        if not name:
            continue
        out.append(
            Combatant(
                encid=encid,
                name=name,
                ally=_to_bool_tf(r.ally),
                started_at=_to_ts(r.starttime),
                ended_at=_to_ts(r.endtime),
                duration_s=_to_int(r.duration),
                damage=_to_int(r.damage),
                damage_perc=_to_perc(r.damageperc),
                kills=_to_int(r.kills),
                healed=_to_int(r.healed),
                healed_perc=_to_perc(r.healedperc),
                crit_heals=_to_int(r.critheals),
                heals=_to_int(r.heals),
                cure_dispels=_to_int(r.curedispels),
                power_drain=_to_int(r.powerdrain),
                power_replenish=_to_int(r.powerreplenish),
                dps=_to_float(r.dps),
                encdps=_to_float(r.encdps),
                enchps=_to_float(r.enchps),
                hits=_to_int(r.hits),
                crit_hits=_to_int(r.crithits),
                blocked=_to_int(r.blocked),
                misses=_to_int(r.misses),
                swings=_to_int(r.swings),
                heals_taken=_to_int(r.healstaken),
                damage_taken=_to_int(r.damagetaken),
                deaths=_to_int(r.deaths),
                to_hit=_to_float(r.tohit),
                crit_dam_perc=_to_perc(r.critdamperc),
                crit_heal_perc=_to_perc(r.crithealperc),
                crit_types=_to_str_or_none(r.crittypes),
                threat_str=_to_str_or_none(r.threatstr),
                threat_delta=_to_int(r.threatdelta),
            )
        )
    return out


def _dps_or_encdps(dps_raw, encdps_raw) -> float:
    """Per-row DPS with an encdps fallback.

    ACT ships both `dps` (damage over the row's own active window) and
    `encdps`; EQ2Parser (≤0.3.4) ships only `encdps` — without the fallback
    its rows stored dps=0 and the site's per-attack DPS column rendered 0."""
    dps = _to_float(dps_raw)
    return dps if dps else _to_float(encdps_raw)


def _crit_perc_or_computed(critperc_raw, crit_hits_raw, hits_raw) -> float:
    """Crit% with a computed crithits/hits fallback for clients (EQ2Parser
    ≤0.3.4) that ship the counts but not ACT's pre-formatted percentage."""
    perc = _to_perc(critperc_raw)
    if perc:
        return perc
    hits, crits = _to_int(hits_raw), _to_int(crit_hits_raw)
    return round(100.0 * crits / hits, 1) if hits > 0 and crits > 0 else perc


def _damage_types_from_payload(rows: list[IngestDamageType], encid: str) -> list[DamageType]:
    out: list[DamageType] = []
    for r in rows:
        combatant = str(r.combatant or "").strip()
        damage_type = str(r.type or "").strip()
        if not combatant or not damage_type:
            continue
        out.append(
            DamageType(
                encid=encid,
                combatant_name=combatant,
                grouping_label=_to_str_or_none(r.grouping),
                damage_type=damage_type,
                started_at=_to_ts(r.starttime),
                ended_at=_to_ts(r.endtime),
                duration_s=_to_int(r.duration),
                damage=_to_int(r.damage),
                encdps=_to_float(r.encdps),
                char_dps=_to_float(r.chardps),
                dps=_dps_or_encdps(r.dps, r.encdps),
                average=_to_float(r.average),
                median=_to_int(r.median),
                min_hit=_to_int(r.minhit),
                max_hit=_to_int(r.maxhit),
                hits=_to_int(r.hits),
                crit_hits=_to_int(r.crithits),
                blocked=_to_int(r.blocked),
                misses=_to_int(r.misses),
                swings=_to_int(r.swings),
                to_hit=_to_float(r.tohit),
                average_delay=_to_float(r.averagedelay),
                crit_perc=_crit_perc_or_computed(r.critperc, r.crithits, r.hits),
                crit_types=_to_str_or_none(r.crittypes),
            )
        )
    return out


def _attack_types_from_payload(rows: list[IngestAttackType], encid: str) -> list[AttackType]:
    """ACT writes per-combatant rollups as type='All' across various
    swingtypes — strip those (same rule as the file-based reader)."""
    out: list[AttackType] = []
    for r in rows:
        attacker = str(r.attacker or "").strip()
        attack_name = str(r.type or "").strip()
        if not attacker or not attack_name or attack_name == "All":
            continue
        out.append(
            AttackType(
                encid=encid,
                combatant_name=attacker,
                victim=_to_str_or_none(r.victim),
                swing_type=_to_int(r.swingtype),
                attack_name=attack_name,
                started_at=_to_ts(r.starttime),
                ended_at=_to_ts(r.endtime),
                duration_s=_to_int(r.duration),
                damage=_to_int(r.damage),
                encdps=_to_float(r.encdps),
                char_dps=_to_float(r.chardps),
                dps=_dps_or_encdps(r.dps, r.encdps),
                average=_to_float(r.average),
                median=_to_int(r.median),
                min_hit=_to_int(r.minhit),
                max_hit=_to_int(r.maxhit),
                resist=_to_str_or_none(r.resist),
                hits=_to_int(r.hits),
                crit_hits=_to_int(r.crithits),
                blocked=_to_int(r.blocked),
                misses=_to_int(r.misses),
                swings=_to_int(r.swings),
                to_hit=_to_float(r.tohit),
                average_delay=_to_float(r.averagedelay),
                crit_perc=_crit_perc_or_computed(r.critperc, r.crithits, r.hits),
                crit_types=_to_str_or_none(r.crittypes),
            )
        )
    return out


class DuplicatePayloadRows(ValueError):
    """The payload carries two rows for one (combatant, type) key that
    disagree with each other. Raised from the executor thread by
    ``_ingest_payload_sync`` and turned into a 422 by the route: it is a
    client bug, and a 500 would invite blind retries."""

    def __init__(self, table: str, keys: list[tuple]) -> None:
        self.table = table
        self.keys = keys
        shown = ", ".join("/".join(str(k) for k in key) for key in keys[:5])
        more = f" (+{len(keys) - 5} more)" if len(keys) > 5 else ""
        super().__init__(f"{table} has conflicting duplicate rows for: {shown}{more}")


def _collapse_duplicate_rows(
    damage_types: list[DamageType], attack_types: list[AttackType]
) -> tuple[list[DamageType], list[AttackType]]:
    """Enforce the two per-encounter uniqueness rules BEFORE the insert:
    ``damage_types`` is unique on (combatant, damage_type) and
    ``attack_types`` on (combatant, swing_type, attack_name).

    Rows that repeat a key with identical content are collapsed to one — a
    client that sends the same rollup twice loses nothing. Rows that repeat
    a key with different numbers are a client bug we cannot resolve (which
    one is right?), so the whole upload is rejected via
    :class:`DuplicatePayloadRows` and the client gets a 422 naming the keys.
    """

    def collapse(rows, key_of, table):
        seen: dict[tuple, object] = {}
        conflicts: list[tuple] = []
        out = []
        for row in rows:
            key = key_of(row)
            prior = seen.get(key)
            if prior is None:
                seen[key] = row
                out.append(row)
            elif prior != row and key not in conflicts:
                conflicts.append(key)
        if conflicts:
            raise DuplicatePayloadRows(table, conflicts)
        return out

    dts = collapse(damage_types, lambda r: (r.combatant_name, r.damage_type), "damage_types")
    ats = collapse(attack_types, lambda r: (r.combatant_name, r.swing_type, r.attack_name), "attack_types")
    return dts, ats


class _EncidAlreadyClaimed(Exception):
    """The (world, act_encid) ingest_log row already exists — another upload
    or a purge tombstone holds it."""


def _check_idempotency_sync(
    conn: Any,
    encid: str,
    world: str,
) -> tuple[str, int | None, int, int, int] | None:
    """Return a terminal result tuple if this encid has already been ingested,
    or None if we should proceed with a fresh insert.

    'skipped' — already ingested; no-op return.
    None      — never ingested; caller should insert.

    Re-upload never un-hides a soft-deleted parse (that would let an uploader
    undo moderation by re-sending); restoring is an explicit admin action.
    A skip returns ``None`` for the id — echoing the existing id would make
    client-chosen encids an enumeration oracle.
    """
    if not parses_db.is_ingested(conn, encid, world):
        return None
    existing = parses_db.find_encounter_by_act_encid(conn, encid, world)
    if existing is None:
        # ingest_log tombstone: the encounter was purged by an admin. The
        # encid stays unuploadable until the tombstone expires.
        _log.warning("[parses-ingest] re-upload of purged encid skipped (world=%s)", world)
    elif existing.get("hidden_at") is not None:
        # Leave it hidden; surface the evasion attempt in the logs (the actor
        # is captured on the request via the request-context/audit trail).
        _log.warning(
            "[parses-ingest] re-upload of hidden encounter %s skipped — moderation preserved (world=%s)",
            existing.get("id"),
            world,
        )
    return ("skipped", None, 0, 0, 0)


def _detect_classes(
    combatants: list,
    attack_types: list,
    snapshots: dict[str, CombatantSnapshot] | None,
) -> dict[str, str]:
    """Each player's class voted from the abilities in this upload (lower-cased
    name to class; only the decided ones). Census reports one class per
    character and a character can play as another (personas), so the fight's
    own evidence wins and the snapshot's Census class is the fallback.

    Only player-shaped allies are considered, so a pet or a mob is never given
    a class. Never raises: a failure here must not lose the upload.
    """
    try:
        names = [
            c.name
            for c in combatants
            if c.ally
            and c.name
            and c.name != "Unknown"
            and " " not in c.name
            and _validate_character_name(c.name) is not None
            and not is_known_pet_name(c.name)
        ]
        if not names:
            return {}
        census = {k.lower(): v.cls for k, v in (snapshots or {}).items()}
        detected = class_detection.detect_classes(
            ((a.combatant_name, a.attack_name) for a in attack_types), names, census
        )
    except Exception as exc:
        _log.warning("[parses-class] class detection failed: %s", exc)
        return {}
    differ = sum(1 for name, cls in detected.items() if census.get(name) and census[name] != cls)
    if differ:
        _log.debug("[parses-class] %s of %s players differ from Census", differ, len(names))
    return detected


def _insert_encounter_rows_sync(
    conn: Any,
    enc: Encounter,
    *,
    combatants: list,
    damage_types: list,
    attack_types: list,
    snapshots: dict[str, CombatantSnapshot] | None,
    uploaded_by: str,
    guild_name: str | None,
    source_dsn: str,
    world: str,
    client_warnings: list[str] | None = None,
    uploader_verified: bool = True,
) -> tuple[int, int, int]:
    """Insert encounter + all sub-rows in a single transaction.
    Returns (encounter_id, n_damage_types, n_attack_types).

    ``client_warnings`` is the optional soft-signal list, and each client
    sends its own values. The ACT plugin (v0.1.15+) sends
    ``folder_hint_mismatch`` when ACT's per-encounter FolderHint doesn't
    match the detected logger_server. EQ2Parser sends log-provenance
    stamps on every upload: exactly one of ``log_writer_eq2`` (the EQ2
    process held the log) or ``log_writer_unverified`` (it did not, for
    example a backlog parse), plus a bare ``log_foreign_holder`` when some
    other process held it. The values are stored as sent, never
    interpreted here. When non-empty, the deduplicated + sanitised list is
    stored as a JSON-encoded string on the encounters row. Empty / None
    leaves the column NULL, which is the resting state for an ACT upload;
    an EQ2Parser upload normally carries a stamp.
    """
    ingested_at = int(time.time())
    # The (world, act_encid) ingest_log row is the insert lock: a concurrent
    # retry that lost the race (or a purge tombstone) ends here with
    # 'skipped' instead of a UNIQUE violation deep in the transaction.
    if not parses_db.claim_encid(conn, enc.encid, world, source_dsn=source_dsn, ingested_at=ingested_at):
        raise _EncidAlreadyClaimed(enc.encid)
    # One transaction: the statements below ride the connection's open
    # transaction and the explicit commit at the end closes it. On an
    # exception mid-way the caller's conn.close() returns the connection to
    # the pool, which rolls it back.
    encounter_id = parses_db.insert_encounter(
        conn,
        enc,
        source_dsn=source_dsn,
        ingested_at=ingested_at,
        uploaded_by=uploaded_by,
        guild_name=guild_name,
        world=world,
        uploader_verified=uploader_verified,
    )
    # Persist client_warnings as JSON on the new row. Sanitise
    # defensively: drop empty entries, truncate each at 64 chars
    # (matches the plugin's own MaxEntryLength), dedupe. List-length
    # is already capped at 32 by IngestRequest's Pydantic validator,
    # so a hostile payload doesn't reach us.
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in client_warnings or []:
        if not isinstance(raw, str):
            continue
        w = raw.strip()
        if not w:
            continue
        if len(w) > 64:
            w = w[:64]
        if w in seen:
            continue
        seen.add(w)
        cleaned.append(w)
    if cleaned:
        import json

        parses_db.set_encounter_client_warnings(conn, encounter_id, json.dumps(cleaned))
    detected = _detect_classes(combatants, attack_types, snapshots)
    name_to_id = parses_db.insert_combatants_bulk(conn, encounter_id, combatants, snapshots, detected)
    n_dt = parses_db.insert_damage_types_bulk(conn, name_to_id, damage_types)
    n_at = parses_db.insert_attack_types_bulk(conn, name_to_id, attack_types)
    parses_db.bind_ingest_log(conn, enc.encid, encounter_id, world)
    # Classify ally combatants (pet detection) now that the
    # cache-warm snapshot fast-path has populated cls for whatever was
    # already in character_cache. Any cls that fills in later via the
    # background snapshot resolution triggers a re-classify in
    # _update_snapshots_sync.
    rows = parses_db.get_combatants_for_encounter(conn, encounter_id)
    zone_category = _classify_zone(enc.zone)
    classification = classify_combatants(rows, zone_category)
    parses_db.update_combatant_is_player(conn, classification)
    # Inside the spell-exploit window every parse is permanently barred from
    # the rankings (stays in the list; never a fight's ranking primary).
    if spell_audit.in_incident_window(_to_unix(enc.started_at)):
        parses_db.bar_encounter_from_rankings(conn, encounter_id, reason=spell_audit.INCIDENT_REASON, now=ingested_at)
    # Group the upload with its mirrors now that its roster is classified.
    fights.attach_encounter(conn, encounter_id)
    conn.commit()
    return encounter_id, n_dt, n_at


def _ingest_payload_sync(
    payload: IngestRequest,
    uploaded_by: str,
    guild_name: str | None,
    source_dsn: str,
    snapshots: dict[str, CombatantSnapshot] | None = None,
    world: str = "Varsoon",
    uploader_verified: bool = True,
) -> tuple[str, int | None, int, int, int]:
    """Write the payload into the parses schema. Returns (status, encounter_id,
    n_combatants, n_damage_types, n_attack_types).

    status: 'inserted' on success, 'skipped' if the encid was already
    ingested for this world (including soft-deleted parses, which stay
    hidden) — the upload is idempotent on retries.

    ``world`` is the authoritative server name (on the HTTP path this is the
    allowlist-gated ``sanitized_server`` derived from logger_server) and is
    stored on the encounter row and in ingest_log so the same act_encid from
    two different servers are distinct.

    Dispatches to ``_check_idempotency_sync`` then ``_insert_encounter_rows_sync``."""
    enc = _encounter_from_payload(payload.encounter)
    if enc is None:
        raise HTTPException(status_code=400, detail="Encounter starttime/endtime unparseable")
    combatants = _combatants_from_payload(payload.combatants, enc.encid)
    if not combatants:
        raise HTTPException(status_code=400, detail="No combatants in payload")
    damage_types = _damage_types_from_payload(payload.damage_types, enc.encid)
    attack_types = _attack_types_from_payload(payload.attack_types, enc.encid)
    # Raises DuplicatePayloadRows (→ 422 in the route) rather than letting a
    # UNIQUE violation blow up mid-transaction as a 500.
    damage_types, attack_types = _collapse_duplicate_rows(damage_types, attack_types)

    conn = parses_db.init_db()
    try:
        terminal = _check_idempotency_sync(conn, enc.encid, world)
        if terminal is not None:
            return terminal
        try:
            encounter_id, n_dt, n_at = _insert_encounter_rows_sync(
                conn,
                enc,
                combatants=combatants,
                damage_types=damage_types,
                attack_types=attack_types,
                snapshots=snapshots,
                uploaded_by=uploaded_by,
                guild_name=guild_name,
                source_dsn=source_dsn,
                world=world,
                client_warnings=payload.client_warnings,
                uploader_verified=uploader_verified,
            )
        except _EncidAlreadyClaimed:
            # Lost the (world, act_encid) race to a concurrent retry, or hit
            # a purge tombstone — same outcome as the idempotency check.
            conn.rollback()
            return ("skipped", None, 0, 0, 0)
        return ("inserted", encounter_id, len(combatants), n_dt, n_at)
    finally:
        conn.close()


def _quarantine_encounter_sync(
    body: IngestRequest,
    enc: Encounter,
    *,
    world: str,
    reason: str,
    uploader: str,
    discord_id: str,
    discord_name: str,
) -> int:
    """Route an implausible-but-not-impossible upload to the tamper_reports
    audit table INSTEAD of `encounters`, so it never reaches a leaderboard but
    an admin can review it. Reuses the existing tamper-report row + admin UI —
    the reason is prefixed ``server_`` to distinguish server-detected
    quarantines from the plugin's client-side tamper heuristics."""
    conn = parses_db.init_db()
    try:
        report_id = parses_db.insert_tamper_report(
            conn,
            world=world,
            act_encid=body.encounter.encid,
            title=body.encounter.title or "",
            zone=body.encounter.zone,
            started_at=_to_unix(enc.started_at),
            ended_at=_to_unix(enc.ended_at),
            duration_s=enc.duration_s,
            total_damage=enc.total_damage,
            encdps=enc.encdps,
            reason=f"server_{reason}",
            reported_at=int(time.time()),
            uploader_logger_name=uploader,
            uploader_discord_id=discord_id,
            uploader_discord_name=discord_name,
            guild_name=None,
            payload_json=body.model_dump_json(),
        )
        conn.commit()
        return report_id
    finally:
        conn.close()


# Header name shipped by the plugin (v0.1.8+). MUST match
# PayloadSigner.SignatureHeaderName in the EQ2LexiconACTPlugin repo —
# changing one side without the other breaks HMAC validation.
PLUGIN_SIGNATURE_HEADER = "X-Lexicon-Signature"

# Response header on a refusal that is about THIS upload, not about the
# caller's credentials or account. EQ2Parser mirrors the name
# (LexiconUploadClient in the EQ2Parser repo); changing one side without the
# other silently loses the signal. The parser's upload queue pauses every
# upload on a 401, and on a 403 WITHOUT this header, until the user steps in
# (released parsers up to v0.5.7 pause on any 403). This header tells it the
# refusal is confined to the one upload, so the rest of the queue keeps going.
#
# The rule: send it, with a short lowercase machine code, only where a
# different upload from the same token could succeed (the log is from a
# server the site does not serve, the logging character is not claimed or
# has no guild). Never send it where the refusal applies to the account as a
# whole (token invalid or revoked, account not approved, a role gate):
# pausing is the right client behaviour there. Only 403s carry it today; a
# 400, 401, 413, 422 or 429 never does. It is additive: the status code and
# `detail` are unchanged, so the ACT plugin and released parsers see no
# difference. Codes in use: server-not-allowed (here), server-not-tracked,
# no-claim, no-guild (backend/server/api/attendance.py).
REJECT_HEADER = "X-Lexicon-Reject"

# EQ2Parser identifies itself only by User-Agent ("EQ2Parser/<version>").
# Matched as client_throttle matches: case-insensitive prefix.
_PARSER_USER_AGENT_PREFIX = "eq2parser/"


def _is_eq2parser(request: Request) -> bool:
    """True when the request comes from EQ2Parser rather than the ACT plugin.

    Used only to pick error text: the parser shows ``detail`` verbatim in its
    status line, and "update the ACT plugin" is wrong advice for someone who
    does not run it. It is not a security signal (a User-Agent is whatever
    the client says it is), and the header value is never echoed into a
    response or a log line."""
    user_agent = (request.headers.get("user-agent") or "").strip().lower()
    return user_agent.startswith(_PARSER_USER_AGENT_PREFIX)


def _missing_signature_detail(request: Request) -> str:
    if _is_eq2parser(request):
        return (
            f"This upload was not signed (no {PLUGIN_SIGNATURE_HEADER} header). Update EQ2Parser to the latest version."
        )
    return (
        f"{PLUGIN_SIGNATURE_HEADER} is required for plugin uploads. "
        "Update the EQ2 Lexicon ACT plugin to v0.1.8 or later: "
        "https://github.com/VortexUK/EQ2LexiconACTPlugin/releases/latest"
    )


def _missing_logger_server_detail(request: Request) -> str:
    if _is_eq2parser(request):
        # The parser reads the server from the log's parent folder, so the
        # field is empty when the log sits directly in the game's logs folder.
        return (
            "This upload has no server (logger_server is missing). EQ2Parser reads the "
            "server from the log file's folder: the log must be in the game's "
            "logs/<server>/ folder, not directly in logs."
        )
    return "logger_server is required. Please update the EQ2 Lexicon ACT plugin to v0.1.14 or later."


async def _validate_payload_signature(
    request: Request,
    user: TokenUser,
) -> None:
    """Token auth requires X-Lexicon-Signature = hex HMAC-SHA256(raw body, token).

      * token-auth + header missing  → 401 (force a client update; the text
        names the ACT plugin or EQ2Parser, see ``_missing_signature_detail``)
      * token-auth + header present  → must verify; mismatch is 401
      * session-auth + header present → 400 (confused client)
      * session-auth + header absent → allowed (browser uploads, if any)

    This stops in-flight tampering only; the token holder can sign anything.
    """
    sig_header = request.headers.get(PLUGIN_SIGNATURE_HEADER)

    # Session-cookie auth doesn't have a token-style HMAC key. Skip the
    # whole validation path for browsers, but reject explicitly if a
    # session client somehow sends the header (confused client > silent
    # accept).
    if user.get("auth_source") != "token":
        if sig_header:
            raise HTTPException(
                status_code=400,
                detail=f"{PLUGIN_SIGNATURE_HEADER} is only valid for token-authenticated requests.",
            )
        _log.debug("[parses-ingest] Session-auth upload (no HMAC validation) user_id=%s", user["id"])
        return

    # Token auth from here on — header is required.
    if not sig_header:
        _log.info(
            "[parses-ingest] Token upload missing HMAC header (likely outdated plugin): "
            "token_id=%s user_id=%s remote_ip=%s",
            user.get("token_id"),
            user["id"],
            client_ip(request),
        )
        raise HTTPException(status_code=401, detail=_missing_signature_detail(request))

    auth_header = request.headers.get("authorization") or ""
    if not auth_header.lower().startswith("bearer "):
        # Defensive — require_user_session_or_token already verified
        # bearer presence on the token path. If we reach here without
        # one, something has gone very wrong upstream.
        raise HTTPException(
            status_code=401,
            detail="Missing bearer token for signature validation.",
        )
    raw_token = auth_header[len("Bearer ") :].strip()

    # Request.body() is cached after FastAPI's body-injection consumes it
    # to build `body: IngestRequest`, so re-reading here is free.
    #
    # ASSUMPTION: no middleware between this handler and the body-injection
    # mutates or re-emits the body in a way that breaks the cache. Adding
    # such a middleware will silently break every plugin upload. The
    # regression test in tests/server/test_parses_ingest_hmac.py pins this
    # behaviour against a no-op body-reading middleware — if you add a
    # middleware that rewrites the body (gzip decode, JSON normaliser,
    # etc.), extend that test to cover the new middleware before shipping.
    body_bytes = await request.body()
    expected = hmac.new(
        raw_token.encode("utf-8"),
        body_bytes,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected, sig_header.strip().lower()):
        _log.warning(
            "[parses-ingest] HMAC signature mismatch: token_id=%s user_id=%s remote_ip=%s",
            user.get("token_id"),
            user["id"],
            client_ip(request),
        )
        raise HTTPException(
            status_code=401,
            detail=f"{PLUGIN_SIGNATURE_HEADER} does not match payload.",
        )


async def _client_flood_gate(request: Request) -> None:
    """Per-client-app flood protection (INGEST_CLIENT_LIMITS). A dependency
    rather than a line in the handler so it runs BEFORE body validation and
    auth — a runaway client is rejected before it costs a Pydantic parse or
    a token lookup, whatever it is sending. Keyed on the same hashed-token
    identity as the generic ``@limiter.limit`` so it never bleeds into
    another uploader's budget."""
    verdict = client_throttle.check(
        request.headers.get("user-agent"),
        upload_rate_key(request),
        remote_ip=client_ip(request),
    )
    if verdict.limited:
        raise HTTPException(
            status_code=429,
            detail=(
                f"{verdict.prefix} is over its upload budget ({verdict.limit}). "
                f"Retry after {verdict.retry_after} s. A rejected upload should not be retried unchanged."
            ),
            headers={"Retry-After": str(verdict.retry_after)},
        )


@router.post("/parses/ingest", response_model=IngestResponse, status_code=201)
@limiter.limit("60/minute", key_func=upload_rate_key)
async def ingest_parse(
    request: Request,
    body: IngestRequest,
    background: BackgroundTasks,
    _flood_gate: None = Depends(_client_flood_gate),
) -> IngestResponse:
    user = await require_user_session_or_token(request)
    await _validate_payload_signature(request, user)

    # logger_name (the plugin reads ActGlobals.charName) is the uploader
    # identifier on the encounter row; _uploader_claimed below binds it to
    # the token owner's approved claims.
    uploader = body.logger_name.strip()
    if not uploader:
        raise HTTPException(status_code=400, detail="logger_name must not be empty")
    # EQ2 character names are letters only, 1-15 chars. Reject
    # anything else — keeps malformed payloads out of Census API
    # URLs and parses rows, and blocks ":"-injection collisions in the
    # "name:world" cache keys.
    if _validate_character_name(uploader) is None:
        raise HTTPException(
            status_code=400,
            detail="logger_name must be 1-15 letters (the EQ2 character-name shape).",
        )

    # Server allowlist gate — strict: a payload without logger_server is a
    # misconfigured client to surface, not a request to silently fall back
    # to EQ2_WORLD. Three rejection cases, most-actionable first:
    #   1. logger_server missing/empty   → 400, "update your plugin" (the
    #      ACT plugin) or "the log is not in a server folder" (EQ2Parser)
    #   2. logger_server malformed shape → 400, "logger_server is bad"
    #   3. logger_server not in allow set → 403, with the allowed list
    raw_server = (body.logger_server or "").strip()
    if not raw_server:
        raise HTTPException(status_code=400, detail=_missing_logger_server_detail(request))
    sanitized_server = _sanitize_world(raw_server)
    if sanitized_server is None:
        raise HTTPException(
            status_code=400,
            detail=f"logger_server '{raw_server}' is malformed.",
        )
    # Case-insensitive membership check: compare lowercased server against a
    # pre-lowered frozenset so 'Wuoshi' and 'wuoshi' both pass.
    # sanitized_server retains its original casing for DB storage (tests
    # and Census lookups rely on "Wuoshi" not "wuoshi").
    if sanitized_server.lower() not in _ALLOWED_SERVERS_LOWER:
        # Sort the allowed list so the error message renders
        # deterministically — same display order as /auth/whoami.
        #
        # REJECT_HEADER: this refusal is about the upload (which server the
        # log came from), not the token. The same token uploads fine from a
        # character on an allowed server, so the parser must not pause its
        # whole queue on it.
        raise HTTPException(
            status_code=403,
            detail=(
                f"Server '{sanitized_server}' is not on the allowed list. "
                f"Allowed: {', '.join(sorted(_ALLOWED_SERVERS))}."
            ),
            headers={REJECT_HEADER: "server-not-allowed"},
        )

    # After the strict gate, sanitized_server is a guaranteed-valid,
    # allowlisted server name (original casing preserved) — and those ARE registry
    # worlds — so it is the authoritative `world` we persist this parse
    # under. The gate has already established a concrete world, so there is
    # no current_world() fallback to fall through to on this HTTP path.
    parse_world = sanitized_server

    # Skipped zones (INGEST_SKIP_ZONES): accepted and discarded before any
    # other work. "skipped" is the answer clients already treat as done, so
    # they neither retry the upload nor pause their queue.
    zone_key = (body.encounter.zone or "").strip().lower()
    if zone_key and zone_key in _INGEST_SKIP_ZONES:
        log_it, suppressed = _skip_zone_log.allow(zone_key, _SKIP_ZONE_LOG_EVERY_S)
        if log_it:
            _log.info(
                "[parses-ingest] upload from skipped zone discarded (zone=%s world=%s, +%d since last line)",
                body.encounter.zone,
                parse_world,
                suppressed,
            )
        return IngestResponse(
            status="skipped",
            encounter_id=None,
            act_encid=body.encounter.encid,
            combatants=0,
            damage_types=0,
            attack_types=0,
            guild_name=None,
        )

    # Plausibility gate — the server-side honesty floor. Runs BEFORE any
    # Census/DB work so an impossible or absurd payload is cheap to reject.
    #   REJECT     → 400 (physically impossible: negative values, bad
    #                timestamps, out-of-range percentages).
    #   QUARANTINE → routed to tamper_reports, kept off the leaderboard, and
    #                the caller gets a normal-looking 201 (no calibration
    #                feedback for a forger).
    typed_enc = _encounter_from_payload(body.encounter)
    if typed_enc is None:
        raise HTTPException(status_code=400, detail="Encounter starttime/endtime unparseable")
    typed_combatants = _combatants_from_payload(body.combatants, typed_enc.encid)
    verdict = plausibility.evaluate(typed_enc, typed_combatants, now=int(time.time()))
    if verdict.verdict is plausibility.Verdict.REJECT:
        _log.warning(
            "[parses-ingest] plausibility REJECT reason=%s user_id=%s world=%s encid=%s",
            verdict.reason,
            user["id"],
            parse_world,
            body.encounter.encid,
        )
        raise HTTPException(status_code=400, detail=f"Parse rejected as implausible: {verdict.reason}")
    if verdict.verdict is plausibility.Verdict.QUARANTINE:
        discord_id = str(user.get("id") or "")
        discord_name = str(user.get("discord_name") or user.get("username") or "")
        report_id = await run_sync(
            _quarantine_encounter_sync,
            body,
            typed_enc,
            world=parse_world,
            reason=verdict.reason,
            uploader=uploader,
            discord_id=discord_id,
            discord_name=discord_name,
        )
        audit_log(
            "parse_quarantined",
            actor=discord_id,
            report_id=report_id,
            reason=f"server_{verdict.reason}",
            logger=uploader,
            world=parse_world,
            encid=body.encounter.encid,
        )
        # Normal-looking 201 — the parse simply never reaches the board.
        return IngestResponse(
            status="quarantined",
            encounter_id=None,
            act_encid=body.encounter.encid,
            combatants=0,
            damage_types=0,
            attack_types=0,
            guild_name=None,
        )

    # Participants flagged by the spell audit. The upload is ALWAYS stored;
    # after the insert it is barred from the rankings and reported.
    flagged = await spell_audit.flagged_participants(
        parse_world, [str(r.name or "") for r in body.combatants if _to_bool_tf(r.ally)]
    )

    # Guild resolve — cache/census_store only (any age). The response path
    # never waits on Census (plugin HttpClient timeout is 20 s): a never-seen
    # uploader gets CENSUS_UNAVAILABLE here, the encounter commits with
    # guild_name=NULL, and the background backfill below does the live
    # lookup after the response is out.
    # The logger must be a character the uploading account has an approved
    # claim on for this world; otherwise the upload is kept for its uploader
    # but is never attributed to a guild (no backfill either) and never ranks.
    uploader_verified = await _uploader_claimed(str(user["id"]), uploader, parse_world)
    if uploader_verified:
        guild_result = await _resolve_uploader_guild_async(uploader, body.logger_server)
    else:
        guild_result = None
        _log.info(
            "[parses-ingest] unverified logger: user_id=%s logger=%s world=%s encid=%s",
            user["id"],
            scrub(uploader),
            parse_world,
            scrub(body.encounter.encid),
        )
    # CENSUS_UNAVAILABLE covers both "not in cache/store" and (via the
    # backfill's own retry) "Census down" — either way: commit NULL now,
    # backfill fills it in.
    census_error_on_guild = isinstance(guild_result, _CensusUnavailable)
    guild_name: str | None = None if census_error_on_guild else guild_result  # type: ignore[assignment]

    # Freeze each player ally's level/guild/class at ingest. Restricted to
    # player-like names (single-word ally, not the 'Unknown' rollup) so we
    # never burn Census calls on pets/NPCs that don't exist as characters.
    # Restrict to VALID EQ2 character-name shapes (letters, 1-15) — the
    # background resolver does one live Census call per never-seen name, so
    # fabricated names would be a Census-amplification lever (and could get
    # the shared service ID rate-limited). Cap the count too:
    # a real raid is well under _MAX_SNAPSHOT_NAMES, and names beyond it simply
    # keep NULL identity rather than each costing a Census round-trip.
    player_names: list[str] = []
    for r in body.combatants:
        if not _to_bool_tf(r.ally):
            continue
        name = str(r.name or "").strip()
        if not name or name == "Unknown" or " " in name:
            continue
        if _validate_character_name(name) is None:
            continue
        player_names.append(name)
        if len(player_names) >= _MAX_SNAPSHOT_NAMES:
            break
    # Cache-only on the response path — NEVER hit Census here, or a cold-cache
    # raid upload (up to N serial 30 s Census calls) would time the plugin out.
    # Whatever's already warm in character_cache is frozen now; the rest is
    # resolved by a background task that updates the combatant rows after the
    # response has already gone out.
    snapshots = _cached_snapshots(player_names, body.logger_server)

    try:
        status, encounter_id, n_c, n_dt, n_at = await run_sync(
            _ingest_payload_sync,
            body,
            uploader,
            guild_name,
            f"plugin:{user['id']}",  # source_dsn marks the auth path
            snapshots,
            parse_world,
            uploader_verified,
        )
    except (DuplicatePayloadRows, psycopg.errors.UniqueViolation) as exc:
        # A payload that breaks a uniqueness rule is the CLIENT's bug: say
        # so with a 422 (a 500 reads as "server broke, retry"). Log enough to
        # name the client without dumping a traceback per attempt.
        _log.warning(
            "[parses-ingest] rejected malformed payload (%s) user_id=%s token_id=%s logger=%s encid=%s ua=%r remote_ip=%s",
            exc,
            user["id"],
            user.get("token_id"),
            scrub(uploader),
            scrub(body.encounter.encid),
            (request.headers.get("user-agent") or "")[:80],
            client_ip(request),
        )
        raise HTTPException(
            status_code=422,
            detail=(
                f"Payload violates a uniqueness rule and was not stored: {exc}. "
                "Fix the exporter rather than retrying the same upload."
            ),
        ) from exc

    # Follow-up work runs for a freshly stored upload only. A skipped one
    # already has its snapshots, and an empty name list has nothing to do.
    #
    # "revived" in the four checks below: NOTHING PRODUCES IT TODAY.
    # _ingest_payload_sync returns only "inserted" or "skipped" (both of its
    # exits through _check_idempotency_sync and _EncidAlreadyClaimed are
    # "skipped"), and "quarantined" is returned further up without reaching
    # here. It is what a re-upload of a soft-deleted parse used to return
    # when re-uploading un-hid it; that behaviour was removed on purpose
    # (docs/architecture/parse-ingest.md, Idempotency: a re-upload never
    # un-hides). The branches were left in place, and the only thing that
    # exercises them is tests/server/test_parses_ingest.py, through a mocked
    # _ingest_payload_sync. Treat them as an unused hook: a new producer
    # must return a non-None encounter_id with the status, or these checks
    # skip it.
    if flagged and status in ("inserted", "revived") and encounter_id is not None:
        await run_sync(spell_audit.bar_uploaded_parse_sync, parse_world, encounter_id, flagged)
        audit_log(
            "parse_ranking_barred",
            actor=str(user.get("id") or ""),
            encounter_id=encounter_id,
            world=parse_world,
            flagged=",".join(flagged),
        )
    if status in ("inserted", "revived") and encounter_id is not None:
        # The fight's rankings entry, without a full rebuild.
        background.add_task(_sync_rankings_for_encounter, encounter_id)
    if status in ("inserted", "revived") and encounter_id is not None and player_names:
        background.add_task(
            _resolve_and_update_snapshots,
            encounter_id,
            player_names,
            body.logger_server,
            body.encounter.title or "",
        )

    # If Census was transiently down during guild resolution, schedule a
    # background retry so the guild_name is back-filled once Census recovers.
    if census_error_on_guild and status in ("inserted", "revived") and encounter_id is not None:
        background.add_task(_backfill_encounter_guild, encounter_id, uploader, body.logger_server)

    return IngestResponse(
        status=status,
        encounter_id=encounter_id,
        act_encid=body.encounter.encid,
        combatants=n_c,
        damage_types=n_dt,
        attack_types=n_at,
        guild_name=guild_name,
    )
