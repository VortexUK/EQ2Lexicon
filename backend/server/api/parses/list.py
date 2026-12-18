"""GET /parses + GET /parses/{id} — paginated list + detail of recent encounters.

Helpers used ONLY by the read paths live here; helpers shared with ingest
live in ingest.py.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from types import MappingProxyType
from typing import Any, Literal

import psycopg
from fastapi import HTTPException, Request

from backend.server import db as users_db
from backend.server.api.parses import router  # the package-level router
from backend.server.api.parses.models import (
    AttackSummary,
    CombatantSummary,
    CureSummary,
    DamageTypeBreakdown,
    HealSummary,
    ParseDetailResponse,
    ParseEncounterSummary,
    ParsePermissions,
    ParsesListResponse,
    ParseUploadSummary,
    ThreatSummary,
)
from backend.server.auth_deps import (
    is_admin as _is_admin,
)
from backend.server.auth_deps import (
    require_user_session as _require_user,
)
from backend.server.cache import TTLCache
from backend.server.constants import (
    PARSE_INNER_CAP_FLOOR,
    PARSE_INNER_CAP_MULTIPLIER,
    PARSE_LIST_MAX_LIMIT,
    PARSE_MIRROR_WINDOW_S,
)
from backend.server.core.executor import run_sync
from backend.server.limiter import limiter
from backend.server.metrics import PARSE_DETAIL_VIEWS, parse_age_bucket
from backend.server.parses.db import store as parses_db
from backend.server.parses.pet_detection import classify_combatants
from backend.server.server_context import current_world
from backend.sql_loader import load_sql

_SQL = load_sql(__file__)

_log = logging.getLogger(__name__)


def _uploader_discord_id(source_dsn: str | None) -> str | None:
    """At ingest, plugin uploads stamp source_dsn as 'plugin:<discord_id>'.
    Returns the discord ID for plugin-uploaded rows, None for local ingests
    or malformed values."""
    if not source_dsn or not source_dsn.startswith("plugin:"):
        return None
    return source_dsn[len("plugin:") :] or None


# Encounter "size" buckets — mapped to a (min_players, max_players) range
# inclusive on both ends. Used to filter the list endpoint via ?size=...
SIZE_BUCKETS: Mapping[str, tuple[int, int]] = MappingProxyType(
    {
        "individual": (1, 1),
        "group": (2, 6),
        "raid12": (7, 12),
        "raid24": (13, 24),
    }
)

# Player count: ally combatants flagged is_player=1 by the pet-detection
# pipeline (see parses/pet_detection.py). Unclassified rows (is_player
# NULL) count as 0, which is fine because the lazy backfill
# (_ensure_classified) runs BEFORE the SQL filter in every read path.
# Shared by the encounter-listing query (below) and rankings.py's
# leaderboard loader — one source of truth.
_PLAYER_COUNT_SQL = _SQL["player_count_subquery"]
_TOP_N_ALLY_SQL = _SQL["top_n_ally_names"]
_ALL_ALLY_SQL = _SQL["all_ally_names"]


def _ensure_classified(conn: Any, encounter_id: int, zone: str | None) -> bool:
    """Classify this encounter's combatants if any has ``is_player IS NULL``.

    Every read path (list, detail, rankings load) calls this before any
    ``WHERE is_player = 1`` query, or unclassified encounters would report
    player_count=0. One indexed lookup when already classified.

    Returns True iff backfill actually ran (so callers can decide
    whether to re-query player_count for the same response)."""
    needs = conn.execute(_SQL["has_unclassified_combatants"], (encounter_id,)).fetchone()
    if not needs:
        return False
    return _classify_now(conn, encounter_id, zone)


def encounters_needing_classification(conn: Any, encounter_ids: list[int]) -> set[int]:
    """Batched probe: which of these encounters still have unclassified
    ally rows? ONE ``= ANY`` query instead of one probe per encounter —
    per-encounter probes dominate the rankings rebuild at backlog scale."""
    if not encounter_ids:
        return set()
    rows = conn.execute(
        _SQL["encounters_with_unclassified_combatants"],
        (list(encounter_ids),),
    ).fetchall()
    return {r["encounter_id"] for r in rows}


def _classify_now(conn: Any, encounter_id: int, zone: str | None) -> bool:
    """The classify-and-persist half of _ensure_classified, probe already
    done — callers using the BATCHED probe skip the per-encounter one."""
    rows = parses_db.get_combatants_for_encounter(conn, encounter_id)
    zone_category = _classify_zone(zone)
    classification = classify_combatants(rows, zone_category)
    try:
        parses_db.update_combatant_is_player(conn, classification)
        conn.commit()
    except psycopg.Error as exc:
        # Backfill is best-effort maintenance riding a READ path — a write
        # collision with concurrent ingest (deadlock/serialization failure)
        # must degrade to "try again next read", never take the
        # rankings/parses response down with it.
        _log.warning("[parses-list] lazy classify skipped for encounter %s: %s", encounter_id, exc)
        conn.rollback()
        return False
    return True


# Rosters prefetched by _group_into_fights for the encounters it is grouping:
# {encounter_id: [names in encDPS DESC, name ASC order]}. The two helpers
# below serve from it when set, so a grouping pass costs one statement
# instead of four per compared pair; direct callers (and tests) still get
# the per-encounter queries.
_roster_prefetch: ContextVar[dict[int, list[str]] | None] = ContextVar("roster_prefetch", default=None)


def _ally_rosters(conn: Any, encounter_ids: list[int]) -> dict[int, list[str]]:
    """Every encounter's ordered player roster in one ``= ANY`` statement."""
    out: dict[int, list[str]] = {eid: [] for eid in encounter_ids}
    if not encounter_ids:
        return out
    for row in conn.execute(_SQL["ally_rosters_bulk"], (list(encounter_ids),)):
        out.setdefault(row["encounter_id"], []).append(row["name"])
    return out


