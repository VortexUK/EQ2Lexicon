"""
GET /api/rankings/filters  — the smart-dropdown tree (scopes -> zones -> bosses).
GET /api/rankings          — a ranked board for one (size, zone, boss, metric[, class]).

Computed-on-read over the existing parses tables (no separate ranking store).
Only kills of curated encounters (the zones catalogue's rosters) rank:
each is mirror-grouped to its primary upload, then ranked. Hidden (soft-deleted) parses and uploads whose
logger was not a character claimed by the uploading account never rank.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections import defaultdict
from functools import lru_cache
from statistics import median
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from backend.census.constants import FIGHTERS, MAGES, PRIESTS, SCOUTS
from backend.eq2db.zones import catalogue as zones_db
from backend.server.api.parses.list import _PLAYER_COUNT_SQL
from backend.server.auth_deps import require_user_session as _require_user
from backend.server.cache import TTLCache
from backend.server.core.executor import run_sync
from backend.server.limiter import limiter
from backend.server.metrics import RANKINGS_KILLS_DATASET_SIZE, RANKINGS_REBUILD_SECONDS
from backend.server.parses import fights
from backend.server.parses.boss import boss_key
from backend.server.parses.db import store as parses_db
from backend.server.server_context import current_server, current_world
from backend.sql_loader import load_sql

_SQL = load_sql(__file__)

_log = logging.getLogger(__name__)

router = APIRouter(tags=["rankings"])

# The `class` rankings filter accepts either a single class name or one of these
# archetypes — selecting an archetype ranks every class under it. Keys match the
# `archetype` field served by /api/classes (singular: Fighter/Priest/Scout/Mage),
# so the frontend can group the dropdown and send the archetype straight through.
_ARCHETYPE_CLASSES: dict[str, frozenset[str]] = {
    "Fighter": FIGHTERS,
    "Priest": PRIESTS,
    "Scout": SCOUTS,
    "Mage": MAGES,
}

# The mob-name normaliser lives in parses/boss.py (shared with fight grouping);
# the private names stay for the callers and tests that reference them.
_normalise_boss_key = boss_key


# Valid ?size= keys + the GROUP player-count range. Raid is deliberately
# open-ended (anything above the group max) — EQ2 ACT tallies mercs, pets and
# swap-ins as "players", so a 24-player raid routinely counts higher (a real
# Wuoshi kill counted 30). The raid tuple's upper bound is nominal/display
# only; _scope_for never caps raid. The table's Size column shows the real count.
_SCOPES: dict[str, tuple[int, int]] = {"group": (2, 6), "raid": (7, 24)}
_SCOPE_LABELS = {"group": "Group", "raid": "Raid"}
_METRIC_FIELD = {"dps": "encdps", "hps": "enchps"}  # speed handled separately

# Cache of the kills dataset. Freshness no longer depends on this ttl:
# every upload patches its own fight in through sync_encounter, and
# hide/unhide/delete schedule a rebuild. The two-hourly full rebuild is the
# reconciler — each one still pulls every ranking kill's combatants from
# Postgres (tens of MB of Supabase egress; it was hourly until 2026-10-12,
# when egress ran at twice the plan), so do not shorten it to chase
# freshness. max_age=6h means a stale board serves instantly with a
# background rebuild; only a completely cold cache builds inline.
rankings_cache: TTLCache = TTLCache(ttl=2 * 3600, max_age=6 * 3600, name="rankings", maxsize=64)
_KILLS_KEY = "primary_boss_kills"


def _apply_percentiles(rows: list[dict], *, score_key: str, higher_better: bool) -> None:
    """Set each row's 'percentile' relative to the board LEADER: the best row is
    100, the rest scale by how close their score is to it. Computed over exactly
    the rows passed (i.e. after any class filter), so the top of whatever is
    displayed reads 100% and everyone else is measured against that one.

    higher_better=True for DPS/HPS (bigger wins); False for Speed (lower time
    wins, so percentile = fastest_time / this_time)."""
    vals = [r[score_key] for r in rows if r.get(score_key)]
    if not vals:
        for r in rows:
            r["percentile"] = 0
        return
    if higher_better:
        top = max(vals)
        for r in rows:
            r["percentile"] = round(100 * (r.get(score_key) or 0) / top) if top else 0
    else:
        best = min(vals)
        for r in rows:
            v = r.get(score_key) or 0
            r["percentile"] = round(100 * best / v) if v else 0


def _scope_for(player_count: int) -> str | None:
    # 1 = solo (excluded), 2-6 = group, 7+ = raid (no upper cap — see _SCOPES).
    group_lo, group_hi = _SCOPES["group"]
    if player_count > group_hi:
        return "raid"
    if player_count >= group_lo:
        return "group"
    return None


def _is_player_combatant(c: dict) -> bool:
    name = (c.get("name") or "").strip()
    return bool(c.get("ally")) and bool(name) and " " not in name and name != "Unknown"


def _build_character_board(
    kills: list[dict], *, size: str, zone: str, boss: str, metric: str
) -> tuple[list[dict], list[str]]:
    """Per-character best for Damage/Healing. Returns (rows sorted by score
    desc, sorted class list). Percentile is computed within each class."""
    field = _METRIC_FIELD.get(metric)
    if field is None:
        raise ValueError(f"Unsupported metric for character board: {metric!r}")
    best: dict[str, dict] = {}  # name.lower() -> entry
    for k in kills:
        if k["scope"] != size or k["zone"] != zone or k["title"] != boss:
            continue
        for c in k["combatants"]:
            if not _is_player_combatant(c) or not c.get("cls"):
                continue
            score = c.get(field) or 0.0
            key = c["name"].strip().lower()
            cur = best.get(key)
            if cur is None or score > cur["score"]:
                best[key] = {
                    "kind": "character",
                    "name": c["name"].strip(),
                    "guild_name": c.get("guild_name"),
                    "level": c.get("level"),
                    "cls": c["cls"],
                    "ilvl": c.get("ilvl"),
                    "score": score,
                    "encounter_id": k["id"],
                    "size": k["player_count"],
                    "started_at": k["started_at"],
                }
    entries = list(best.values())
    entries.sort(key=lambda e: e["score"], reverse=True)
    classes = sorted({e["cls"] for e in entries})
    # Percentiles are applied by the route via _apply_percentiles, after any
    # class filter, so the top of the displayed set reads 100%.
    return entries, classes


def _avg_player_ilvl(combatants: list[dict]) -> float | None:
    """Average ilvl of the resolved player combatants in an encounter — the
    'raid ilvl' shown on a guild speed row. None if nobody resolved an ilvl."""
    vals = [c["ilvl"] for c in combatants if _is_player_combatant(c) and c.get("ilvl") is not None]
    return round(sum(vals) / len(vals), 1) if vals else None


def _build_guild_dps_board(kills: list[dict], *, size: str, zone: str, boss: str) -> list[dict]:
    """Per-guild best RAID DPS on a boss: each kill's score is the sum of
    its player combatants' encDPS (the whole raid's output), and a guild
    keeps its highest-scoring kill. Purely derived from the existing kills
    dataset — fully retroactive."""
    best: dict[str, dict] = {}  # guild.lower() -> entry
    for k in kills:
        if k["scope"] != size or k["zone"] != zone or k["title"] != boss:
            continue
        guild = (k.get("guild_name") or "").strip()
        if not guild:
            continue
        raid_dps = sum(c.get("encdps") or 0.0 for c in k["combatants"] if _is_player_combatant(c))
        if raid_dps <= 0:
            continue
        cur = best.get(guild.lower())
        if cur is None or raid_dps > cur["score"]:
            best[guild.lower()] = {
                "kind": "guild",
                "guild_name": guild,
                "score": raid_dps,
                "duration_s": k["duration_s"],
                "ilvl": _avg_player_ilvl(k["combatants"]),
                "encounter_id": k["id"],
                "size": k["player_count"],
                "started_at": k["started_at"],
            }
    return sorted(best.values(), key=lambda e: -e["score"])


def _build_speed_board(kills: list[dict], *, size: str, zone: str, boss: str) -> list[dict]:
    """Per-guild fastest clear. Returns rows sorted by time asc with percentile."""
    best: dict[str, dict] = {}  # guild.lower() -> entry
    for k in kills:
        if k["scope"] != size or k["zone"] != zone or k["title"] != boss:
            continue
        guild = (k.get("guild_name") or "").strip()
        if not guild:
            continue
        cur = best.get(guild.lower())
        if cur is None or k["duration_s"] < cur["duration_s"]:
            best[guild.lower()] = {
                "kind": "guild",
                "guild_name": guild,
                "duration_s": k["duration_s"],
                "ilvl": _avg_player_ilvl(k["combatants"]),
                "encounter_id": k["id"],
                "size": k["player_count"],
                "started_at": k["started_at"],
            }
    return sorted(best.values(), key=lambda e: e["duration_s"])


def _build_speed_board_character(
    kills: list[dict],
    *,
    zone: str,
    boss: str,
) -> list[dict]:
    """Per-character fastest-clear board.

    Dungeon (scope=group) Speed: groups are mixed-guild, so each
    ``is_player`` ally gets their fastest clear (a whole group ties).
    Filters on zone + boss only — scope is NOT re-checked, so callers must
    pass kills already gated to the group scope. Sorted by duration, then
    name."""
    best: dict[str, dict] = {}
    for k in kills:
        if k["zone"] != zone or k["title"] != boss:
            continue
        for c in k["combatants"]:
            if not c.get("is_player"):
                continue
            name = c.get("name") or ""
            if not name:
                continue
            cur = best.get(name)
            if cur is None or k["duration_s"] < cur["duration_s"]:
                best[name] = {
                    "kind": "character",
                    "name": name,
                    "cls": c.get("cls"),
                    "duration_s": k["duration_s"],
                    "ilvl": _avg_player_ilvl(k["combatants"]),
                    "encounter_id": k["id"],
                    "size": k["player_count"],
                    "started_at": k["started_at"],
                }
    return sorted(best.values(), key=lambda r: (r["duration_s"], r["name"]))


def invalidate_zones_cache(zone_name: str | None = None, *, reclassify: bool = True) -> None:
    """Clear the _cached_zones_data lru_cache AND the parses classifier's
    leaderboard map AND (when ``reclassify``) mark combatants for
    re-classification — only ``zone_name``'s encounters when given, every
    encounter otherwise.

    Call this after any mutation to zones / zone_encounters /
    zone_encounter_mobs so:
      * the next /api/rankings/filters rebuilds the dropdown tree
      * the next /api/parses request rebuilds the classifier map
      * existing parses re-classify against the updated zone trees on
        first read

    The reset is a real UPDATE over combatant rows (seven indexes each), so
    curator edits pass their zone and run this via ``run_sync``; edits that
    cannot change classification (reorders, featured-raid curation) pass
    ``reclassify=False``.
    """
    global _zone_xpac_cache
    _zone_xpac_cache = None  # era-lock zone→xpac map rebuilds on next read
    _cached_zones_data.cache_clear()
    # Local imports: parses.list already imports _cached_zones_data
    # from this module, and the parses schema is a deeper dependency. Local
    # imports keep the module-load DAG cycle-free.
    from backend.server.api.parses.list import _classifier_cache_clear
    from backend.server.parses.db import store as parses_db

    _classifier_cache_clear()
    if reclassify:
        parses_db.invalidate_is_player_cache(zone_name)
    _encounter_required_mobs.cache_clear()
    _raid_boss_names.cache_clear()
    _zone_canonical_map.cache_clear()
    from backend.server.api import raid_progression  # noqa: PLC0415 — it imports this module

    raid_progression.on_zones_changed()


@lru_cache(maxsize=1)
def _raid_boss_names() -> tuple[str, ...]:
    """Sorted, normalised (``_normalise_boss_key``) mob names of every
    curated raid-zone encounter — what ``GET /api/zones/raid-bosses`` ships
    to the desktop parser so it can decide client-side whether a fight is a
    raid boss. Empty when no rosters are curated yet. Cleared by
    invalidate_zones_cache() on curator edits."""
    conn = zones_db.init_db()
    try:
        names = {
            _normalise_boss_key(r["mob_name_lower"]) for r in conn.execute(_SQL["list_raid_boss_mob_names"]).fetchall()
        }
    finally:
        conn.close()
    return tuple(sorted(n for n in names if n))


def raid_boss_pack() -> dict:
    """``{version, bosses}`` for the parser's raid-boss sync. ``version`` is a
    content hash, so an unchanged roster answers with the same stamp and the
    client can skip re-applying (mirrors the trigger pack's version field)."""
    names = _raid_boss_names()
    digest = hashlib.sha1("\n".join(names).encode("utf-8")).hexdigest()[:12]
    return {"version": digest, "bosses": list(names)}


@lru_cache(maxsize=1)
def _cached_zones_data() -> tuple[dict[str, list[tuple[str, str]]], list[dict], list[dict], set[str]]:
    """Authoritative zone/boss data from the zones schema, built once per process.

    Returns (boss_index, raid_tree, dungeon_tree, curated_zone_names):
      * boss_index: ``mob_name_lower -> [(canonical_zone, encounter_name), ...]``
        — the lookup that gates a raid title and maps it to its canonical boss.
      * raid_tree:    ordered ``[{zone, expansion, bosses:[...]}]`` for zones
                      with the ``raid_x4`` type. Drives the Raids dropdown.
      * dungeon_tree: same shape, for zones with the ``dungeon`` type overlay
                      (curated max-level group instances). Drives the
                      Dungeons dropdown.

    The trees are keyed by zone type, not "has encounters": curated dungeons
    have bosses too and must not appear under the Raids dropdown.

    Empty when no rosters are curated yet (dev/pre-seed), and then nothing
    ranks: only curated encounters do.

    PROCESS-LOCAL: invalidate_zones_cache() only clears this worker's LRU.
    Safe because a startup check in backend/server/app.py pins
    WEB_CONCURRENCY=1; with more workers this needs a shared invalidation
    (or a short TTL)."""
    conn = zones_db.init_db()
    try:
        boss_index: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for r in conn.execute(_SQL["list_all_zone_encounter_mobs"]).fetchall():
            boss_index[_normalise_boss_key(r["mob_name_lower"])].append((r["name"], r["encounter_name"]))

        def _tree_for_type(type_token: str) -> list[dict]:
            """Materialise the (zone, expansion, bosses) ordered list for one
            zone-type token. Joins zones → zone_types so the same query
            powers both the raid and dungeon trees with no duplication."""
            out: list[dict] = []
            for zr in conn.execute(
                _SQL["list_zones_by_type_with_encounters"],
                (type_token,),
            ).fetchall():
                bosses = [
                    r["encounter_name"]
                    for r in conn.execute(_SQL["list_encounter_names_for_zone"], (zr["id"],)).fetchall()
                ]
                out.append(
                    {
                        "zone": zr["name"],
                        "expansion": zr["expansion_short"],
                        "expansion_name": zr["expansion_name"],
                        "bosses": bosses,
                    }
                )
            return out

        raid_tree = _tree_for_type("raid_x4")
        dungeon_tree = _tree_for_type("dungeon")
        # Zones with a curated roster (the character rankings tab reads it).
        curated_zones = {e["zone"] for e in raid_tree} | {e["zone"] for e in dungeon_tree}
        return dict(boss_index), raid_tree, dungeon_tree, curated_zones
    finally:
        conn.close()


@lru_cache(maxsize=1)
def _zone_canonical_map() -> dict[str, str]:
    """{name_lower-or-alias_lower: canonical zone name}, one query, cached
    per process. _resolve_boss runs once per winning encounter, so a
    per-call ``zones_db.find_by_name`` would put thousands of queries on
    the rebuild path. Cleared by invalidate_zones_cache()."""
    return zones_db.canonical_name_map()


@lru_cache(maxsize=1)
def _encounter_required_mobs() -> dict[tuple[str, str], frozenset[str]]:
    """(canonical zone, encounter name) → normalised mob keys, for curated
    encounters with MULTIPLE mobs — the anti-cut-parse gate's requirement
    lists. Single-mob encounters carry no requirement: the fight ends when
    the mob dies, so there is nothing to cut. Empty when no rosters are
    curated yet (dev/tests). Cleared by invalidate_zones_cache() on curator
    edits."""
    by_enc: dict[tuple[str, str], set[str]] = defaultdict(set)
    conn = zones_db.init_db()
    try:
        for r in conn.execute(_SQL["list_all_zone_encounter_mobs"]).fetchall():
            by_enc[(r["name"], r["encounter_name"])].add(_normalise_boss_key(r["mob_name_lower"]))
    finally:
        conn.close()
    return {k: frozenset(v) for k, v in by_enc.items() if len(v) > 1}


#: A curated mob that never died in the upload still counts as killed when it
#: took at least this share of the damage that mob takes in parses where it
#: did die: its health was burned, so the fight ran its course and only the
#: death line is missing (out of the logger's range, or the mob is removed by
#: a mechanic). A cut parse leaves the alive mob far below this.
CUT_PARSE_MIN_DAMAGE_SHARE = 0.7
#: Dead samples needed before a (zone, mob) gets a damage reference.
CUT_PARSE_MIN_REFERENCE_SAMPLES = 3
#: Per-world (zone, normalised mob key) → median damage taken when it died,
#: built by each rebuild from the gated kills' hostile rows; the per-upload
#: sync reads the last one. Empty until the first rebuild.
_DAMAGE_REFERENCE_BY_WORLD: dict[str, dict[tuple[str, str], float]] = {}


def _mob_damage_reference(
    prepared: list[tuple[dict, str]], hostiles_by_enc: dict[int, list[dict]]
) -> dict[tuple[str, str], float]:
    """(zone, mob key) → median ``damage_taken`` over the gated kills' hostile
    rows where that mob died, for mobs with at least
    ``CUT_PARSE_MIN_REFERENCE_SAMPLES`` such rows."""
    samples: dict[tuple[str, str], list[int]] = defaultdict(list)
    for d, _scope in prepared:
        for c in hostiles_by_enc.get(d["id"], []):
            if (c.get("deaths") or 0) > 0 and (c.get("damage_taken") or 0) > 0:
                samples[(d["zone"], _normalise_boss_key(c["name"]))].append(int(c["damage_taken"]))
    return {k: float(median(v)) for k, v in samples.items() if len(v) >= CUT_PARSE_MIN_REFERENCE_SAMPLES}


def _missing_required_mobs(kill: dict, hostiles: list[dict], reference: dict[tuple[str, str], float]) -> list[str]:
    """Anti-cheese gate: an ACT option ends the encounter the moment A mob
    dies, cutting a multi-mob boss fight short and inflating encDPS. A kill
    of a curated multi-mob encounter only ranks when EVERY curated mob is in
    the parse and accounted for: it died at least once, or it took at least
    ``CUT_PARSE_MIN_DAMAGE_SHARE`` of ``reference[(zone, mob)]`` (see
    :func:`_mob_damage_reference`). The second form covers death lines the
    logger never saw and mobs a mechanic removes (Gynok Moltor's four adds);
    mob timings are no use because the ACT plugin stamps every combatant
    with the encounter's own start and end. ``hostiles`` are the upload's
    non-ally rows with ``deaths`` and ``damage_taken``. Returns the mobs
    still missing (normalised keys) — empty means the kill may rank."""
    required = _encounter_required_mobs().get((kill["zone"], kill["title"]))
    if not required:
        return []
    accounted: set[str] = set()
    for c in hostiles:
        if c.get("ally"):
            continue
        key = _normalise_boss_key(c["name"])
        if key not in required:
            continue
        if (c.get("deaths") or 0) > 0:
            accounted.add(key)
            continue
        ref = reference.get((kill["zone"], key))
        if ref and (c.get("damage_taken") or 0) >= CUT_PARSE_MIN_DAMAGE_SHARE * ref:
            accounted.add(key)
    return sorted(required - accounted)


#: Per-world report of kills the cut-parse gate excluded on the last rebuild
#: — served by GET /api/rankings/excluded so officers can see who to talk to.
_EXCLUDED_BY_WORLD: dict[str, list[dict]] = {}
#: Encounter ids already warned about (per process) — the rebuild runs every
#: SWR cycle and must not repeat the same warning forever.
_warned_cut_parses: set[int] = set()


def curated_encounter(title: str, zone: str | None) -> tuple[str, str] | None:
    """(canonical zone, encounter name) of the curated encounter whose mob
    list holds ``title``, or None. Every mob of a multi-mob encounter maps to
    the same pair ("Kodux" and "Zarda" both give "Zarda and Kodux"). When a
    mob name sits in more than one curated encounter, the upload's zone picks
    between them. Shared by the rankings and by fight grouping
    (parses/fights.py), so both treat the mobs of one encounter as one boss."""
    boss_index, _, _, _ = _cached_zones_data()
    candidates = boss_index.get(_normalise_boss_key(title))
    if not candidates:
        return None
    if len(candidates) > 1 and zone:
        canonical = _zone_canonical_map().get(zone.lower())
        if canonical:
            for cz, ct in candidates:
                if cz == canonical:
                    return cz, ct
    return candidates[0]


def _resolve_boss(title: str, zone: str | None) -> tuple[bool, str | None, str | None]:
    """Whether an encounter is a rankable boss, and its canonical (zone, title).

    Only curated encounters rank. A title matching a curated encounter mob is
    a boss, remapped to its canonical (zone, encounter name) — collapsing ACT
    zone-name variants and the mobs of a multi-mob encounter into one entry.
    Anything else never ranks, in any zone: the capitalised-title guess
    (``is_boss``) that uncurated zones once fell back to filled an "Other"
    expansion with named trash, public quests, contested bosses and
    instance-numbered zone names (retired 2026-10-26). A zone ranks once a
    curator adds its roster."""
    hit = curated_encounter(title, zone)
    if hit is not None:
        return True, hit[0], hit[1]
    return False, zone, title


def _build_filters() -> dict:
    """Scope → zone → boss tree for the dropdowns.

    Raid: the curated ``raid_x4`` tree. Group: the curated ``dungeon`` tree.
    Bosses are listed even with no kills, and nothing else is: only curated
    encounters rank (``_resolve_boss``), so the tree needs no kills at all.

    Also returns ``raid_expansions`` (newest first) and ``default_expansion``
    for the expansion selector — the server's current_xpac when it has raids,
    else the most recent expansion that does."""
    _, raid_tree, dungeon_tree, _ = _cached_zones_data()

    raid_zones: dict[str, dict] = {}  # insertion-ordered: zone -> {bosses, expansion}
    exp_names: dict[str, str] = {}  # short -> display name
    exp_order: list[str] = []  # distinct expansion shorts, newest first
    for entry in raid_tree:
        raid_zones[entry["zone"]] = {"bosses": list(entry["bosses"]), "expansion": entry["expansion"]}
        short = entry["expansion"]
        if short and short not in exp_names:
            exp_names[short] = entry.get("expansion_name") or short
            exp_order.append(short)

    # Curated dungeons — keyed identically to raid_zones so the per-zone
    # shape downstream is consistent. Bosses come straight from the zones catalogue
    # (the curated 3–11 per zone for EoF), not from kill data.
    dungeon_zones: dict[str, dict] = {}
    for entry in dungeon_tree:
        dungeon_zones[entry["zone"]] = {"bosses": list(entry["bosses"]), "expansion": entry["expansion"]}
        short = entry["expansion"]
        if short and short not in exp_names:
            exp_names[short] = entry.get("expansion_name") or short
            exp_order.append(short)

    raid_expansions = [{"short": s, "name": exp_names[s]} for s in exp_order]

    # current_server().current_xpac may be the short code ("EoF") or the full
    # expansion name ("Echoes of Faydwer"), case-insensitive; unknown/unset →
    # most recent.
    srv_xpac = (current_server().current_xpac or "").strip().lower()
    default_expansion = next(
        (e["short"] for e in raid_expansions if srv_xpac in (e["short"].lower(), e["name"].lower())),
        raid_expansions[0]["short"] if raid_expansions else None,
    )

    scopes: list[dict] = []
    if raid_zones:
        scopes.append(
            {
                "key": "raid",
                "label": _SCOPE_LABELS["raid"],
                "zones": [
                    {"zone": z, "bosses": v["bosses"], "expansion": v["expansion"]} for z, v in raid_zones.items()
                ],
            }
        )
    if dungeon_zones:
        scopes.append(
            {
                "key": "group",
                "label": _SCOPE_LABELS["group"],
                # ``expansion`` populated per-zone so the frontend can filter
                # the dungeon dropdown by the selected xpac, parallel to how
                # the raid dropdown is filtered.
                "zones": [
                    {"zone": z, "bosses": v["bosses"], "expansion": v["expansion"]} for z, v in dungeon_zones.items()
                ],
            }
        )
    return {"scopes": scopes, "raid_expansions": raid_expansions, "default_expansion": default_expansion}


# ---------------------------------------------------------------------------
# Era lock — out-of-era rankings freeze at the xpac rollover instant
# ---------------------------------------------------------------------------

_zone_xpac_cache: dict[str, str] | None = None


def _zone_expansion_map() -> dict[str, str]:
    """{canonical zone name lower: expansion short} from the zones schema.
    Cached — cleared by invalidate_zones_cache alongside the boss trees.

    The schema is guaranteed by migrations, so a failure here is a real
    fault and propagates."""
    global _zone_xpac_cache
    if _zone_xpac_cache is None:
        conn = zones_db.init_db()
        try:
            _zone_xpac_cache = {
                r["name_lower"]: r["expansion_short"] for r in conn.execute(_SQL["map_zone_expansions"]).fetchall()
            }
        finally:
            conn.close()
    return _zone_xpac_cache


def _era_lock_for(world: str) -> tuple[str, int] | None:
    """(current_xpac, cutoff_ts) once a server has rolled an expansion —
    None before the first automatic rollover (no locking)."""
    from backend.server.db.servers import store as servers_db  # noqa: PLC0415 — local: avoid import cycle
    from backend.server.xpac_rollover import parse_dt  # noqa: PLC0415

    row = servers_db.get_server_by_world_sync(world)
    if not row or not row.get("current_xpac"):
        return None
    cutoff = parse_dt(row.get("current_xpac_started_dt"))
    if cutoff is None:
        return None
    return row["current_xpac"], int(cutoff.timestamp())


def _apply_era_lock(kills: list[dict], lock: tuple[str, int] | None, zone_xpac: dict[str, str]) -> list[dict]:
    """Freeze out-of-era leaderboards: a kill in a zone from an EARLIER
    expansion only ranks if it was ingested before the current expansion
    went live. In-era zones (and zones with no expansion info) are
    untouched, as is everything when the server has never rolled over.
    Pure — the raids-page guild progression reads parses directly and is
    deliberately outside this filter."""
    if lock is None:
        return kills
    current_xpac, cutoff_ts = lock
    out: list[dict] = []
    for k in kills:
        xz = zone_xpac.get((k.get("zone") or "").lower())
        if xz is None or xz == current_xpac:
            out.append(k)
            continue
        ingested = k.get("ingested_at")
        if ingested is not None and ingested < cutoff_ts:
            out.append(k)
    return out


def _kill_dict(d: dict, scope: str, combatants: list[dict]) -> dict:
    return {
        "id": d["id"],
        "title": d["title"],
        "zone": d["zone"],
        "guild_name": d.get("guild_name"),
        "started_at": d["started_at"],
        "duration_s": d["duration_s"],
        "ingested_at": d.get("ingested_at"),
        "player_count": d.get("player_count") or 0,
        "scope": scope,
        "combatants": combatants,
    }


def _gate_row(row: dict) -> tuple[dict, str] | None:
    """Scope + boss gate for one primary-winning upload; canonicalises the
    zone/title. None when the row can never rank."""
    d = dict(row)
    scope = _scope_for(d.get("player_count") or 0)
    if scope is None:
        return None
    ok, czone, ctitle = _resolve_boss(d["title"], d["zone"])
    if not ok:
        return None
    d["zone"] = czone
    d["title"] = ctitle
    return d, scope


def _finish_kill(
    kill: dict,
    *,
    uploaded_by: str | None,
    lock: tuple[str, int] | None,
    zone_xpac: dict[str, str],
    hostiles: list[dict],
    reference: dict[tuple[str, str], float],
) -> tuple[dict | None, dict | None]:
    """Cut-parse gate then era lock. Returns (kill or None, excluded entry
    or None) — a cut parse is reported on /api/rankings/excluded.
    ``hostiles`` are the upload's non-ally combatant rows and ``reference``
    the world's mob damage references (see :func:`_missing_required_mobs`)."""
    missing = _missing_required_mobs(kill, hostiles, reference)
    if missing:
        excluded = {
            "id": kill["id"],
            "title": kill["title"],
            "zone": kill["zone"],
            "guild_name": kill["guild_name"],
            "started_at": kill["started_at"],
            "duration_s": kill["duration_s"],
            "player_count": kill["player_count"],
            "uploaded_by": uploaded_by,
            "missing": missing,
        }
        if kill["id"] not in _warned_cut_parses:
            _warned_cut_parses.add(kill["id"])
            _log.warning(
                "[rankings] cut-parse excluded: encounter=%s title=%r zone=%r guild=%r "
                "uploaded_by=%r duration=%ss missing_named=%s",
                kill["id"],
                kill["title"],
                kill["zone"],
                kill["guild_name"],
                uploaded_by,
                kill["duration_s"],
                ",".join(missing),
            )
        return None, excluded
    if not _apply_era_lock([kill], lock, zone_xpac):
        return None, None
    return kill, None


def _classify_rows(conn: Any, rows: list[dict]) -> None:
    """Lazy classification for rows whose combatants still have
    is_player NULL (never classified, or reset by invalidate_zones_cache);
    refreshes their player_count so _scope_for sees the real value."""
    from backend.server.api.parses.list import (  # noqa: PLC0415 — local: avoid import cycle
        _classify_now,
        encounters_needing_classification,
    )

    needy = encounters_needing_classification(conn, [r["id"] for r in rows])
    for r in rows:
        if r["id"] in needy and _classify_now(conn, r["id"], r["zone"]):
            refreshed = conn.execute(_SQL["count_player_combatants_for_encounter"], (r["id"],)).fetchone()
            r["player_count"] = int(refreshed["n"]) if refreshed else 0


def _load_primary_boss_kills(world: str = "Varsoon") -> list[dict]:
    """Load one kill per ranking fight — the fight's longest visible,
    verified, winning upload, as maintained at ingest by parses/fights.py —
    with its combatants attached. Uploads not yet grouped (pre-migration
    rows, a failed attach) are grouped first. Called from an executor by the
    async endpoints.

    ``world`` scopes to the active server so each server sees only its own
    leaderboard data."""
    import time as _time  # noqa: PLC0415 — phase timings for the rebuild log

    t0 = _time.monotonic()
    conn = parses_db.init_db()
    try:
        # wait=True: if the retention sweep (or an overlapping container) is
        # mid-backfill, read AFTER it rather than build an empty board.
        grouped = fights.backfill_world(conn, world, wait=True)
        t_group = _time.monotonic()
        rows = [
            dict(r)
            for r in conn.execute(
                _SQL["list_primary_winning_kills"].format(player_count_sql=_PLAYER_COUNT_SQL), (world,)
            ).fetchall()
        ]
        t_select = _time.monotonic()
        _classify_rows(conn, rows)
        t_classify = _time.monotonic()
        prepared = [p for p in (_gate_row(r) for r in rows) if p is not None]
        combatants_by_enc = parses_db.get_combatants_for_encounters(conn, [d["id"] for d, _ in prepared])
        # The cut-parse gate needs columns the covering index above does not
        # carry; fetch them for the few kills of multi-mob encounters only.
        required = _encounter_required_mobs()
        hostiles_by_enc = parses_db.get_hostile_mobs_for_encounters(
            conn, [d["id"] for d, _ in prepared if (d["zone"], d["title"]) in required]
        )
        t_combatants = _time.monotonic()
    finally:
        conn.close()
    reference = _mob_damage_reference(prepared, hostiles_by_enc)
    _DAMAGE_REFERENCE_BY_WORLD[world] = reference
    lock = _era_lock_for(world)
    zone_xpac = _zone_expansion_map()
    result: list[dict] = []
    excluded: list[dict] = []
    for d, scope in prepared:
        kill, ex = _finish_kill(
            _kill_dict(d, scope, combatants_by_enc.get(d["id"], [])),
            uploaded_by=d.get("uploaded_by"),
            lock=lock,
            zone_xpac=zone_xpac,
            hostiles=hostiles_by_enc.get(d["id"], []),
            reference=reference,
        )
        if kill is not None:
            result.append(kill)
        if ex is not None:
            excluded.append(ex)
    _EXCLUDED_BY_WORLD[world] = excluded
    total = _time.monotonic() - t0
    RANKINGS_REBUILD_SECONDS.labels(world=world).observe(total)
    RANKINGS_KILLS_DATASET_SIZE.labels(world=world).set(len(result))
    _log.info(
        "[rankings] kills rebuild world=%s: %d fights -> %d kills (%d cut-parse excluded, %d uploads grouped) "
        "in %.1fs (group=%.1fs select=%.1fs classify=%.1fs combatants=%.1fs)",
        world,
        len(rows),
        len(result),
        len(excluded),
        grouped,
        total,
        t_group - t0,
        t_select - t_group,
        t_classify - t_select,
        t_combatants - t_classify,
    )
    return result


def _sync_fight_sync(world: str, fight_id: int) -> None:
    """Replace one fight's entry in the cached kills dataset from the DB:
    drop every kill sourced from the fight's uploads, add the current
    primary winning upload if it ranks. A cold cache is left alone — the
    next full build includes the fight."""
    key = f"{_KILLS_KEY}:{world}"
    kills = rankings_cache.peek(key)
    if kills is None:
        return
    conn = parses_db.init_db()
    try:
        fight = fights.get_fight(conn, fight_id)
        member_ids = {m["id"] for m in fights.members(conn, fight_id)} if fight else set()
        new_kill: dict | None = None
        new_excluded: dict | None = None
        primary = fight["primary_winning_encounter_id"] if fight else None
        if primary is not None:
            row = conn.execute(
                _SQL["select_primary_winning_kill"].format(player_count_sql=_PLAYER_COUNT_SQL), (primary, world)
            ).fetchone()
            if row is not None:
                rows = [dict(row)]
                _classify_rows(conn, rows)
                gated = _gate_row(rows[0])
                if gated is not None:
                    d, scope = gated
                    combatants = parses_db.get_combatants_for_encounter(conn, d["id"])  # every column
                    new_kill, new_excluded = _finish_kill(
                        _kill_dict(d, scope, combatants),
                        uploaded_by=d.get("uploaded_by"),
                        lock=_era_lock_for(world),
                        zone_xpac=_zone_expansion_map(),
                        hostiles=[c for c in combatants if not c.get("ally")],
                        reference=_DAMAGE_REFERENCE_BY_WORLD.get(world, {}),
                    )
    finally:
        conn.close()
    stale_ids = member_ids | ({primary} if primary is not None else set())
    kept = [k for k in kills if k["id"] not in stale_ids]
    if new_kill is not None:
        kept.append(new_kill)
        kept.sort(key=lambda k: k["started_at"], reverse=True)
    rankings_cache.set(key, kept)
    RANKINGS_KILLS_DATASET_SIZE.labels(world=world).set(len(kept))
    excluded = [e for e in _EXCLUDED_BY_WORLD.get(world, []) if e["id"] not in stale_ids]
    if new_excluded is not None:
        excluded.append(new_excluded)
    _EXCLUDED_BY_WORLD[world] = excluded


def _encounter_world_and_fight(encounter_id: int) -> tuple[str, int] | None:
    conn = parses_db.init_db()
    try:
        row = conn.execute("SELECT world, fight_id FROM encounters WHERE id = %s", (encounter_id,)).fetchone()
    finally:
        conn.close()
    if row is None or row["fight_id"] is None:
        return None
    return row["world"], row["fight_id"]


async def sync_encounter(encounter_id: int) -> None:
    """After an upload lands or changes: bring its fight's kill in the cached
    dataset up to date without a full rebuild. Never raises (background)."""
    try:
        target = await run_sync(_encounter_world_and_fight, encounter_id)
        if target is None:
            return
        world, fight_id = target
        await run_sync(_sync_fight_sync, world, fight_id)
    except Exception as exc:
        _log.warning("[rankings] incremental sync failed for encounter %s: %s", encounter_id, exc)


def _rebuild_kills(world: str) -> list[dict]:
    """Unconditionally rebuild and store the kills list for ``world``.

    Never reads the cache first: the stale entry must stay servable for the
    whole multi-minute rebuild (``TTLCache.get`` would evict it, and every
    visitor during the rebuild would then block on the shared build)."""
    kills = _load_primary_boss_kills(world)
    rankings_cache.set(f"{_KILLS_KEY}:{world}", kills)
    return kills


def _cached_kills(world: str | None = None) -> list[dict]:
    """Return a FRESH cached boss-kill list for ``world`` (defaults to
    current_world() when called inside a request context), rebuilding when
    the entry is missing or stale. The cache key is per-world so each
    server's leaderboard is independently cached."""
    effective_world = world or current_server().world
    cached, is_stale = rankings_cache.get_stale(f"{_KILLS_KEY}:{effective_world}")
    if cached is not None and not is_stale:
        return cached
    return _rebuild_kills(effective_world)


def benchmarks_for_boss(boss_title: str, world: str | None = None) -> dict[str, tuple[dict[str, float], float]]:
    """Best encDPS and encHPS achieved per class, and overall, for a boss across
    all primary winning kills (the rankings dataset). Lets the parse page colour
    each combatant's encDPS/encHPS by where it sits among their class for that
    boss (class leader = 100%), and flag the all-class best. Returns
    {"dps": ({class: best}, overall), "hps": ({class: best}, overall)}.

    ``world`` defaults to current_world() — pass explicitly when calling from
    a thread where the contextvar may not be propagated.

    CACHE-ONLY (peek): this rides the parse-detail read path, and a cold
    kills cache must never trigger the multi-minute rebuild inline here. An
    empty benchmark overlay until the (prewarmed/SWR-refreshed) cache fills
    is the intended degradation."""
    dps_by_class: dict[str, float] = {}
    hps_by_class: dict[str, float] = {}
    dps_overall = 0.0
    hps_overall = 0.0
    kills = rankings_cache.peek(f"{_KILLS_KEY}:{world or current_server().world}") or []
    for k in kills:
        if k["title"] != boss_title:
            continue
        for c in k["combatants"]:
            if not _is_player_combatant(c) or not c.get("cls"):
                continue
            cls = c["cls"]
            dps = c.get("encdps") or 0.0
            hps = c.get("enchps") or 0.0
            if dps > dps_by_class.get(cls, 0.0):
                dps_by_class[cls] = dps
            dps_overall = max(dps_overall, dps)
            if hps > hps_by_class.get(cls, 0.0):
                hps_by_class[cls] = hps
            hps_overall = max(hps_overall, hps)
    return {"dps": (dps_by_class, dps_overall), "hps": (hps_by_class, hps_overall)}


class RankingRow(BaseModel):
    kind: str  # "character" | "guild"
    encounter_id: int
    percentile: int
    size: int
    started_at: int
    # character rows
    name: str | None = None
    guild_name: str | None = None
    level: int | None = None
    cls: str | None = None
    score: float | None = None
    # guild rows (Speed)
    duration_s: int | None = None
    # ilvl: the character's snapshot for character rows; the raid average for guild rows
    ilvl: float | None = None


class RankingsResponse(BaseModel):
    rows: list[RankingRow]
    classes: list[str]
    total: int


_kills_build_tasks: dict[str, asyncio.Task] = {}


def _kills_build_task(world: str) -> asyncio.Task:
    """ONE shared rebuild task per world. The startup prewarm, stale
    background refreshes and cold-cache requests all await the same task, so
    no path can start a second competing multi-minute rebuild."""
    task = _kills_build_tasks.get(world)
    if task is None or task.done():

        async def _build() -> list[dict]:
            try:
                return await run_sync(_rebuild_kills, world)
            finally:
                _kills_build_tasks.pop(world, None)

        task = asyncio.create_task(_build())
        _kills_build_tasks[world] = task
    return task


async def _kills_background_refresh(world: str) -> None:
    """Warm/refresh the per-world kills cache off the request path."""
    try:
        await asyncio.shield(_kills_build_task(world))
    except Exception as exc:
        _log.warning("[rankings] background kills refresh failed for %s: %s", world, exc)


async def _kills_swr(world: str) -> list[dict]:
    """Stale-while-revalidate kills for the async endpoints: serve whatever
    the cache holds (fresh, or stale up to the cache's max_age) instantly
    and refresh in the background — a leaderboard a minute or two behind
    beats a visitor staring at "Loading…" while the full parses scan runs.

    A completely cold cache awaits the SHARED per-world build (the same
    task the startup prewarm runs). asyncio.shield keeps a navigation-
    aborted request (the browser cancels the fetch when the user switches
    zones) from cancelling the build everyone else is awaiting."""
    kills, is_stale = rankings_cache.get_stale(f"{_KILLS_KEY}:{world}")
    if kills is None:
        return await asyncio.shield(_kills_build_task(world))
    if is_stale:
        asyncio.create_task(_kills_background_refresh(world))
    return kills


async def prewarm_rankings_kills() -> None:
    """Startup lifespan task: build every registered world's kills cache so
    the first /rankings visitor after a deploy never pays the scan."""
    from backend.server.db.servers import store as servers_db  # noqa: PLC0415 — local: avoid import cycle

    try:
        worlds = [row["world"] for row in await asyncio.to_thread(servers_db.list_servers_sync)]
    except Exception as exc:
        _log.warning("[rankings] prewarm skipped — registry unavailable: %s", exc)
        return
    for world in worlds:
        await _kills_background_refresh(world)
    _log.info("[rankings] kills cache prewarmed for %d world(s)", len(worlds))


@router.get("/rankings/filters")
@limiter.limit("60/minute")
async def get_ranking_filters(request: Request) -> dict:
    """The dropdown tree: the curated zones catalogue alone (cached for the
    process lifetime), so it never waits on the kills scan."""
    _require_user(request)
    return _build_filters()


@router.get("/rankings/excluded")
@limiter.limit("30/minute")
async def rankings_excluded(request: Request) -> dict:
    """Admin report: kills the cut-parse gate kept off the boards on the
    last rebuild, with the missing named and the uploader — 'who to talk
    to' when someone runs ACT with end-encounter-on-death enabled."""
    from backend.server.auth_deps import require_admin  # noqa: PLC0415 — local, matches module style

    require_admin(request)
    world = current_world()
    await _kills_swr(world)  # make sure the report reflects a current rebuild
    return {"world": world, "excluded": _EXCLUDED_BY_WORLD.get(world, [])}


@router.get("/rankings", response_model=RankingsResponse)
@limiter.limit("60/minute")
async def get_rankings(
    request: Request,
    size: str,
    zone: str,
    boss: str,
    metric: str,
    class_name: str | None = Query(None, alias="class"),
) -> RankingsResponse:
    _require_user(request)
    if size not in _SCOPES:
        raise HTTPException(status_code=400, detail="size must be 'raid' or 'group'")
    if metric not in ("dps", "hps", "speed", "guild_dps"):
        raise HTTPException(status_code=400, detail="metric must be 'dps', 'hps', 'speed' or 'guild_dps'")
    if metric == "guild_dps" and size != "raid":
        # Dungeons run with mixed-guild groups — guild attribution there is
        # meaningless (same reasoning as the per-character dungeon Speed).
        raise HTTPException(status_code=400, detail="guild_dps is a raid metric")

    # Resolve world in the async handler (contextvar is set here); do NOT read
    # current_world() inside the executor thread — contextvars don't cross threads.
    world = current_world()
    kills = await _kills_swr(world)

    if metric == "guild_dps":
        rows = _build_guild_dps_board(kills, size=size, zone=zone, boss=boss)
        _apply_percentiles(rows, score_key="score", higher_better=True)
        classes = []
    elif metric == "speed":
        if size == "group":
            rows = _build_speed_board_character(kills, zone=zone, boss=boss)
        else:
            rows = _build_speed_board(kills, size=size, zone=zone, boss=boss)
        _apply_percentiles(rows, score_key="duration_s", higher_better=False)
        classes: list[str] = []
    else:
        rows, classes = _build_character_board(kills, size=size, zone=zone, boss=boss, metric=metric)
        if class_name:
            members = _ARCHETYPE_CLASSES.get(class_name)
            if members is not None:
                rows = [r for r in rows if r["cls"] in members]
            else:
                rows = [r for r in rows if r["cls"] == class_name]
        _apply_percentiles(rows, score_key="score", higher_better=True)

    return RankingsResponse(
        rows=[RankingRow(**r) for r in rows],
        classes=classes,
        total=len(rows),
    )