def _top_n_ally_names(conn: Any, encounter_id: int, n: int) -> set[str]:
    """Return the top-N player names in this encounter by encDPS descending.

    Tiebreaker on name ASC so two combatants with identical encDPS pick the
    same N — important because the merger uses ``set ==`` semantics on these
    lists and a flapping last slot would break determinism.

    Returns ``min(n, available)`` names if the encounter has fewer qualifying
    allies than ``n``. Empty set when there are no qualifying allies at all
    (e.g. an empty-ally parse) — that case still merges trivially under the
    mutual-containment rule (``set() ⊆ X`` is always true)."""
    pre = _roster_prefetch.get()
    if pre is not None and encounter_id in pre:
        return set(pre[encounter_id][:n])
    return {row["name"] for row in conn.execute(_TOP_N_ALLY_SQL, (encounter_id, n))}


def _all_ally_names(conn: Any, encounter_id: int) -> set[str]:
    """Every qualifying player name in the encounter. Pairs with
    ``_top_n_ally_names`` to evaluate the merger's mutual-containment rule
    (``top_N(A) ⊆ allies(B)`` and vice versa)."""
    pre = _roster_prefetch.get()
    if pre is not None and encounter_id in pre:
        return set(pre[encounter_id])
    return {row["name"] for row in conn.execute(_ALL_ALLY_SQL, (encounter_id,))}


# ── Zone classifier ──────────────────────────────────────────────────────
# Raid / Dungeon / Other bucketing, derived from the rankings page's curated
# zone trees so the classifier and the rankings dropdowns stay in lockstep.
# rankings.py imports this module, so the wrappers below import it lazily.


def _cached_zones_data() -> tuple[dict, list[dict], list[dict], set[str]]:
    """Thin local wrapper around rankings._cached_zones_data.

    Indirects through a local import to avoid the load-time circular
    dependency (rankings → parses.list → rankings). Tests patch THIS name
    in this module's namespace to inject fake zone trees."""
    from backend.server.api.rankings import _cached_zones_data as _real  # noqa: PLC0415

    return _real()


def _zone_canonical_map() -> dict[str, str]:
    """Thin local wrapper around rankings._zone_canonical_map — same
    cycle-breaking indirection (and test seam) as _cached_zones_data.
    One cached map instead of a per-miss ``zones_db.find_by_name`` round
    trip: the cleanup sweep and list classification call _classify_zone
    per encounter."""
    from backend.server.api.rankings import _zone_canonical_map as _real  # noqa: PLC0415

    return _real()


_LEADERBOARD_MAP: dict[str, Literal["raid", "dungeon"]] | None = None


def _classifier_cache_clear() -> None:
    """Reset the lazily-built classifier map. Called from
    rankings.invalidate_zones_cache, so every curator edit that invalidates
    the rankings cache invalidates this one too."""
    global _LEADERBOARD_MAP
    _LEADERBOARD_MAP = None


def _build_leaderboard_map() -> dict[str, Literal["raid", "dungeon"]]:
    """Materialise {zone_name_lower: category} from the cached zone trees.

    Dungeons win (arbitrarily) if a curator ever tags a zone as both a raid
    and a dungeon type."""
    _, raid_tree, dungeon_tree, _ = _cached_zones_data()
    out: dict[str, Literal["raid", "dungeon"]] = {entry["zone"].lower(): "raid" for entry in raid_tree}
    for entry in dungeon_tree:
        out[entry["zone"].lower()] = "dungeon"
    return out


def _classify_zone(zone: str | None) -> Literal["raid", "dungeon", "other"]:
    """Bucket the parse's zone for the Guild → (Raid / Dungeon / Other)
    hierarchy.

    Lookup order:
      1. Empty / None / '(unknown zone)' → 'other'.
      2. Lowercase exact match in the cached leaderboard map.
      3. Alias resolution via ``zones_db.find_by_name`` → retry exact
         match on the canonical name.
      4. Fall through → 'other'.
    """
    if not zone or zone == "(unknown zone)":
        return "other"
    global _LEADERBOARD_MAP
    if _LEADERBOARD_MAP is None:
        _LEADERBOARD_MAP = _build_leaderboard_map()
    hit = _LEADERBOARD_MAP.get(zone.lower())
    if hit is not None:
        return hit
    canonical = _zone_canonical_map().get(zone.lower())
    if canonical:
        hit = _LEADERBOARD_MAP.get(canonical.lower())
        if hit is not None:
            return hit
    return "other"


def _list_encounters_sync(
    inner_cap: int,
    zone: str | None,
    size: str | None,
    world: str = "Varsoon",
    search: str | None = None,
    before: int | None = None,
) -> list[dict]:
    """Return matching encounter rows most-recent-first, capped at
    ``inner_cap`` raw uploads (not fights). Mirror grouping happens after
    this call — inner_cap must be generous enough to cover the requested
    fight limit × the worst-case mirror count per fight.

    ``world`` scopes results to the active server so a Varsoon viewer only
    sees Varsoon parses. ``before`` is the pagination cursor: only rows
    strictly older than that unix timestamp."""
    # Soft-deleted parses are hidden from the list (but still feed rankings).
    # Note: the WHERE clause operates on the derived table's columns (no
    # `e.` prefix — the subquery is aliased `sub` in the .sql block).
    where_clauses: list[str] = ["hidden_at IS NULL", "world = %s"]
    params: list = [world]
    if before is not None:
        where_clauses.append("started_at < %s")
        params.append(before)
    if zone:
        where_clauses.append("zone = %s")
        params.append(zone)
    if size and size in SIZE_BUCKETS:
        lo, hi = SIZE_BUCKETS[size]
        where_clauses.append("player_count BETWEEN %s AND %s")
        params.extend([lo, hi])
    if search and search.strip():
        # Free-text filter over the user-visible fields, mirroring the admin
        # search (db.list_encounters_for_admin). Applied BEFORE mirror-grouping
        # so a whole fight matches when any of its uploads does.
        like = f"%{search.strip().lower()}%"
        where_clauses.append(
            "(LOWER(title) LIKE %s OR LOWER(COALESCE(zone, '')) LIKE %s "
            "OR LOWER(COALESCE(uploaded_by, '')) LIKE %s OR LOWER(COALESCE(guild_name, '')) LIKE %s)"
        )
        params.extend([like, like, like, like])
    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    list_sql = _SQL["list_encounters_recent"].format(where_sql=where_sql, player_count_sql=_PLAYER_COUNT_SQL)

    conn = parses_db.init_db()
    try:
        return [dict(r) for r in conn.execute(list_sql, [*params, inner_cap]).fetchall()]
    finally:
        conn.close()


def _group_into_fights(encounters: list[dict], conn: Any) -> list[dict]:
    """Mirror-group ``encounters`` (see :func:`_group_into_fights_prefetched`)
    with every candidate's player roster fetched in ONE statement up front."""
    if not encounters:
        return []
    token = _roster_prefetch.set(_ally_rosters(conn, [e["id"] for e in encounters]))
    try:
        return _group_into_fights_prefetched(encounters, conn)
    finally:
        _roster_prefetch.reset(token)


def _group_into_fights_prefetched(encounters: list[dict], conn: Any) -> list[dict]:
    """Greedy mirror-grouping. Two uploads are the same fight when ALL of:
      - they come from *different* uploaders,
      - their guild + title match,
      - any pair of start times falls within ``PARSE_MIRROR_WINDOW_S``, AND
      - their top-N ally encDPS lists mutually contain each other
        (each side's top-N appears somewhere in the other side's full
        ally list). N = 3 if either upload is in the raid bucket
        (``player_count >= 7``), else 2.

    Same-uploader uploads are never merged — one raider can't mirror their
    own fight, so two of their uploads are two real fights. The canonical
    upload (carried as the top-level fields on the returned dict) is the
    longest-duration upload in the group — the raider whose ACT captured
    the most fight time. Each returned dict is the canonical row plus
    ``uploads`` (every member, canonical included). The caller owns
    ``conn``."""
    if not encounters:
        return []
    # Sort by started_at ASC so we attach in chronological order — late
    # stragglers reach the group whose existing members include their
    # closest neighbour.
    sorted_encs = sorted(encounters, key=lambda e: e["started_at"])
    groups: list[dict] = []
    # A group can only ever merge encounters sharing (title, guild), so
    # scan candidates per-bucket instead of the whole group list — a flat
    # scan is quadratic over the entire history.
    buckets: dict[tuple, list[dict]] = {}
    for e in sorted_encs:
        attached = False
        for g in buckets.get((e["title"], e.get("guild_name")), ()):
            # A mirror is the SAME fight captured by a DIFFERENT raider. Two
            # uploads from the same uploader are always distinct fights (a
            # same-encid re-upload is deduped at ingest), so never merge
            # them — even if title/guild/start-time all line up (e.g. the
            # same boss pulled twice within the window).
            if any((u.get("uploaded_by") or "local") == (e.get("uploaded_by") or "local") for u in g["uploads"]):
                continue
            # Compare against every member so a late straggler still attaches
            # even if the first uploader's start time drifted out of window.
            if not any(abs(u["started_at"] - e["started_at"]) <= PARSE_MIRROR_WINDOW_S for u in g["uploads"]):
                continue
            # Top-N mutual containment: each upload's top-N ally encDPS
            # combatants must appear *somewhere* in the other upload's
            # ally list. Prevents two different groups doing the same
            # boss within 60s of each other from merging into one fight
            # when they share guild + title but have entirely different
            # rosters.
            #
            # Compared against the CANONICAL upload only, so membership is
            # transitive through the canonical (which can change as longer
            # uploads join), not member-to-member.
            # Missing player_count defaults to 0 → N=2 (the more permissive
            # gate); the list query always projects it.
            n = 3 if max(g.get("player_count", 0), e.get("player_count", 0)) >= 7 else 2
            top_e = _top_n_ally_names(conn, e["id"], n)
            all_e = _all_ally_names(conn, e["id"])
            top_g = _top_n_ally_names(conn, g["id"], n)
            all_g = _all_ally_names(conn, g["id"])
            if not (top_e.issubset(all_g) and top_g.issubset(all_e)):
                continue
            g["uploads"].append(e)
            # Promote to canonical if this upload captured a longer fight.
            if e["duration_s"] > g["duration_s"]:
                kept_uploads = g["uploads"]
                g.clear()
                g.update(e)
                g["uploads"] = kept_uploads
            attached = True
            break
        if not attached:
            new_group = dict(e)
            new_group["uploads"] = [e]
            groups.append(new_group)
            # Same dict reference in both — canonical promotion mutates in
            # place, and its title/guild never change (the merge gate).
            buckets.setdefault((e["title"], e.get("guild_name")), []).append(new_group)

    # Render order: most-recent fight first.
    groups.sort(key=lambda g: g["started_at"], reverse=True)
    return groups


def _encounter_detail_sync(encounter_id: int, top_attacks_per_combatant: int, world: str = "Varsoon") -> dict | None:
    """Return the encounter + its combatants + top attacks per combatant.

    ``world`` is used to scope the lookup so a viewer on one server can't
    read another server's encounter by guessing its integer id."""
    conn = parses_db.init_db()
    try:
        enc_row = conn.execute(_SQL["select_encounter_by_id_and_world"], (encounter_id, world)).fetchone()
        if enc_row is None:
            return None
        enc = dict(enc_row)
        # Lazy backfill: is_player drives the frontend Allies/Pets split.
        _ensure_classified(conn, enc["id"], enc.get("zone"))

        combatants = parses_db.get_combatants_for_encounter(conn, enc["id"])
        # ACT's per-skill DPS divides by the SKILL's own active window
        # (first hit → last hit), so an ability used for half the fight
        # reads at double its real contribution.
        # Serve every per-ability rate over the FIGHT duration instead,
        # matching the row-level encDPS semantics. Stored columns are
        # untouched — this is presentation math.
        dur = enc.get("duration_s") or 0
        # Four bulk statements for the whole encounter, not five per combatant.
        breakdowns = parses_db.get_detail_breakdowns_bulk(
            conn, [c["id"] for c in combatants], limit=top_attacks_per_combatant
        )
        for c in combatants:
            c["top_attacks"] = breakdowns["top_attacks"].get(c["id"], [])
            c["top_heals"] = breakdowns["top_heals"].get(c["id"], [])
            c["top_cures"] = breakdowns["top_cures"].get(c["id"], [])
            c["top_threats"] = breakdowns["top_threats"].get(c["id"], [])
            c["damage_types"] = breakdowns["damage_types"].get(c["id"], [])
            c["ally"] = bool(c["ally"])
            c["is_player"] = bool(c.get("is_player"))
            if dur > 0:
                for a in c["top_attacks"]:
                    a["dps"] = (a["damage"] or 0) / dur
                for h in c["top_heals"]:
                    h["dps"] = (h["damage"] or 0) / dur  # `damage` = amount healed for swing_type=3
                for d in c["damage_types"]:
                    d["dps"] = (d["damage"] or 0) / dur
        enc["combatants"] = combatants
        return enc
    finally:
        conn.close()


async def _compute_permissions(
    request: Request,
    encounters: list[dict],
) -> dict[int, ParsePermissions]:
    """Return {encounter_id: ParsePermissions} for the rendered list. Admin
    short-circuits all-true; otherwise we run one cached officer check per
    unique guild that appears in the result set, then combine with the
    uploader match."""
    user = request.session.get("user")
    if not user:
        return {e["id"]: ParsePermissions() for e in encounters}

    if _is_admin(user):
        return {e["id"]: ParsePermissions(can_delete=True) for e in encounters}

    # CACHE-ONLY officer resolution — the list is a hot read path and must
    # never await a Census roster fetch (a cold guild cache would hold the
    # request for a minute or more). On a cold cache
    # the officer delete buttons simply don't render for this load (a
    # background warm is kicked inside _roster_rank_map_cached); explicit
    # DELETE actions still authorise against the full fetch in delete.py.
    # Local imports dodge the circular dependency through api.guild.
    from backend.server.api.guild import _roster_rank_map_cached, officer_rank_ids  # noqa: PLC0415
    from backend.server.db import get_active_claims  # noqa: PLC0415

    user_id = user["id"]
    # Filter→str-cast keeps pyright happy: `e.get("guild_name")` is `Any | None`
    # and a comprehension `if` doesn't narrow the type through the set→list.
    guild_list: list[str] = sorted({str(e["guild_name"]) for e in encounters if e.get("guild_name")})
    claims_data = await get_active_claims(user_id, world=current_world())
    approved = {c["character_name"].lower() for c in claims_data["approved"]}
    officer_of: set[str] = set()
    if approved and guild_list:
        rank_maps = await asyncio.gather(*(_roster_rank_map_cached(g) for g in guild_list))
        rank_sets = await asyncio.gather(*(officer_rank_ids(g) for g in guild_list))
        for g, rank_map, ranks in zip(guild_list, rank_maps, rank_sets, strict=True):
            if rank_map and any(rank_map.get(n) in ranks for n in approved):
                officer_of.add(g)
    if officer_of:
        # A guild leader can switch officer deletes off (guild_settings).
        # Only officers pay this read — one IN-query over their guilds, no
        # Census, so the hot-path discipline above holds.
        from backend.server.db.guild_settings import store as guild_settings_db  # noqa: PLC0415

        flags = await guild_settings_db.officers_can_delete_parses(current_world(), sorted(officer_of))
        officer_of = {g for g in officer_of if flags.get(g, True)}

    out: dict[int, ParsePermissions] = {}
    for e in encounters:
        gname = e.get("guild_name")
        is_uploader = _uploader_discord_id(e.get("source_dsn")) == user_id
        out[e["id"]] = ParsePermissions(
            can_delete=is_uploader or (gname in officer_of),
        )
    return out


# /parses list SWR cache: a cold build pays the 15k-row scan + mirror
# grouping (seconds). Same treatment as the rankings kills
# dataset: 120s freshness, 6h stale amnesty (stale pages serve instantly with
# a background rebuild), single-flight so concurrent cold hits share ONE
# build, and a startup prewarm of each world's default view. Keys carry the
# full filter tuple; maxsize bounds searchers' one-off keys. Each rebuild
# reads about 15k encounters and 60k roster rows from Postgres (several MB of
# Supabase egress), which is why the freshness went from 60s to 120s on
# 2026-10-12: do not shorten it without narrowing what a rebuild reads.
#
# Two caches, because one dataset is about 30 MB resident. _LIST_CACHE holds
# each world's DEFAULT view (no filter, first page): the page every visitor
# lands on, prewarmed, stale for up to 6h. Every other view (a zone, a size,
# a search, or a later page, whose key carries its `before` cursor) goes to
# _LIST_FILTERED_CACHE: a handful of entries that live ten minutes. Until
# 2026-10-13 they shared one cache of 32 entries kept 6h and never swept, so
# paging back through old parses could leave about 1 GB behind. The cost is
# that a filtered view nobody has opened for ten minutes builds inline (a
# few seconds) instead of showing a stale page; a rebuild was due on that
# request either way, so this adds no database reads.
_LIST_CACHE = TTLCache(ttl=120, max_age=6 * 3600, name="parses-list", maxsize=8)
_LIST_FILTERED_CACHE = TTLCache(ttl=120, max_age=600, name="parses-list-filtered", maxsize=6)
_list_build_tasks: dict[str, asyncio.Task] = {}


def _list_cache_for(zone: str | None, size: str | None, search: str | None, before: int | None) -> TTLCache:
    """The cache a view's dataset belongs in: see the comment above."""
    return _LIST_FILTERED_CACHE if (zone or size or search or before) else _LIST_CACHE


def sweep_parses_list_caches() -> None:
    """Drop entries past their max_age. Run by app.py's cache sweep loop:
    without it an entry nobody asks for again is never looked at, so it is
    never evicted."""
    _LIST_CACHE.sweep()
    _LIST_FILTERED_CACHE.sweep()


def _build_list_dataset(
    inner_cap: int,
    zone: str | None,
    size: str | None,
    world: str,
    search: str | None,
    before: int | None,
) -> tuple[list[dict], list[dict], int]:
    """SYNC (executor): the inner-list SQL, lazy classification
    backfill, then mirror-grouping. Returns (rows, fights, total_fights).

    ``_list_encounters_sync`` opens its own connection for the row SELECT;
    the grouper gets a second one for its per-pair top-N lookups — keeping
    the scopes independent preserves the unit-test seams (a test may mock
    either half alone)."""
    rows = _list_encounters_sync(inner_cap, zone, size, world, search, before)
    if not rows:
        return rows, [], 0
    conn = parses_db.init_db()
    try:
        # Lazy backfill: classify is_player=NULL combatants before the merger
        # so its top-N gate sees the right flags, and refresh player_count on
        # the same request. ONE batched probe finds the needy set (a per-row
        # probe would be most of the statements and almost always empty).
        needy = encounters_needing_classification(conn, [r["id"] for r in rows])
        for r in rows:
            if r["id"] in needy and _classify_now(conn, r["id"], r.get("zone")):
                refreshed = conn.execute(
                    "SELECT COUNT(*) AS n FROM combatants WHERE encounter_id = %s AND is_player = 1",
                    (r["id"],),
                ).fetchone()
                r["player_count"] = int(refreshed["n"])
        fights = _group_into_fights(rows, conn)
    finally:
        conn.close()
    return rows, fights, len(fights)


def _list_build_task(key: str, builder: Callable[[], tuple], cache: TTLCache | None = None) -> asyncio.Task:
    """Single-flight: one shared build per cache key."""
    target = cache if cache is not None else _LIST_CACHE
    task = _list_build_tasks.get(key)
    if task is None or task.done():

        async def _build() -> tuple:
            try:
                result = await run_sync(builder)
                target.set(key, result)
                return result
            finally:
                _list_build_tasks.pop(key, None)

        task = asyncio.create_task(_build(), name=f"parses-list-build:{key}")
        _list_build_tasks[key] = task
    return task


async def _list_swr(
    key: str, builder: Callable[[], tuple], cache: TTLCache | None = None
) -> tuple[list[dict], list[dict], int]:
    """Serve cached (stale included, with a background rebuild); only a
    truly cold key builds inline — shielded so a navigation-aborted request
    can't cancel the build under the other waiters."""
    target = cache if cache is not None else _LIST_CACHE
    cached, is_stale = target.get_stale(key)
    if cached is not None:
        if is_stale:
            _list_build_task(key, builder, target)
        return cached
    return await asyncio.shield(_list_build_task(key, builder, target))


# The dataset is always built at the maximum fight cap and sliced per request,
# so `limit` is not part of the key: every page size shares one build.
_LIST_INNER_CAP = max(PARSE_LIST_MAX_LIMIT * PARSE_INNER_CAP_MULTIPLIER, PARSE_INNER_CAP_FLOOR)


def _list_cache_key(world: str, zone: str | None, size: str | None, search: str | None, before: int | None) -> str:
    return f"{world}|{zone or ''}|{size or ''}|{search or ''}|{before or ''}"


def invalidate_parses_list_cache() -> None:
    """Drop every cached /parses page — call after any mutation that
    changes what the list shows (delete/hide/purge). Uploads are NOT a
    trigger: raid nights arrive in bursts and the 120s ttl already bounds
    their visibility lag."""
    _LIST_CACHE.clear()
    _LIST_FILTERED_CACHE.clear()


async def prewarm_parses_list() -> None:
    """Startup lifespan task: build every registered world's DEFAULT list
    view (the exact key the parses page requests) so the first visitor
    after a deploy never pays the cold scan."""
    from backend.server.db.servers import store as servers_db  # noqa: PLC0415 — local: avoid import cycle

    try:
        worlds = [row["world"] for row in await asyncio.to_thread(servers_db.list_servers_sync)]
    except Exception as exc:
        _log.warning("[parses] list prewarm skipped — registry unavailable: %s", exc)
        return
    for world in worlds:
        key = _list_cache_key(world, None, None, None, None)
        builder = functools.partial(_build_list_dataset, _LIST_INNER_CAP, None, None, world, None, None)
        try:
            await _list_build_task(key, builder)
        except Exception:
            _log.exception("[parses] list prewarm failed for world %s", world)
    _log.info("[parses] list cache prewarmed for %d world(s)", len(worlds))


def _reset_list_cache_for_test() -> None:
    _LIST_CACHE.clear()
    _LIST_FILTERED_CACHE.clear()
    _list_build_tasks.clear()


@router.get("/parses", response_model=ParsesListResponse)
@limiter.limit("30/minute")
async def list_parses(
    request: Request,
    limit: int = 200,
    zone: str | None = None,
    size: str | None = None,
    search: str | None = None,
    before: int | None = None,
) -> ParsesListResponse:
    _require_user(request)

    # `limit` is a FIGHT cap, not an upload cap. Clamp to 500 — the
    # whole page is rendered client-side; bigger pages stall the browser
    # before they stall the server.
    limit = max(1, min(limit, PARSE_LIST_MAX_LIMIT))

    # Unknown `size` value is silently dropped (no filter applied) — same
    # forgiving behaviour as the recipes route's bench filter.
    if size and size not in SIZE_BUCKETS:
        size = None

    # Capture the request's active world OUTSIDE the threadpool closure
    # below — explicit, and independent of run_sync's contextvar
    # propagation.
    active_world = current_world()

    # Inner SQL cap: generous enough that even a worst-case 24-mirror raid
    # yields well over the maximum fight cap after grouping (30x: 15000
    # uploads covers 625 fights at the 24-mirror worst case).
    builder = functools.partial(_build_list_dataset, _LIST_INNER_CAP, zone, size, active_world, search, before)
    key = _list_cache_key(active_world, zone, size, search, before)
    encounters, fights, total_fights = await _list_swr(key, builder, _list_cache_for(zone, size, search, before))
    fights = fights[:limit]

    # Permission compute needs the flat upload list (perms are per-upload,
    # not per-fight) because trash buttons on the expanded uploader rows
    # need their own per-row can_delete.
    all_uploads_in_view: list[dict] = [u for f in fights for u in f["uploads"]]
    permissions = await _compute_permissions(request, all_uploads_in_view)

    # Batch-resolve Discord display names for every unique uploader in the
    # current view (one DB query for the whole page, no N+1). The
    # canonical-upload fight rows live in ``fights``; the per-uploader
    # rows live in ``all_uploads_in_view``. Both can carry plugin
    # source_dsns so feed both into the unique-ID set.
    uploader_ids = {
        did
        for source in (all_uploads_in_view, fights)
        for row in source
        if (did := _uploader_discord_id(row.get("source_dsn"))) is not None
    }
    uploader_names = await users_db.get_display_names_for_discord_ids(list(uploader_ids))

    def _upload_summary(u: dict) -> ParseUploadSummary:
        did = _uploader_discord_id(u.get("source_dsn"))
        return ParseUploadSummary(
            id=u["id"],
            uploaded_by=u.get("uploaded_by") or "local",
            uploader_discord_id=did,
            uploader_display_name=uploader_names.get(did) if did else None,
            started_at=u["started_at"],
            duration_s=u["duration_s"],
            total_damage=u["total_damage"],
            encdps=u["encdps"],
            success_level=u.get("success_level", 0) or 0,
            permissions=permissions.get(u["id"], ParsePermissions()),
        )

    def _encounter_summary(f: dict) -> ParseEncounterSummary:
        did = _uploader_discord_id(f.get("source_dsn"))
        return ParseEncounterSummary(
            id=f["id"],
            act_encid=f["act_encid"],
            title=f["title"],
            zone=f["zone"],
            started_at=f["started_at"],
            ended_at=f["ended_at"],
            duration_s=f["duration_s"],
            total_damage=f["total_damage"],
            encdps=f["encdps"],
            kills=f["kills"],
            deaths=f["deaths"],
            success_level=f.get("success_level", 0) or 0,
            combatant_count=f.get("combatant_count", 0),
            player_count=f.get("player_count", 0),
            category=_classify_zone(f.get("zone")),
            uploaded_by=f.get("uploaded_by") or "local",
            uploader_discord_id=did,
            uploader_display_name=uploader_names.get(did) if did else None,
            guild_name=f.get("guild_name"),
            permissions=permissions.get(f["id"], ParsePermissions()),
            uploads=[_upload_summary(u) for u in f["uploads"]],
        )

    results = [_encounter_summary(f) for f in fights]
    # Pagination cursor: more fights exist below this page when the grouped
    # count overflowed the fight limit OR the raw SQL window itself was full
    # (older rows never even reached the grouper). The client passes
    # ``next_before`` back as ``before`` to fetch the next window.
    has_more = total_fights > limit or len(encounters) >= _LIST_INNER_CAP
    next_before = fights[-1]["started_at"] if (fights and has_more) else None
    return ParsesListResponse(results=results, total=total_fights, next_before=next_before)


@router.get("/parses/{encounter_id}", response_model=ParseDetailResponse)
@limiter.limit("60/minute")
async def get_parse(
    request: Request,
    encounter_id: int,
    top_attacks: int = 15,
) -> ParseDetailResponse:
    _require_user(request)

    top_attacks = max(1, min(top_attacks, 50))

    enc = await run_sync(_encounter_detail_sync, encounter_id, top_attacks, current_world())
    if enc is None:
        raise HTTPException(status_code=404, detail="Parse not found")

    # Access analytics: how old is the parse people actually open? Feeds
    # the future attack/damage-type retention decision (see metrics.py).
    import time as _time  # noqa: PLC0415

    PARSE_DETAIL_VIEWS.labels(parse_age_bucket(enc.get("started_at"), int(_time.time()))).inc()

    # encDPS percentile colouring: rank each combatant's encDPS against their
    # class's best for this boss (class leader = 100%), and flag the all-class
    # best with a star. Empty for non-boss encounters (no matching kills).
    from backend.server.api.rankings import benchmarks_for_boss  # noqa: PLC0415 — local, avoid import cycle

    # Pass the encounter's own world so benchmarks use the same server's
    # leaderboard data, regardless of the active request context.
    enc_world = enc.get("world") or current_world()
    bench = await run_sync(benchmarks_for_boss, enc["title"], enc_world)

    def _pct(c: dict, metric: str, value_key: str) -> int | None:
        cls = c.get("cls")
        if not cls:
            return None
        best = bench[metric][0].get(cls, 0.0)
        if best <= 0:
            return None
        return min(100, round(100 * (c.get(value_key) or 0.0) / best))

    def _best_overall(c: dict, metric: str, value_key: str) -> bool:
        overall = bench[metric][1]
        return bool(c.get("cls") and overall > 0 and (c.get(value_key) or 0.0) >= overall)

    combatants = [
        CombatantSummary(
            id=c["id"],
            name=c["name"],
            ally=c["ally"],
            is_player=c["is_player"],
            level=c.get("level"),
            guild_name=c.get("guild_name"),
            cls=c.get("cls"),
            cls_census=(
                c.get("cls_census") if c.get("cls_source") == "parse" and c.get("cls_census") != c.get("cls") else None
            ),
            duration_s=c["duration_s"],
            damage=c["damage"],
            damage_perc=c["damage_perc"],
            dps=c["dps"],
            encdps=c["encdps"],
            dps_percentile=_pct(c, "dps", "encdps"),
            dps_best_overall=_best_overall(c, "dps", "encdps"),
            hps_percentile=_pct(c, "hps", "enchps"),
            hps_best_overall=_best_overall(c, "hps", "enchps"),
            healed=c["healed"],
            enchps=c["enchps"],
            heals=c["heals"],
            crit_heals=c["crit_heals"],
            cure_dispels=c["cure_dispels"],
            power_drain=c["power_drain"],
            power_replenish=c["power_replenish"],
            heals_taken=c["heals_taken"],
            damage_taken=c["damage_taken"],
            threat_delta=c["threat_delta"],
            deaths=c["deaths"],
            kills=c["kills"],
            crit_hits=c["crit_hits"],
            crit_dam_perc=c["crit_dam_perc"],
            top_attacks=[
                AttackSummary(
                    attack_name=a["attack_name"],
                    damage=a["damage"],
                    dps=a["dps"],
                    hits=a["hits"],
                    swings=a["swings"],
                    crit_perc=a["crit_perc"],
                    max_hit=a["max_hit"],
                )
                for a in c["top_attacks"]
            ],
            top_heals=[
                HealSummary(
                    heal_name=h["attack_name"],
                    healed=h["damage"],  # `damage` column = amount healed for swing_type=3
                    hps=h["dps"],  # `dps` column = heal-per-second for swing_type=3
                    hits=h["hits"],
                    swings=h["swings"],
                    crit_perc=h["crit_perc"],
                    max_hit=h["max_hit"],
                    heal_type=h["resist"],
                )
                for h in c["top_heals"]
            ],
            top_cures=[
                CureSummary(
                    cure_name=cu["attack_name"],
                    effects_removed=cu["damage"],
                    times_cast=cu["hits"],
                    max_at_once=cu["max_hit"],
                )
                for cu in c["top_cures"]
            ],
            top_threats=[
                ThreatSummary(
                    ability_name=t["attack_name"],
                    value=t["damage"],
                    procs=t["hits"],
                    max_proc=t["max_hit"],
                    kind=t["resist"],
                )
                for t in c["top_threats"]
            ],
            damage_types=[
                DamageTypeBreakdown(
                    damage_type=d["damage_type"],
                    damage=d["damage"],
                    dps=d["dps"],
                    hits=d["hits"],
                    swings=d["swings"],
                    max_hit=d["max_hit"],
                    crit_perc=d["crit_perc"],
                )
                for d in c["damage_types"]
            ],
        )
        for c in enc["combatants"]
    ]
    # Resolve the uploader's Discord identity for badge rendering on the
    # detail page. Single-row lookup since this is one parse — the list
    # endpoint batches across the whole page.
    uploader_discord_id = _uploader_discord_id(enc.get("source_dsn"))
    uploader_display_name: str | None = None
    if uploader_discord_id:
        name_map = await users_db.get_display_names_for_discord_ids([uploader_discord_id])
        uploader_display_name = name_map.get(uploader_discord_id)

    return ParseDetailResponse(
        id=enc["id"],
        act_encid=enc["act_encid"],
        title=enc["title"],
        zone=enc["zone"],
        started_at=enc["started_at"],
        ended_at=enc["ended_at"],
        duration_s=enc["duration_s"],
        total_damage=enc["total_damage"],
        encdps=enc["encdps"],
        kills=enc["kills"],
        deaths=enc["deaths"],
        success_level=enc.get("success_level", 0) or 0,
        uploaded_by=enc.get("uploaded_by") or "local",
        uploader_discord_id=uploader_discord_id,
        uploader_display_name=uploader_display_name,
        hidden=bool(enc.get("hidden_at")),
        combatants=combatants,
    )
