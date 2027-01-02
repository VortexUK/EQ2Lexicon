"""Guild progression board: who killed each raid boss of an expansion first.

``GET /api/rankings/progression?xpac=<short>`` (login required, like the
rankings) scores every guild on its FIRST successful kill of each raid boss
in the expansion, by how many whole HOURS after the server-first kill it
came:

    h      = floor((guild_first - server_first) / 3600), capped at DECAY_DAYS * 24
    points = round(top - (top - floor) * ln(1 + h / 24) / ln(1 + DECAY_DAYS))

so the server first scores ``top`` (100), an hour behind 99, a day behind
87, and the curve flattens at ``floor`` (50) from day 14. Timestamps stay
epoch seconds throughout: ``place`` and ``server_first`` compare exact
seconds. A guild's total is the sum over the bosses it has killed; ties go
to the guild that reached its total first, then by name. A guild that has
a first kill of every boss in a raid zone's current list has CLEARED it
(``zone_clears``: the latest of those kills, placed against the other
guilds' clears); clears carry no points.

``scoring=place`` is the alternative system, chosen per request (the
time-based one above is the default): a boss is worth ``top`` to the
first guild to kill it and a tenth of ``top`` less for each place after,
never less than a tenth of ``top`` (100, 90, 80 ... 10, 10). Everything
else (what counts, ties, clears) is the same in both.

What counts as a kill:

* **Raid bosses** come from the rankings kills dataset
  (``rankings._kills_swr``): raid-scope kills (7+ players) of a curated
  encounter in a zone typed ``raid_x4`` of the expansion (x2 raids keep
  their per-boss rankings but are not on this board).
  Guildless kills are ignored entirely and never start the clock. Guilds
  are matched on their lowercased, trimmed name.
* **Specials** are bosses a curator adds per server (contested bosses and
  other named mobs the rankings never rank), each with its own top/floor.
  A special counts from uploaded parses (the ranking upload of every fight
  whose ``title_key`` is ``boss_key(name)``, guilded, 7+ players) fought
  in a zone the catalogue places in the special's expansion, and, when
  that expansion is the server's current one with a known start
  (``rankings._era_lock_for``), started at or after that start
  (``_special_parse_kill_counts``). A special whose name is (or has since
  become) a curated mob or encounter name is "shadowed": the board ignores
  it, since that boss ranks as itself, and adding one is refused.
* **Manual kills** (``parses.progression_manual_kills``) of a special or a
  listed raid boss, recorded by a curator or written by approving an
  officer's submission. When a guild has a parse and a manual kill of the
  same boss, the earlier wins (``encounter_id`` is null when the manual one
  does). A manual kill of a boss no longer listed is ignored.

Kill submissions: a guild officer or leader (``guild._officer_chars``
logic, served from the roster cache and census store, never Census)
submits a kill for their own guild with 1 to 4 screenshots
(``POST /api/rankings/progression/submissions``). Screenshots are
re-encoded on upload (WebP, at most 1920 px a side, metadata stripped)
and stored in the database; the retention sweep (``parses/cleanup.py``)
deletes them IMAGE_RETENTION_AFTER_DECISION_S (90 days) after the
decision, and purges undecided submissions SUBMISSION_RETENTION_DAYS (90)
after they were submitted or last reopened.

Curator routes (``require_progression_curator``: the ``progression_curator``
role's ``curate_progression`` capability, admins pass; the paths kept their
``/api/admin/`` prefix from when they were admin-only), every write audited:
``GET /api/admin/progression/specials``,
``POST /api/admin/progression/specials/{id}/kills`` and
``POST /api/admin/progression/kills`` (one row per guild per target: the
same guild again replaces it), ``GET /api/admin/progression/kills``,
``DELETE /api/admin/progression/kills/{id}``, and the submission queue
``GET /api/admin/progression/submissions``,
``GET .../submissions/{id}/images/{image_id}``,
``POST .../submissions/{id}/approve`` and ``.../reject``. A curator who
is not an admin may not decide, record or remove for a guild one of their
approved characters is in (``Conflict``; unresolvable guilds refuse all).
Adding and removing a special (``POST /api/admin/progression/specials``,
``DELETE .../specials/{id}``) is admin-only.

Nothing a curator removes is lost: specials and manual kills are
soft-deleted (``deleted_at``), a re-recorded kill soft-deletes the row it
replaces, and only admins (``require_admin``) can list removed rows,
restore them, reopen a decided submission (an approval's own kill, its
``kill_id``, is removed with it, and the guild's earlier kill it replaced,
``replaced_kill_id``, comes back when nothing live took its place) and
read the activity log. Approve, restore and reopen refuse a target that
is no longer on the list (409). Every change
writes a ``progression_activity`` row in the same transaction as the
change itself (``_activity``), so a change and its log row commit or roll
back together.

The built board is cached per world and expansion for ``_BOARD_TTL_S``;
curator writes drop the world's entries and bump its generation, and a
build that started before a write does not store its result. The raid boss and zone lists are
per-process LRUs cleared by ``rankings.invalidate_zones_cache``. Tables:
migration ``0029_parses_progression_specials.sql``; the role:
``0030_users_progression_curator.sql``. Not to be confused with
``api/progression.py`` (Census quest progression).
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Annotated, Any

import psycopg.errors
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from PIL import Image, ImageOps
from pydantic import AfterValidator, BaseModel, Field, StringConstraints, model_validator

from backend.census.store import store as census_store
from backend.eq2db.zones import catalogue as zones_db
from backend.server import db as users_db
from backend.server.api import guild as guild_api
from backend.server.api import rankings
from backend.server.api.parses.list import _PLAYER_COUNT_SQL
from backend.server.auth_deps import is_admin, require_admin, require_progression_curator
from backend.server.auth_deps import require_user_session as _require_user
from backend.server.cache import character_cache
from backend.server.core.audit_log import audit_log
from backend.server.core.cache_keys import char_cache_key
from backend.server.core.executor import run_sync
from backend.server.core.session_user import SessionUser
from backend.server.limiter import limiter, session_user_rate_key
from backend.server.parses.boss import boss_key
from backend.server.parses.db import store as parses_db
from backend.server.server_context import current_server, current_world
from backend.sql_loader import load_sql

_SQL = load_sql(__file__)

_log = logging.getLogger(__name__)

router = APIRouter(tags=["raid-progression"])

#: Points for the server-first kill (and anything less than an hour behind).
TOP = 100
#: Points for a kill DECAY_DAYS or more days behind the server first.
FLOOR = 50
#: Days after which a kill scores FLOOR.
DECAY_DAYS = 14
#: The same cap in the scoring step.
DECAY_HOURS = DECAY_DAYS * 24

_HOUR_S = 3600
_DAY_S = 86400
#: The rankings' raid scope: more players than the group maximum.
_RAID_MIN_PLAYERS = rankings._SCOPES["group"][1] + 1

#: Built boards, {(world, expansion): (monotonic time, payload)}.
_BOARD_TTL_S = 60
_board_cache: dict[tuple[str, str, str], tuple[float, dict]] = {}

# Input bounds.
_NAME_MAX = 100
_GUILD_MAX = 64
_NOTE_MAX = 300
_POINTS_MAX = 10000
_EARLIEST_KILL = 1420070400  # 2015-01-01T00:00:00Z

# Submissions and their screenshots.
_SUBMISSION_STATUSES = ("pending", "approved", "rejected")
#: Undecided submissions are purged this long after they were submitted (or
#: last reopened), so a pending one never loses its screenshots sooner than
#: a decided one does.
SUBMISSION_RETENTION_DAYS = 90
_MAX_IMAGES = 4
#: Per-file cap. The app's raw request-body cap (BodySizeLimitMiddleware,
#: 12 MiB) must hold four of these plus the form overhead, so it is 3 MB,
#: not more; a larger whole request is refused there with 413 anyway.
MAX_RAW_IMAGE_BYTES = 3_000_000
_MAX_SOURCE_SIDE = 10000  # header-checked before any pixel decode
_MAX_SOURCE_PIXELS = 20_000_000  # well inside Pillow's own bomb guard
_IMAGE_BOX = 1920
_WEBP_QUALITY = 80
#: The only decoders Pillow may pick (Image.open's ``formats``).
_ALLOWED_SOURCE_FORMATS = ("PNG", "JPEG", "GIF", "WEBP", "BMP")
_APPROVED_NOTE = "Approved submission"
#: How long a decided submission keeps its screenshots, in seconds (the
#: owner's choice: 90 days). The retention sweep
#: (``purge_decided_images_sync``) deletes them once ``decided_at`` + this
#: has passed. 0 deletes them in the decision's own transaction.
IMAGE_RETENTION_AFTER_DECISION_S = 90 * 86400

_OWN_GUILD_DECIDE = "You cannot decide a submission from your own guild."
_OWN_GUILD_KILLS = "You cannot record or remove kills for your own guild."


# ---------------------------------------------------------------------------
# Scoring (pure)
# ---------------------------------------------------------------------------


#: The scoring systems a board can be asked for; the first is the default.
SCORING_MODES = ("time", "place")
#: Place scoring: each place after the first loses a 1/PLACE_STEPS share of
#: ``top``, and no kill scores less than one share (100, 90 ... 10, 10).
PLACE_STEPS = 10


def scoring_mode(value: str | None) -> str:
    """The scoring system a request asked for; anything unknown is the default."""
    wanted = (value or "").strip().lower()
    return wanted if wanted in SCORING_MODES else SCORING_MODES[0]


def points_for_place(place: int, top: int = TOP) -> int:
    """Points for being the ``place``-th guild (1 = server first) to kill a boss."""
    step = max(1, top // PLACE_STEPS)
    return max(top - step * (max(1, int(place)) - 1), step)


def points_for_hours(hours: int, top: int = TOP, floor: int = FLOOR) -> int:
    """Points for a first kill ``hours`` whole hours after the server first."""
    h = max(0, min(int(hours), DECAY_HOURS))
    return int(round(top - (top - floor) * math.log1p(h / 24) / math.log1p(DECAY_DAYS)))


#: The board's two waves of zones, in order: the zones an expansion launched
#: with and its mid-content update. A zone's wave is its /raids lane: the
#: category whose name reads "Mid Content" (any spacing or hyphen) is mid,
#: every other category and the uncategorised lane are launch.
WAVES = ("launch", "mid")
WAVE_LABELS = {"launch": "Launch", "mid": "Mid content"}
#: The bonus for clearing every zone of a wave: this for the first guild,
#: then the kill rules (by time: half of it from day DECAY_DAYS; by place:
#: a tenth less per place, never under a tenth).
CLEAR_BONUS_TOP = {"launch": 200, "mid": 100}


def wave_of(category: str | None) -> str:
    """The wave of a zone in the /raids lane ``category`` (None = the
    uncategorised lane)."""
    key = "".join(ch for ch in (category or "").lower() if ch.isalpha())
    return "mid" if key in ("midcontent", "mid") else "launch"


def clear_bonus_floor(top: int, scoring: str) -> int:
    """The least a clear bonus of ``top`` can score under ``scoring``."""
    return max(1, top // PLACE_STEPS) if scoring == "place" else top // 2


#: One kill candidate: (target key, boss, zone, special, top, floor, guild,
#: killed_at, encounter_id). The target key is ("raid", zone, boss) or
#: ("special", special id); encounter_id is None for a manual kill.
_Event = tuple[Any, str, str | None, bool, int, int, str, int, int | None]


def target_key(special_id: int | None, zone: str | None, boss: str | None) -> tuple:
    """The key ``counted_kills`` files a target under."""
    return ("special", special_id) if special_id is not None else ("raid", zone, boss)


def _collect_events(
    kills: Iterable[dict],
    bosses: Iterable[tuple[str, str]],
    specials: Iterable[dict],
    special_parse_kills: Iterable[dict],
    manual_kills: Iterable[dict],
    manual_boss_kills: Iterable[dict],
) -> list[_Event]:
    """Every guilded kill of a listed boss or a known special, earliest
    first; at the same second a parse beats a manual record so the kill
    keeps its link."""
    boss_set = set(bosses)
    special_by_id = {s["id"]: s for s in specials}
    events: list[_Event] = []
    for k in kills:
        if k.get("scope") != "raid" or (k.get("zone"), k.get("title")) not in boss_set:
            continue
        guild = (k.get("guild_name") or "").strip()
        if guild:
            events.append(
                (
                    target_key(None, k["zone"], k["title"]),
                    k["title"],
                    k["zone"],
                    False,
                    TOP,
                    FLOOR,
                    guild,
                    int(k["started_at"]),
                    k["id"],
                )
            )
    for k in manual_boss_kills:
        guild = (k.get("guild_name") or "").strip()
        if guild and (k.get("zone"), k.get("boss")) in boss_set:
            events.append(
                (
                    target_key(None, k["zone"], k["boss"]),
                    k["boss"],
                    k["zone"],
                    False,
                    TOP,
                    FLOOR,
                    guild,
                    int(k["killed_at"]),
                    None,
                )
            )
    for source in (special_parse_kills, manual_kills):
        for k in source:
            special = special_by_id.get(k["special_id"])
            guild = (k.get("guild_name") or "").strip()
            if special is None or not guild:
                continue
            events.append(
                (
                    target_key(special["id"], None, None),
                    special["name"],
                    None,
                    True,
                    int(special["points_top"]),
                    int(special["points_floor"]),
                    guild,
                    int(k["killed_at"]),
                    k.get("encounter_id"),
                )
            )
    events.sort(key=lambda e: (e[7], e[8] is None, e[8] or 0))
    return events


def _first_kills(events: list[_Event]) -> dict[tuple[Any, str], _Event]:
    """{(target key, guild key): the guild's earliest kill of the target}."""
    firsts: dict[tuple[Any, str], _Event] = {}
    for e in events:
        firsts.setdefault((e[0], e[6].lower()), e)
    return firsts


def counted_kills(
    kills: Iterable[dict],
    bosses: Iterable[tuple[str, str]],
    specials: Iterable[dict] = (),
    special_parse_kills: Iterable[dict] = (),
    manual_kills: Iterable[dict] = (),
    manual_boss_kills: Iterable[dict] = (),
) -> dict[Any, dict[str, dict]]:
    """{target key: {guild key: kill}}: the first kill the board counts for
    each guild and target, from the same inputs and gates as
    ``build_board``. A kill is ``{guild_name, boss, zone, special,
    killed_at, encounter_id, source}`` (source "parse" or "manual"). No
    I/O."""
    out: dict[Any, dict[str, dict]] = {}
    events = _collect_events(kills, bosses, specials, special_parse_kills, manual_kills, manual_boss_kills)
    for (target, guild_key), e in _first_kills(events).items():
        out.setdefault(target, {})[guild_key] = {
            "guild_name": e[6],
            "boss": e[1],
            "zone": e[2],
            "special": e[3],
            "killed_at": e[7],
            "encounter_id": e[8],
            "source": "parse" if e[8] is not None else "manual",
        }
    return out


def build_board(
    kills: Iterable[dict],
    bosses: Iterable[tuple[str, str]],
    specials: Iterable[dict] = (),
    special_parse_kills: Iterable[dict] = (),
    manual_kills: Iterable[dict] = (),
    manual_boss_kills: Iterable[dict] = (),
    scoring: str = "time",
    waves: Mapping[str, str] | None = None,
) -> list[dict]:
    """The ranked guild rows for one expansion. No I/O.

    ``scoring`` picks what ``points`` (per kill and per guild) and the
    ranking use: "time" or "place". Every kill carries both values as
    ``points_time`` and ``points_place``.

    ``waves`` maps each zone to its wave ("launch" or "mid"; a listed zone
    missing from it is launch). A guild that has cleared every zone of a
    wave earns that wave's clear bonus (``CLEAR_BONUS_TOP``, scored like a
    kill from the first such clear), added to ``points`` and listed under
    ``wave_clears``. None means no bonuses.

    ``kills``: rankings kill dicts (``id``, ``title``, ``zone``,
    ``guild_name``, ``started_at``, ``scope``). ``bosses``: the expansion's
    raid bosses as (canonical zone, encounter name), in zone order.
    ``specials``: the expansion's specials (``id``, ``name``,
    ``points_top``, ``points_floor``). ``special_parse_kills``:
    ``special_id``, ``guild_name``, ``killed_at``, ``encounter_id``.
    ``manual_kills``: ``special_id``, ``guild_name``, ``killed_at``.
    ``manual_boss_kills``: ``zone``, ``boss``, ``guild_name``,
    ``killed_at``."""
    boss_list = list(bosses)
    events = _collect_events(kills, boss_list, specials, special_parse_kills, manual_kills, manual_boss_kills)
    firsts = _first_kills(events)

    # Each boss's first kills in order: place 1 is the server first. Guilds
    # tied to the second are placed by name.
    by_boss: dict[Any, list[tuple[str, tuple]]] = {}
    for (boss, guild_key), e in firsts.items():
        by_boss.setdefault(boss, []).append((guild_key, e))

    guilds: dict[str, dict] = {}
    for placed in by_boss.values():
        placed.sort(key=lambda ge: (ge[1][7], ge[0]))
        server_first = placed[0][1][7]
        for place, (guild_key, e) in enumerate(placed, start=1):
            _, name, zone, special, top, floor, guild, killed_at, encounter_id = e
            behind_s = killed_at - server_first
            row = guilds.get(guild_key)
            if row is None:
                row = guilds[guild_key] = {"guild_name": guild, "_first": killed_at, "kills": []}
            elif killed_at < row["_first"]:
                row["guild_name"], row["_first"] = guild, killed_at
            by_time = points_for_hours(behind_s // _HOUR_S, top, floor)
            by_place = points_for_place(place, top)
            row["kills"].append(
                {
                    "boss": name,
                    "zone": zone,
                    "special": special,
                    "killed_at": killed_at,
                    "behind_s": behind_s,
                    "place": place,
                    "points": by_place if scoring == "place" else by_time,
                    "points_time": by_time,
                    "points_place": by_place,
                    "server_first": place == 1,
                    "encounter_id": encounter_id,
                }
            )

    clears = _zone_clears(guilds, boss_list)
    wave_clears = _wave_clears(clears, {z for z, _ in boss_list}, waves, scoring) if waves is not None else {}

    out: list[dict] = []
    for guild_key, row in guilds.items():
        row["kills"].sort(key=lambda x: (x["killed_at"], x["boss"]))
        zone_kills: dict[str, int] = {}
        for x in row["kills"]:
            if not x["special"]:
                zone_kills[x["zone"]] = zone_kills.get(x["zone"], 0) + 1
        bonuses = wave_clears.get(guild_key, {})
        out.append(
            {
                "guild_name": row["guild_name"],
                "points": sum(x["points"] for x in row["kills"]) + sum(b["points"] for b in bonuses.values()),
                "bosses_killed": len(row["kills"]),
                "server_firsts": sum(1 for x in row["kills"] if x["server_first"]),
                "zone_kills": zone_kills,
                "zone_clears": clears.get(guild_key, {}),
                "wave_clears": bonuses,
                "specials_killed": sum(1 for x in row["kills"] if x["special"]),
                "kills": row["kills"],
                "_last": row["kills"][-1]["killed_at"],
            }
        )
    out.sort(key=lambda r: (-r["points"], r["_last"], r["guild_name"].lower()))
    return [{"rank": i, **{k: v for k, v in r.items() if k != "_last"}} for i, r in enumerate(out, start=1)]


def _zone_clears(guilds: dict[str, dict], bosses: list[tuple[str, str]]) -> dict[str, dict[str, dict]]:
    """{guild key: {zone: {cleared_at, place, behind_s}}} for every zone a
    guild has a first kill of every listed boss of. The clear time is the
    latest of those kills; place 1 is the first guild to clear, ties by
    guild name. Zones keep the boss list's order."""
    zone_bosses: dict[str, set[str]] = {}
    for zone, boss in bosses:
        zone_bosses.setdefault(zone, set()).add(boss)

    by_zone: dict[str, list[tuple[int, str]]] = {}
    for guild_key, row in guilds.items():
        killed: dict[str, dict[str, int]] = {}
        for x in row["kills"]:
            if not x["special"]:
                killed.setdefault(x["zone"], {})[x["boss"]] = x["killed_at"]
        for zone, needed in zone_bosses.items():
            got = killed.get(zone, {})
            if needed and needed <= got.keys():
                by_zone.setdefault(zone, []).append((max(got[b] for b in needed), guild_key))

    out: dict[str, dict[str, dict]] = {}
    for zone in zone_bosses:
        placed = sorted(by_zone.get(zone, []))
        for place, (cleared_at, guild_key) in enumerate(placed, start=1):
            out.setdefault(guild_key, {})[zone] = {
                "cleared_at": cleared_at,
                "place": place,
                "behind_s": cleared_at - placed[0][0],
            }
    return out


def _wave_clears(
    clears: dict[str, dict[str, dict]], zones: set[str], waves: Mapping[str, str], scoring: str
) -> dict[str, dict[str, dict]]:
    """{guild key: {wave: {cleared_at, place, behind_s, points, points_time,
    points_place}}} for every wave a guild has cleared every zone of
    (``zones``: the zones with bosses; a zone missing from ``waves`` is
    launch). The wave's clear time is the latest of its zone clears; place
    1 is the first guild, ties by guild key; the bonus is the wave's
    ``CLEAR_BONUS_TOP`` scored like a kill."""
    wave_zones: dict[str, set[str]] = {}
    for zone in zones:
        wave_zones.setdefault(waves.get(zone, "launch"), set()).add(zone)

    out: dict[str, dict[str, dict]] = {}
    for wave in WAVES:
        needed = wave_zones.get(wave)
        if not needed:
            continue
        placed = sorted(
            (max(got[z]["cleared_at"] for z in needed), guild_key)
            for guild_key, got in clears.items()
            if needed <= got.keys()
        )
        top = CLEAR_BONUS_TOP[wave]
        for place, (cleared_at, guild_key) in enumerate(placed, start=1):
            behind_s = cleared_at - placed[0][0]
            by_time = points_for_hours(behind_s // _HOUR_S, top, clear_bonus_floor(top, "time"))
            by_place = points_for_place(place, top)
            out.setdefault(guild_key, {})[wave] = {
                "cleared_at": cleared_at,
                "place": place,
                "behind_s": behind_s,
                "points": by_place if scoring == "place" else by_time,
                "points_time": by_time,
                "points_place": by_place,
            }
    return out


def zone_entries(
    bosses: Iterable[tuple[str, str]], zone_order: Iterable[str], waves: Mapping[str, str] | None = None
) -> list[dict]:
    """``[{zone, bosses_total, bosses[, wave]}]`` for the zones that have
    bosses, in ``zone_order`` (any zone missing from it goes last, by name);
    each zone's bosses keep the order they come in. With ``waves`` (zone to
    wave), each entry carries its ``wave`` (launch when unmapped). No I/O."""
    by_zone: dict[str, list[str]] = {}
    for zone, boss in bosses:
        by_zone.setdefault(zone, []).append(boss)
    order = [z for z in dict.fromkeys(zone_order) if z in by_zone]
    listed = set(order)
    order += sorted(z for z in by_zone if z not in listed)
    out = [{"zone": z, "bosses_total": len(by_zone[z]), "bosses": by_zone[z]} for z in order]
    if waves is not None:
        for entry in out:
            entry["wave"] = waves.get(entry["zone"], "launch")
    return out


def wave_entries(zones: Iterable[dict]) -> list[dict]:
    """``[{key, label, zones}]`` for the waves the ``zone_entries`` fall
    in, in wave order; a wave with no zone is left out."""
    by_wave: dict[str, list[str]] = {}
    for z in zones:
        by_wave.setdefault(z.get("wave", "launch"), []).append(z["zone"])
    return [{"key": w, "label": WAVE_LABELS[w], "zones": by_wave[w]} for w in WAVES if w in by_wave]


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _raid_bosses_by_expansion() -> tuple[tuple[str, str, str], ...]:
    """(expansion_short, canonical zone, encounter name) for every curated
    encounter of a ``raid_x4`` zone, in each zone's encounter
    order. Per-process; cleared by ``rankings.invalidate_zones_cache`` on
    curator edits."""
    conn = zones_db.init_db()
    try:
        rows = conn.execute(_SQL["list_raid_bosses_by_expansion"]).fetchall()
    finally:
        conn.close()
    return tuple((r["expansion_short"], r["zone"], r["encounter_name"]) for r in rows)


@lru_cache(maxsize=1)
def _raid_zones_by_expansion() -> tuple[tuple[str, str, str], ...]:
    """(expansion_short, zone, wave) for every ``raid_x4`` zone with
    a curated roster, in display order: featured zones as the /raids lanes
    order them (uncategorised lane, then categories, then position), then
    the rest by name. The wave is ``wave_of`` the zone's lane category.
    Cleared with the boss list."""
    conn = zones_db.init_db()
    try:
        rows = conn.execute(_SQL["list_raid_zones_ordered"]).fetchall()
    finally:
        conn.close()
    return tuple((r["expansion_short"], r["zone"], wave_of(r["category"])) for r in rows)


def _expansion_zones(expansion: str) -> tuple[list[str], dict[str, str]]:
    """The expansion's board zones in order, and each zone's wave."""
    listed = [(zone, wave) for xpac, zone, wave in _raid_zones_by_expansion() if xpac == expansion]
    return [zone for zone, _ in listed], dict(listed)


@lru_cache(maxsize=1)
def _raid_expansions() -> tuple[dict, ...]:
    """``{short, name}`` of every expansion with a ``raid_x4`` zone that
    has a curated roster, newest first: the board's selector. Cleared with
    the boss list."""
    conn = zones_db.init_db()
    try:
        rows = conn.execute(_SQL["list_raid_expansions"]).fetchall()
    finally:
        conn.close()
    return tuple({"short": r["expansion_short"], "name": r["expansion_name"] or r["expansion_short"]} for r in rows)


@lru_cache(maxsize=1)
def _curated_encounter_keys() -> frozenset[str]:
    """``boss_key`` of every curated encounter NAME. Fights of a multi-mob
    encounter key on the encounter's name (``fights.fight_title_key``), which
    ``rankings.curated_encounter`` (a mob lookup) does not see."""
    boss_index, _, _, _ = rankings._cached_zones_data()
    return frozenset(boss_key(enc) for pairs in boss_index.values() for _, enc in pairs)


def is_shadowed(name: str) -> bool:
    """True when a special's name is (now) a curated mob or encounter name:
    its fights rank as that curated boss, so the special must not count
    them a second time."""
    return rankings.curated_encounter(name, None) is not None or boss_key(name) in _curated_encounter_keys()


#: Bumped on every write and zones change; a board build only caches its
#: result if the generation is the one it started with, so a build that
#: raced a write never stores the stale board.
_board_generation: dict[str, int] = {}
_zones_generation = 0


def _generation(world: str) -> tuple[int, int]:
    return _zones_generation, _board_generation.get(world, 0)


def on_zones_changed() -> None:
    """Hook for ``rankings.invalidate_zones_cache``: the boss and zone lists
    and every built board may be out of date."""
    global _zones_generation
    _zones_generation += 1
    _raid_bosses_by_expansion.cache_clear()
    _raid_zones_by_expansion.cache_clear()
    _raid_expansions.cache_clear()
    _curated_encounter_keys.cache_clear()
    _board_cache.clear()


def _invalidate_board(world: str) -> None:
    _board_generation[world] = _board_generation.get(world, 0) + 1
    for key in list(_board_cache):
        if key[0] == world:
            _board_cache.pop(key, None)


def _find_raid_boss(zone: str, boss: str) -> tuple[str, str] | None:
    """The canonical (zone, encounter) of a listed raid boss, matched
    case-insensitively, in any expansion."""
    z, b = zone.strip().lower(), boss.strip().lower()
    for _, lz, lb in _raid_bosses_by_expansion():
        if lz.lower() == z and lb.lower() == b:
            return lz, lb
    return None


def _special_parse_kill_counts(row: dict, special: dict, lock: tuple[str, int] | None) -> bool:
    """Whether a special's parse kill belongs to the special's expansion:
    the fight's zone (canonicalised through the zones catalogue's names and
    aliases) must be a zone of that expansion, an unknown zone never counts,
    and when the special is in the server's current expansion and the
    server's start of it is known (the rankings' era lock), the fight must
    have started at or after that start."""
    zone = (row.get("zone") or "").strip().lower()
    canonical = rankings._zone_canonical_map().get(zone)
    if canonical is None:
        return False
    xpac = rankings._zone_expansion_map().get(canonical.lower())
    if xpac is None or xpac.lower() != (special["expansion_short"] or "").lower():
        return False
    if lock is not None and lock[0].lower() == xpac.lower() and int(row["started_at"]) < lock[1]:
        return False
    return True


def _load_board_data(world: str, expansion: str | None) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """The expansion's specials for ``world`` (every expansion's when
    ``expansion`` is None; a special whose name is now a curated boss is
    left out, see ``is_shadowed``), their parse kills (7+ players, guilded,
    in the special's expansion: ``_special_parse_kill_counts``), their
    manual kills, and the world's manual raid-boss kills (``build_board``
    keeps the listed ones)."""
    conn = parses_db.init_db()
    try:
        boss_kills = [dict(r) for r in conn.execute(_SQL["list_manual_boss_kills"], (world,)).fetchall()]
        if expansion is None:
            specials = [dict(r) for r in conn.execute(_SQL["list_specials"], (world,)).fetchall()]
        else:
            specials = [
                dict(r) for r in conn.execute(_SQL["list_specials_for_expansion"], (world, expansion)).fetchall()
            ]
        specials = [s for s in specials if not is_shadowed(s["name"])]
        if not specials:
            return [], [], [], boss_kills
        by_key = {s["name_key"]: s["id"] for s in specials}
        by_id = {s["id"]: s for s in specials}
        rows = [
            dict(r)
            for r in conn.execute(
                _SQL["list_special_parse_kills"].format(player_count_sql=_PLAYER_COUNT_SQL), (world, list(by_key))
            ).fetchall()
        ]
        # Same lazy classification as the rankings loader, so an upload
        # whose combatants were never classified still counts its players.
        lock = None
        if rows:
            rankings._classify_rows(conn, rows)
            lock = rankings._era_lock_for(world)
        parse_kills = [
            {
                "special_id": by_key[r["title_key"]],
                "guild_name": r["guild_name"],
                "killed_at": int(r["started_at"]),
                "encounter_id": r["id"],
            }
            for r in rows
            if (r.get("player_count") or 0) >= _RAID_MIN_PLAYERS
            and r["title_key"] in by_key
            and _special_parse_kill_counts(r, by_id[by_key[r["title_key"]]], lock)
        ]
        manual = [
            dict(r)
            for r in conn.execute(
                _SQL["list_manual_kills_for_specials"], (world, [s["id"] for s in specials])
            ).fetchall()
        ]
    finally:
        conn.close()
    return specials, parse_kills, manual, boss_kills


def _build_board_sync(world: str, expansion: str, kills: list[dict], scoring: str = "time") -> dict:
    bosses = [(zone, enc) for xpac, zone, enc in _raid_bosses_by_expansion() if xpac == expansion]
    zone_order, waves = _expansion_zones(expansion)
    specials, parse_kills, manual, boss_kills = _load_board_data(world, expansion)
    zones = zone_entries(bosses, zone_order, waves)
    return {
        "bosses_total": len(bosses) + len(specials),
        "specials_total": len(specials),
        "zones": zones,
        "waves": wave_entries(zones),
        "specials": [{"name": s["name"]} for s in specials],
        "guilds": build_board(kills, bosses, specials, parse_kills, manual, boss_kills, scoring=scoring, waves=waves),
    }


def _counted_sync(world: str, kills: list[dict], expansion: str | None = None) -> dict[Any, dict[str, dict]]:
    """``counted_kills`` for ``world``: every expansion's listed bosses and
    specials, or one expansion's."""
    bosses = [(zone, enc) for xpac, zone, enc in _raid_bosses_by_expansion() if expansion in (None, xpac)]
    specials, parse_kills, manual, boss_kills = _load_board_data(world, expansion)
    return counted_kills(kills, bosses, specials, parse_kills, manual, boss_kills)


def _resolve_expansion(xpac: str | None) -> tuple[str | None, list[dict]]:
    """(expansion to show, the board's expansions: every one with a raid_x4
    zone, newest first). An unknown or missing ``xpac`` gives the
    default the rankings use: the server's current expansion when it has
    raids (short code or full name), else the newest."""
    expansions = [dict(e) for e in _raid_expansions()]
    wanted = (xpac or "").strip().lower()
    expansion = next((e["short"] for e in expansions if wanted and e["short"].lower() == wanted), None)
    if expansion is None:
        current = (current_server().current_xpac or "").strip().lower()
        expansion = next(
            (e["short"] for e in expansions if current and current in (e["short"].lower(), e["name"].lower())),
            expansions[0]["short"] if expansions else None,
        )
    return expansion, expansions


# ---------------------------------------------------------------------------
# Board route
# ---------------------------------------------------------------------------


@router.get("/rankings/progression")
@limiter.limit("60/minute")
async def get_progression_board(request: Request, xpac: str | None = None, scoring: str | None = None) -> dict:
    """The guild progression board for one expansion (default: the
    rankings' default expansion). An unknown ``xpac`` falls back to the
    default; the response's ``expansion`` says which one was used.
    ``scoring`` is "time" (default) or "place"; anything else is the
    default, and the response's ``scoring.mode`` says which was used."""
    _require_user(request)
    world = current_world()
    expansion, expansions = _resolve_expansion(xpac)
    mode = scoring_mode(scoring)
    rule: dict[str, Any] = {"mode": mode, "modes": list(SCORING_MODES), "top": TOP}
    if mode == "place":
        rule.update(floor=TOP // PLACE_STEPS, step_points=TOP // PLACE_STEPS)
    else:
        rule.update(floor=FLOOR, days=DECAY_DAYS, step="hour")
    rule["clear_bonus"] = {
        w: {"top": CLEAR_BONUS_TOP[w], "floor": clear_bonus_floor(CLEAR_BONUS_TOP[w], mode)} for w in WAVES
    }
    base = {"expansion": expansion, "expansions": expansions, "scoring": rule}
    if expansion is None:
        return {
            **base,
            "bosses_total": 0,
            "specials_total": 0,
            "zones": [],
            "waves": [],
            "specials": [],
            "guilds": [],
        }

    key = (world, expansion, mode)
    hit = _board_cache.get(key)
    if hit is not None and time.monotonic() - hit[0] < _BOARD_TTL_S:
        return {**base, **hit[1]}

    started = _generation(world)
    kills = await rankings._kills_swr(world)
    board = await run_sync(_build_board_sync, world, expansion, kills, mode)
    if _generation(world) == started:
        _board_cache[key] = (time.monotonic(), board)
    return {**base, **board}


# ---------------------------------------------------------------------------
# Input models and shapes
# ---------------------------------------------------------------------------


def _printable(value: str | None) -> str | None:
    if value is not None and not all(ch.isprintable() for ch in value):
        raise ValueError("must not contain control characters")
    return value


_SpecialName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=_NAME_MAX), AfterValidator(_printable)
]
_GuildName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=_GUILD_MAX), AfterValidator(_printable)
]
_Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=_NOTE_MAX), AfterValidator(_printable)]
_Label = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200), AfterValidator(_printable)
]


class SpecialInput(BaseModel):
    name: _SpecialName
    expansion_short: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]
    points_top: int = Field(default=TOP, ge=0, le=_POINTS_MAX)
    points_floor: int = Field(default=FLOOR, ge=0, le=_POINTS_MAX)

    @model_validator(mode="after")
    def _floor_not_above_top(self) -> SpecialInput:
        if self.points_floor > self.points_top:
            raise ValueError("points_floor must not be above points_top")
        return self


class ManualKillInput(BaseModel):
    guild_name: _GuildName
    killed_at: int
    note: _Note | None = None


class AnyManualKillInput(ManualKillInput):
    """A manual kill of a special (``special_id``) or a raid boss
    (``zone`` + ``boss``), exactly one of the two."""

    special_id: int | None = None
    zone: _Label | None = None
    boss: _Label | None = None

    @model_validator(mode="after")
    def _one_target(self) -> AnyManualKillInput:
        boss_form = self.zone is not None and self.boss is not None
        if (self.special_id is not None) == boss_form or (not boss_form and (self.zone or self.boss)):
            raise ValueError("give special_id, or zone and boss")
        return self


class ApproveInput(BaseModel):
    killed_at: int | None = None
    note: _Note | None = None


class RejectInput(BaseModel):
    reason: _Note | None = None


def _check_killed_at(killed_at: int) -> None:
    if killed_at < _EARLIEST_KILL or killed_at > int(time.time()) + _DAY_S:
        raise HTTPException(status_code=400, detail="killed_at must be after 2015 and not more than a day ahead")


def _kill_out(r: dict) -> dict:
    return {"id": r["id"], "guild_name": r["guild_name"], "killed_at": r["killed_at"], "note": r.get("note")}


def _kill_full_out(r: dict) -> dict:
    return {
        **_kill_out(r),
        "special_id": r.get("special_id"),
        "special_name": r.get("special_name"),
        "zone": r.get("zone"),
        "boss": r.get("boss"),
    }


def _special_out(s: dict, kills: list[dict]) -> dict:
    return {
        "id": s["id"],
        "name": s["name"],
        "expansion_short": s["expansion_short"],
        "points_top": s["points_top"],
        "points_floor": s["points_floor"],
        "kills": kills,
    }


def _submission_out(r: dict) -> dict:
    special = r.get("special_id") is not None
    return {
        "id": r["id"],
        "guild_name": r["guild_name"],
        "kind": "special" if special else "boss",
        "zone": None if special else r["zone"],
        "boss": r.get("special_name") if special else r["boss"],
        "killed_at": r["killed_at"],
        "note": r.get("note"),
        "status": r["status"],
        "submitted_at": r["submitted_at"],
        "decided_at": r.get("decided_at"),
        "decision_note": r.get("decision_note"),
    }


async def _names_for(rows: Iterable[dict], *columns: str) -> dict[str, str]:
    """{discord id: display name} for the ids in ``columns`` of ``rows``.
    The ids never leave the server; only the names do."""
    ids = sorted({r[c] for r in rows for c in columns if r.get(c)})
    return await users_db.get_display_names_for_discord_ids(ids) if ids else {}


def _actor_name(actor: SessionUser | None) -> str | None:
    if actor is None:
        return None
    return actor.get("discord_name") or actor.get("username") or None


def _activity(
    conn: Any,
    world: str,
    actor: SessionUser | None,
    action: str,
    *,
    guild_name: str | None = None,
    target: str | None = None,
    zone: str | None = None,
    submission_id: int | None = None,
    kill_id: int | None = None,
    special_id: int | None = None,
    detail: dict | None = None,
    at: int | None = None,
) -> None:
    """One ``progression_activity`` row, on the caller's connection so it
    commits or rolls back with the change it records."""
    conn.execute(
        _SQL["insert_activity"],
        (
            world,
            int(time.time()) if at is None else at,
            actor["id"] if actor else None,
            _actor_name(actor),
            action,
            guild_name,
            target,
            zone,
            submission_id,
            kill_id,
            special_id,
            json.dumps(detail) if detail else None,
        ),
    )


def _time_change(killed_at: int, replaced: dict | None) -> dict[str, Any]:
    """An activity ``detail`` for a kill written at ``killed_at``: the
    frontend reads ``killed_at``, and ``old_killed_at``/``new_killed_at``
    when it replaced another kill."""
    detail: dict[str, Any] = {"killed_at": killed_at}
    if replaced is not None:
        detail |= {
            "old_killed_at": replaced["killed_at"],
            "new_killed_at": killed_at,
            "replaced_kill_id": replaced["id"],
        }
    return detail


_BUSY = "Someone else just changed this kill; try again."
_GONE = "This boss is no longer on the list."


def _target_listed(conn: Any, world: str, row: dict) -> bool:
    """Whether a kill's or submission's target still exists: a live special
    of the world, or a boss still on the curated raid list."""
    if row.get("special_id") is not None:
        return conn.execute(_SQL["select_special"], (row["special_id"], world)).fetchone() is not None
    return _find_raid_boss(row.get("zone") or "", row.get("boss") or "") is not None


def _kill_target_name(row: dict) -> str | None:
    return row.get("special_name") if row.get("special_id") is not None else row.get("boss")


# ---------------------------------------------------------------------------
# Conflict of interest
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Conflict:
    """Which guilds the caller may not act for. An admin is never blocked;
    a curator is blocked for every guild one of their approved characters
    is in, and for every guild when those could not all be resolved."""

    admin: bool
    resolved: bool = True
    guilds: frozenset[str] = frozenset()

    def blocks(self, guild_name: str) -> bool:
        if self.admin:
            return False
        return not self.resolved or guild_name.strip().lower() in self.guilds


async def _conflict_for(user: SessionUser, world: str) -> Conflict:
    if is_admin(user):
        return Conflict(admin=True)
    guild_of, resolved = await _claim_guilds(user["id"], world)
    return Conflict(admin=False, resolved=resolved, guilds=frozenset(g.lower() for g in guild_of.values()))


# ---------------------------------------------------------------------------
# Curator: specials and manual kills
# ---------------------------------------------------------------------------


def _list_specials_sync(world: str) -> tuple[list[dict], list[dict]]:
    conn = parses_db.init_db()
    try:
        specials = [dict(r) for r in conn.execute(_SQL["list_specials"], (world,)).fetchall()]
        kills = [dict(r) for r in conn.execute(_SQL["list_special_manual_kills"], (world,)).fetchall()]
    finally:
        conn.close()
    return specials, kills


def _find_expansion_short(short: str) -> str | None:
    conn = zones_db.init_db()
    try:
        row = conn.execute(_SQL["find_expansion_short"], (short,)).fetchone()
    finally:
        conn.close()
    return row["expansion_short"] if row else None


def _add_special_sync(world: str, body: SpecialInput, actor: SessionUser) -> tuple[str, dict | None]:
    """('ok', special) | ('bad_expansion' | 'curated' | 'exists', None)."""
    expansion = _find_expansion_short(body.expansion_short)
    if expansion is None:
        return "bad_expansion", None
    if is_shadowed(body.name):
        return "curated", None
    with parses_db.init_db() as conn:
        row = conn.execute(
            _SQL["insert_special"],
            (
                world,
                body.name,
                boss_key(body.name),
                expansion,
                body.points_top,
                body.points_floor,
                actor["id"],
                int(time.time()),
            ),
        ).fetchone()
        if row is None:
            return "exists", None
        _activity(
            conn,
            world,
            actor,
            "special_added",
            target=row["name"],
            special_id=row["id"],
            detail={"points": body.points_top, "points_floor": body.points_floor, "expansion": expansion},
        )
    return "ok", dict(row)


def _delete_special_sync(world: str, special_id: int, actor: SessionUser) -> dict | None:
    """Soft-delete a special; its kills stay, hidden while it is removed."""
    with parses_db.init_db() as conn:
        row = conn.execute(_SQL["soft_delete_special"], (int(time.time()), actor["id"], special_id, world)).fetchone()
        if row is not None:
            _activity(conn, world, actor, "special_removed", target=row["name"], special_id=special_id)
    return dict(row) if row else None


def _write_kill(
    conn: Any,
    world: str,
    actor: SessionUser,
    *,
    special_id: int | None,
    zone: str | None,
    boss: str | None,
    guild_name: str,
    killed_at: int,
    note: str | None,
) -> tuple[dict, dict | None]:
    """Write a guild's manual kill of a target: the live row it replaces
    (if any) is soft-deleted first, so nothing is lost. Returns (new row,
    replaced row or None). The caller writes the activity row."""
    now = int(time.time())
    old = conn.execute(_SQL["select_manual_kill_for_target"], (world, guild_name, special_id, zone, boss)).fetchone()
    if old is not None:
        conn.execute(_SQL["soft_delete_manual_kill"], (now, actor["id"], old["id"]))
    row = conn.execute(
        _SQL["insert_manual_kill"],
        (special_id, zone, boss, world, guild_name, killed_at, note, actor["id"], now),
    ).fetchone()
    return dict(row), (dict(old) if old else None)


def _record_kill_sync(
    world: str, special_id: int | None, zone: str | None, boss: str | None, body: ManualKillInput, actor: SessionUser
) -> tuple[str, dict | None]:
    """('ok', kill) | ('no_special' | 'no_boss' | 'busy', None)."""
    special_name = None
    if special_id is None:
        hit = _find_raid_boss(zone or "", boss or "")
        if hit is None:
            return "no_boss", None
        zone, boss = hit
    try:
        with parses_db.init_db() as conn:
            if special_id is not None:
                special = conn.execute(_SQL["select_special"], (special_id, world)).fetchone()
                if special is None:
                    return "no_special", None
                special_name = special["name"]
            row, old = _write_kill(
                conn,
                world,
                actor,
                special_id=special_id,
                zone=zone,
                boss=boss,
                guild_name=body.guild_name,
                killed_at=body.killed_at,
                note=body.note or None,
            )
            detail = _time_change(row["killed_at"], old)
            _activity(
                conn,
                world,
                actor,
                "kill_recorded",
                guild_name=row["guild_name"],
                target=special_name or boss,
                zone=zone if special_id is None else None,
                kill_id=row["id"],
                special_id=special_id,
                detail=detail,
            )
    except psycopg.errors.UniqueViolation:
        # Two writes for the same guild and target at once.
        return "busy", None
    return "ok", {**row, "special_name": special_name}


def _list_kills_sync(world: str) -> list[dict]:
    conn = parses_db.init_db()
    try:
        return [dict(r) for r in conn.execute(_SQL["list_manual_kills_all"], (world,)).fetchall()]
    finally:
        conn.close()


def _delete_kill_sync(world: str, kill_id: int, actor: SessionUser, conflict: Conflict) -> tuple[str, dict | None]:
    """('ok', kill) | ('missing' | 'conflict', None). Soft delete."""
    with parses_db.init_db() as conn:
        row = conn.execute(_SQL["select_manual_kill_for_update"], (kill_id, world)).fetchone()
        if row is None or row["deleted_at"] is not None:
            return "missing", None
        if conflict.blocks(row["guild_name"]):
            return "conflict", None
        conn.execute(_SQL["soft_delete_manual_kill"], (int(time.time()), actor["id"], kill_id))
        _activity(
            conn,
            world,
            actor,
            "kill_removed",
            guild_name=row["guild_name"],
            target=_kill_target_name(row),
            zone=row["zone"],
            kill_id=kill_id,
            special_id=row["special_id"],
            detail={"killed_at": row["killed_at"]},
        )
    return "ok", dict(row)


_Curator = Annotated[SessionUser, Depends(require_progression_curator)]
_Admin = Annotated[SessionUser, Depends(require_admin)]


@router.get("/admin/progression/specials")
async def list_specials_admin(curator: _Curator) -> dict:
    """Live specials with their live manual kills. ``created_by_name`` and
    ``recorded_by_name`` are display names; ``can_remove`` is false for a
    kill of the caller's own guild. ``can_manage_specials``: whether the
    caller may add and remove specials (admins only; curators record kills)."""
    world = current_world()
    specials, kills = await run_sync(_list_specials_sync, world)
    names = await _names_for([*specials, *kills], "created_by", "recorded_by")
    conflict = await _conflict_for(curator, world)
    by_special: dict[int, list[dict]] = {}
    for k in kills:
        by_special.setdefault(k["special_id"], []).append(
            {
                **_kill_out(k),
                "recorded_by_name": names.get(k.get("recorded_by") or ""),
                "can_remove": not conflict.blocks(k["guild_name"]),
            }
        )
    return {
        "can_manage_specials": is_admin(curator),
        "specials": [
            {
                **_special_out(s, by_special.get(s["id"], [])),
                "created_by_name": names.get(s.get("created_by") or ""),
                # Its name is now a curated mob or encounter: the board
                # ignores it (that boss ranks as itself).
                "shadowed": is_shadowed(s["name"]),
            }
            for s in specials
        ],
    }


@router.post("/admin/progression/specials")
async def add_special_admin(body: SpecialInput, curator: _Admin) -> dict:
    """Add a special (admin only)."""
    world = current_world()
    status, special = await run_sync(_add_special_sync, world, body, curator)
    if status == "bad_expansion":
        raise HTTPException(status_code=400, detail="Unknown expansion")
    if status == "curated":
        raise HTTPException(status_code=409, detail="That boss is already a curated raid encounter")
    if status == "exists" or special is None:
        raise HTTPException(status_code=409, detail="A special with that name already exists")
    _invalidate_board(world)
    audit_log(
        "progression_special_added",
        actor=curator["id"],
        world=world,
        special_id=special["id"],
        name=special["name"],
        expansion=special["expansion_short"],
        points_top=special["points_top"],
        points_floor=special["points_floor"],
    )
    return _special_out(special, [])


@router.delete("/admin/progression/specials/{special_id}")
async def delete_special_admin(special_id: int, curator: _Admin) -> dict:
    """Remove a special (admin only; soft: an admin can restore it, with its
    kills)."""
    world = current_world()
    row = await run_sync(_delete_special_sync, world, special_id, curator)
    if row is None:
        raise HTTPException(status_code=404, detail="Special not found")
    _invalidate_board(world)
    audit_log("progression_special_deleted", actor=curator["id"], world=world, special_id=special_id, name=row["name"])
    return {"ok": True}


async def _record_kill(world: str, curator: SessionUser, body: ManualKillInput, **target: Any) -> dict:
    _check_killed_at(body.killed_at)
    if (await _conflict_for(curator, world)).blocks(body.guild_name):
        raise HTTPException(status_code=403, detail=_OWN_GUILD_KILLS)
    status, row = await run_sync(
        _record_kill_sync, world, target.get("special_id"), target.get("zone"), target.get("boss"), body, curator
    )
    if status == "no_special":
        raise HTTPException(status_code=404, detail="Special not found")
    if status == "no_boss":
        raise HTTPException(status_code=400, detail="Unknown raid boss")
    if status == "busy" or row is None:
        raise HTTPException(status_code=409, detail="That kill was changed at the same moment; try again")
    _invalidate_board(world)
    audit_log(
        "progression_kill_recorded",
        actor=curator["id"],
        world=world,
        kill_id=row["id"],
        special_id=row.get("special_id"),
        zone=row.get("zone"),
        boss=row.get("boss"),
        guild_name=row["guild_name"],
        killed_at=row["killed_at"],
    )
    return row


@router.post("/admin/progression/specials/{special_id}/kills")
async def record_special_kill_admin(special_id: int, body: ManualKillInput, curator: _Curator) -> dict:
    row = await _record_kill(current_world(), curator, body, special_id=special_id)
    return _kill_out(row)


@router.post("/admin/progression/kills")
async def record_kill_admin(body: AnyManualKillInput, curator: _Curator) -> dict:
    row = await _record_kill(current_world(), curator, body, special_id=body.special_id, zone=body.zone, boss=body.boss)
    return _kill_full_out(row)


@router.get("/admin/progression/kills")
async def list_kills_admin(curator: _Curator) -> dict:
    """Every live manual kill, newest first (kills of a removed special are
    hidden with it)."""
    world = current_world()
    rows = await run_sync(_list_kills_sync, world)
    names = await _names_for(rows, "recorded_by")
    conflict = await _conflict_for(curator, world)
    return {
        "kills": [
            {
                **_kill_full_out(r),
                "recorded_by_name": names.get(r.get("recorded_by") or ""),
                "can_remove": not conflict.blocks(r["guild_name"]),
            }
            for r in rows
        ]
    }


@router.delete("/admin/progression/kills/{kill_id}")
async def delete_kill_admin(kill_id: int, curator: _Curator) -> dict:
    """Remove a manual kill (soft: an admin can restore it)."""
    world = current_world()
    conflict = await _conflict_for(curator, world)
    status, row = await run_sync(_delete_kill_sync, world, kill_id, curator, conflict)
    if status == "conflict":
        raise HTTPException(status_code=403, detail=_OWN_GUILD_KILLS)
    if status == "missing" or row is None:
        raise HTTPException(status_code=404, detail="Kill not found")
    _invalidate_board(world)
    audit_log(
        "progression_kill_deleted",
        actor=curator["id"],
        world=world,
        kill_id=kill_id,
        special_id=row.get("special_id"),
        zone=row.get("zone"),
        boss=row.get("boss"),
        guild_name=row["guild_name"],
    )
    return {"ok": True}


# ---------------------------------------------------------------------------
# Admin: removed rows, restore, the activity log
# ---------------------------------------------------------------------------


def _removed_sync(world: str) -> tuple[list[dict], list[dict]]:
    conn = parses_db.init_db()
    try:
        specials = [dict(r) for r in conn.execute(_SQL["list_removed_specials"], (world,)).fetchall()]
        kills = [dict(r) for r in conn.execute(_SQL["list_removed_kills"], (world,)).fetchall()]
    finally:
        conn.close()
    return specials, kills


@router.get("/admin/progression/removed")
async def list_removed_admin(admin: _Admin) -> dict:
    """Removed (soft-deleted) specials and manual kills, newest removal
    first, at most 200 of each. A kill replaced by a newer record of the
    same guild and target is listed here too."""
    specials, kills = await run_sync(_removed_sync, current_world())
    names = await _names_for([*specials, *kills], "created_by", "recorded_by", "deleted_by")
    return {
        "specials": [
            {
                **_special_out(s, []),
                "created_by_name": names.get(s.get("created_by") or ""),
                "deleted_at": s["deleted_at"],
                "deleted_by_name": names.get(s.get("deleted_by") or ""),
            }
            for s in specials
        ],
        "kills": [
            {
                **_kill_full_out(k),
                "recorded_by_name": names.get(k.get("recorded_by") or ""),
                "deleted_at": k["deleted_at"],
                "deleted_by_name": names.get(k.get("deleted_by") or ""),
            }
            for k in kills
        ],
    }


def _restore_special_sync(world: str, special_id: int, actor: SessionUser) -> tuple[str, dict | None]:
    """('ok', special) | ('missing' | 'live' | 'name_taken', None)."""
    try:
        with parses_db.init_db() as conn:
            row = conn.execute(_SQL["select_special_for_update"], (special_id, world)).fetchone()
            if row is None:
                return "missing", None
            if row["deleted_at"] is None:
                return "live", None
            if conn.execute(_SQL["find_live_special_by_key"], (world, row["name_key"])).fetchone() is not None:
                return "name_taken", None
            restored = conn.execute(_SQL["restore_special"], (special_id,)).fetchone()
            _activity(conn, world, actor, "special_restored", target=row["name"], special_id=special_id)
    except psycopg.errors.UniqueViolation:
        return "name_taken", None
    return "ok", dict(restored)


@router.post("/admin/progression/specials/{special_id}/restore")
async def restore_special_admin(special_id: int, admin: _Admin) -> dict:
    world = current_world()
    status, row = await run_sync(_restore_special_sync, world, special_id, admin)
    if status == "missing" or (row is None and status not in ("live", "name_taken")):
        raise HTTPException(status_code=404, detail="Special not found")
    if status == "live":
        raise HTTPException(status_code=409, detail="That special has not been removed")
    if status == "name_taken" or row is None:
        raise HTTPException(status_code=409, detail="A special with that name exists again; remove it first")
    _invalidate_board(world)
    audit_log("progression_special_restored", actor=admin["id"], world=world, special_id=special_id, name=row["name"])
    return _special_out(row, [])


def _restore_kill_sync(world: str, kill_id: int, actor: SessionUser) -> tuple[str, dict | None]:
    """('ok', kill) | ('missing' | 'live' | 'gone' | 'busy', None). The guild's live
    kill of the same target, if any, is soft-deleted in the same
    transaction and logged."""
    now = int(time.time())
    try:
        with parses_db.init_db() as conn:
            row = conn.execute(_SQL["select_manual_kill_for_update"], (kill_id, world)).fetchone()
            if row is None:
                return "missing", None
            if row["deleted_at"] is None:
                return "live", None
            if not _target_listed(conn, world, row):
                return "gone", None
            target = _kill_target_name(row)
            live = conn.execute(
                _SQL["select_manual_kill_for_target"],
                (world, row["guild_name"], row["special_id"], row["zone"], row["boss"]),
            ).fetchone()
            if live is not None:
                conn.execute(_SQL["soft_delete_manual_kill"], (now, actor["id"], live["id"]))
                _activity(
                    conn,
                    world,
                    actor,
                    "kill_removed",
                    guild_name=live["guild_name"],
                    target=target,
                    zone=live["zone"],
                    kill_id=live["id"],
                    special_id=live["special_id"],
                    detail={"killed_at": live["killed_at"], "reason": "replaced by a restored kill"},
                    at=now,
                )
            restored = dict(conn.execute(_SQL["restore_manual_kill"], (kill_id,)).fetchone())
            detail = _time_change(restored["killed_at"], live)
            _activity(
                conn,
                world,
                actor,
                "kill_restored",
                guild_name=restored["guild_name"],
                target=target,
                zone=restored["zone"],
                kill_id=kill_id,
                special_id=restored["special_id"],
                detail=detail,
                at=now,
            )
    except psycopg.errors.UniqueViolation:
        return "busy", None
    return "ok", {**restored, "special_name": row["special_name"]}


@router.post("/admin/progression/kills/{kill_id}/restore")
async def restore_kill_admin(kill_id: int, admin: _Admin) -> dict:
    """Restore a removed manual kill; it replaces the guild's live kill of
    the same target, which is removed (and restorable) in turn."""
    world = current_world()
    status, row = await run_sync(_restore_kill_sync, world, kill_id, admin)
    if status == "missing":
        raise HTTPException(status_code=404, detail="Kill not found")
    if status == "live":
        raise HTTPException(status_code=409, detail="That kill has not been removed")
    if status == "gone":
        raise HTTPException(status_code=409, detail=_GONE)
    if status == "busy" or row is None:
        raise HTTPException(status_code=409, detail="That kill was changed at the same moment; try again")
    _invalidate_board(world)
    audit_log(
        "progression_kill_restored",
        actor=admin["id"],
        world=world,
        kill_id=kill_id,
        guild_name=row["guild_name"],
        killed_at=row["killed_at"],
    )
    return _kill_full_out(row)


def _activity_sync(world: str, limit: int, before: int | None) -> list[dict]:
    conn = parses_db.init_db()
    try:
        return [dict(r) for r in conn.execute(_SQL["list_activity"], (world, before, before, limit)).fetchall()]
    finally:
        conn.close()


@router.get("/admin/progression/activity")
async def list_activity_admin(
    admin: _Admin,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    before: int | None = None,
) -> dict:
    """The progression activity log, newest first. Page with
    ``before=<next_before>``. Names only, never Discord ids."""
    rows = await run_sync(_activity_sync, current_world(), limit, before)
    return {
        "entries": [
            {
                "id": r["id"],
                "at": r["at"],
                "actor_name": r["actor_name"],
                "action": r["action"],
                "guild_name": r["guild_name"],
                "target": r["target"],
                "zone": r["zone"],
                "detail": r["detail"],
            }
            for r in rows
        ],
        "next_before": rows[-1]["id"] if len(rows) == limit else None,
    }


# ---------------------------------------------------------------------------
# Officer submissions
# ---------------------------------------------------------------------------


def _stored_characters_sync(names: list[str], world: str) -> dict[str, dict]:
    conn = census_store.init_db()
    try:
        return census_store.get_characters(conn, names, world)
    finally:
        conn.close()


async def _claim_guilds(discord_id: str, world: str) -> tuple[dict[str, str], bool]:
    """({character lower: guild name}, resolved) for the caller's approved
    characters in ``world``, from the character cache, else the census
    store; never Census. ``resolved`` is False when some character is in
    neither, so its guild is unknown. A character known to be guildless is
    resolved and simply absent."""
    claims = await users_db.get_active_claims(discord_id, world=world)
    approved = [c["character_name"] for c in claims["approved"]]
    guild_of: dict[str, str] = {}
    missing: list[str] = []
    for name in approved:
        cached, _ = character_cache.get_stale(char_cache_key(name, world))
        if cached is None:
            missing.append(name)
        elif getattr(cached, "guild_name", None):
            guild_of[name.lower()] = cached.guild_name
    resolved = True
    if missing:
        stored = await run_sync(_stored_characters_sync, missing, world)
        for name in missing:
            row = stored.get(name.lower())
            if row is None:
                resolved = False
            elif row.get("guild_name"):
                guild_of[name.lower()] = row["guild_name"]
    return guild_of, resolved


async def _officer_guilds(discord_id: str, world: str) -> dict[str, str]:
    """{guild key: guild name} of every guild in ``world`` where one of the
    caller's approved characters holds an officer rank (the guild's
    officer_rank_ids; the leader, rank 0, always counts). The same test as
    ``guild._officer_chars``, but the guild comes from ``_claim_guilds`` and
    the roster from ``_roster_rank_map_cached``, so it never waits on
    Census: a guild whose roster is cold is left out (a background warm is
    kicked) and shows up on a later call."""
    guild_of, _ = await _claim_guilds(discord_id, world)
    out: dict[str, str] = {}
    for guild in {g.lower(): g for g in guild_of.values()}.values():
        rank_map = await guild_api._roster_rank_map_cached(guild)
        if not rank_map:
            continue
        # The leader (rank 0) always counts, whatever the guild's setting.
        ranks = await guild_api.officer_rank_ids(guild, world) | {0}
        members = [c for c, g in guild_of.items() if g.lower() == guild.lower()]
        if any(rank_map.get(c) in ranks for c in members):
            out[guild.lower()] = guild
    return out


def _targets_sync(world: str, expansion: str) -> list[dict]:
    bosses = [(zone, enc) for xpac, zone, enc in _raid_bosses_by_expansion() if xpac == expansion]
    zone_order, _ = _expansion_zones(expansion)
    targets: list[dict] = [
        {"kind": "boss", "zone": z["zone"], "boss": b} for z in zone_entries(bosses, zone_order) for b in z["bosses"]
    ]
    conn = parses_db.init_db()
    try:
        specials = conn.execute(_SQL["list_specials_for_expansion"], (world, expansion)).fetchall()
    finally:
        conn.close()
    targets += [
        {"kind": "special", "special_id": s["id"], "name": s["name"]} for s in specials if not is_shadowed(s["name"])
    ]
    return targets


@router.get("/rankings/progression/submit-options")
@limiter.limit("60/minute")
async def submit_options(request: Request, xpac: str | None = None) -> dict:
    """The guilds the caller may submit kills for (empty: they cannot) and
    the expansion's targets: its listed raid bosses, then its specials."""
    user = _require_user(request)
    world = current_world()
    expansion, _ = _resolve_expansion(xpac)
    guilds = await _officer_guilds(user["id"], world)
    targets = await run_sync(_targets_sync, world, expansion) if expansion else []
    existing: dict[str, list[dict]] = {}
    if guilds and expansion:
        counted = await run_sync(_counted_sync, world, await rankings._kills_swr(world), expansion)
        existing = {name: _guild_counted(counted, key) for key, name in guilds.items()}
    return {
        "guilds": sorted(guilds.values(), key=str.lower),
        "expansion": expansion,
        "targets": targets,
        "existing": existing,
    }


def _guild_counted(counted: dict[Any, dict[str, dict]], guild_key: str) -> list[dict]:
    """One guild's counted kills as ``[{kind, zone, boss, killed_at}]``
    (``boss`` is the special's name for a special), earliest first."""
    out = [
        {
            "kind": "special" if k["special"] else "boss",
            "zone": k["zone"],
            "boss": k["boss"],
            "killed_at": k["killed_at"],
        }
        for by_guild in counted.values()
        if (k := by_guild.get(guild_key)) is not None
    ]
    return sorted(out, key=lambda x: (x["killed_at"], x["boss"]))


def _existing_for(counted: dict[Any, dict[str, dict]], target: dict, guild: str) -> dict | None:
    """The kill the board counts for ``guild`` and ``target`` (a dict with
    special_id, zone, boss), or None."""
    return counted.get(target_key(target["special_id"], target["zone"], target["boss"]), {}).get(guild.lower())


def _server_first_at(counted: dict[Any, dict[str, dict]], target: dict) -> int | None:
    by_guild = counted.get(target_key(target["special_id"], target["zone"], target["boss"]))
    return min(k["killed_at"] for k in by_guild.values()) if by_guild else None


def _iso_utc(ts: int) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def process_screenshot(raw: bytes) -> bytes:
    """Re-encode an uploaded screenshot to WebP, at most ``_IMAGE_BOX`` px a
    side (sync: run via ``_process_one``). Raises ValueError with a
    user-facing message on anything that is not a safe decodable image.

    The order follows the recruitment logo upload (``guild_recruitment.
    _process_logo``): only the allowed decoders may open the bytes, the
    header dimensions are checked before any pixel decode (at most 20
    megapixels; Pillow's own MAX_IMAGE_PIXELS bomb guard stays on), verify()
    checks the structure, then the image is reopened for the real decode. A
    JPEG decodes straight at the reduced size (``draft``), an animated image
    gives its first frame only, and the image is shrunk before any mode
    conversion where the mode allows. The output carries no EXIF or ICC
    (orientation is applied first) and nothing else from the original
    bytes."""
    try:
        probe = Image.open(io.BytesIO(raw), formats=_ALLOWED_SOURCE_FORMATS)
        width, height = probe.size
        if width > _MAX_SOURCE_SIDE or height > _MAX_SOURCE_SIDE or width * height > _MAX_SOURCE_PIXELS:
            raise ValueError("Image is too large — at most 20 megapixels.")
        probe.verify()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("That file could not be read as a PNG, JPEG, GIF, WebP or BMP image.") from exc

    try:
        img = Image.open(io.BytesIO(raw), formats=_ALLOWED_SOURCE_FORMATS)
        if getattr(img, "n_frames", 1) > 1:
            img.seek(0)
        if img.format == "JPEG":
            img.draft("RGB", (_IMAGE_BOX, _IMAGE_BOX))
        img = ImageOps.exif_transpose(img) or img
        alpha = "A" in img.getbands() or "transparency" in img.info
        if img.mode in ("RGB", "RGBA", "L", "LA"):
            img.thumbnail((_IMAGE_BOX, _IMAGE_BOX), Image.Resampling.LANCZOS)
            img = img.convert("RGBA" if alpha else "RGB")
        else:
            img = img.convert("RGBA" if alpha else "RGB")
            img.thumbnail((_IMAGE_BOX, _IMAGE_BOX), Image.Resampling.LANCZOS)
        img.info.clear()
        buf = io.BytesIO()
        img.save(buf, format="WEBP", quality=_WEBP_QUALITY, method=4, exif=b"", icc_profile=b"")
    except Exception as exc:
        raise ValueError("That image could not be processed — try a different file.") from exc
    return buf.getvalue()


#: One image job at a time: decoding a large screenshot holds tens of MB,
#: so concurrent uploads queue here rather than stacking in the executor.
#: (Per event loop, created on first use.)
_image_slot: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


async def _process_one(raw: bytes) -> bytes:
    global _image_slot
    loop = asyncio.get_running_loop()
    if _image_slot is None or _image_slot[0] is not loop:
        _image_slot = (loop, asyncio.Semaphore(1))
    async with _image_slot[1]:
        return await run_sync(process_screenshot, raw)


def _resolve_submission_target(
    world: str, kind: str, zone: str | None, boss: str | None, special_id: int | None
) -> dict | None:
    """{special_id, zone, boss, name} for a listed raid boss (any
    expansion) or a live special of this world; None when there is no such
    target. ``name`` is the boss or the special's name."""
    if kind == "boss":
        hit = _find_raid_boss(zone or "", boss or "") if zone and boss else None
        return {"special_id": None, "zone": hit[0], "boss": hit[1], "name": hit[1]} if hit else None
    if kind == "special" and special_id is not None:
        conn = parses_db.init_db()
        try:
            row = conn.execute(_SQL["select_special"], (special_id, world)).fetchone()
        finally:
            conn.close()
        return {"special_id": row["id"], "zone": None, "boss": None, "name": row["name"]} if row else None
    return None


def _has_pending_sync(world: str, guild: str, target: dict) -> bool:
    conn = parses_db.init_db()
    try:
        row = conn.execute(
            _SQL["find_pending_submission"], (world, guild, target["special_id"], target["zone"], target["boss"])
        ).fetchone()
    finally:
        conn.close()
    return row is not None


def _insert_submission_sync(
    world: str, guild: str, target: dict, killed_at: int, note: str | None, actor: SessionUser, images: list[bytes]
) -> int | None:
    """The new submission's id, or None when the guild already has a
    pending one for the target (the partial unique index)."""
    try:
        with parses_db.init_db() as conn:
            row = conn.execute(
                _SQL["insert_submission"],
                (
                    world,
                    guild,
                    target["special_id"],
                    target["zone"],
                    target["boss"],
                    killed_at,
                    note,
                    actor["id"],
                    int(time.time()),
                ),
            ).fetchone()
            for position, data in enumerate(images):
                conn.execute(_SQL["insert_submission_image"], (row["id"], position, "image/webp", data, len(data)))
            _activity(
                conn,
                world,
                actor,
                "submission_created",
                guild_name=guild,
                target=target["name"],
                zone=target["zone"],
                submission_id=row["id"],
                special_id=target["special_id"],
                detail={"killed_at": killed_at, "images": len(images)},
            )
    except psycopg.errors.UniqueViolation:
        return None
    return row["id"]


@router.post("/rankings/progression/submissions")
@limiter.limit("10/hour", key_func=session_user_rate_key)
async def create_submission(
    request: Request,
    guild_name: Annotated[str, Form()],
    kind: Annotated[str, Form()],
    killed_at: Annotated[int, Form()],
    zone: Annotated[str | None, Form()] = None,
    boss: Annotated[str | None, Form()] = None,
    special_id: Annotated[int | None, Form()] = None,
    note: Annotated[str | None, Form()] = None,
    images: Annotated[list[UploadFile] | None, File()] = None,
) -> dict:
    """An officer or leader submits a kill for their own guild, with 1 to 4
    screenshots, for a curator to approve."""
    user = _require_user(request)
    world = current_world()
    guild_key = guild_name.strip().lower()
    officer_of = await _officer_guilds(user["id"], world)
    if not guild_key or guild_key not in officer_of:
        raise HTTPException(status_code=403, detail="Only an officer or leader of that guild can submit its kills")
    guild = officer_of[guild_key]

    target = await run_sync(_resolve_submission_target, world, kind, zone, boss, special_id)
    if target is None:
        raise HTTPException(status_code=400, detail="Unknown boss or special")
    _check_killed_at(killed_at)
    counted = await run_sync(_counted_sync, world, await rankings._kills_swr(world))
    existing = _existing_for(counted, target, guild)
    if existing is not None and existing["killed_at"] <= killed_at:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Your guild already has this kill recorded at {_iso_utc(existing['killed_at'])}; "
                "a later time would change nothing."
            ),
        )
    note = (note or "").strip() or None
    if note is not None and (len(note) > _NOTE_MAX or _printable_ok(note) is False):
        raise HTTPException(status_code=400, detail=f"The note must be at most {_NOTE_MAX} plain characters")
    files = images or []
    if not files:
        raise HTTPException(status_code=400, detail="Attach at least one screenshot")
    if len(files) > _MAX_IMAGES:
        raise HTTPException(status_code=400, detail=f"Attach at most {_MAX_IMAGES} screenshots")
    if await run_sync(_has_pending_sync, world, guild, target):
        raise HTTPException(status_code=409, detail="This guild already has a pending submission for that boss")

    processed: list[bytes] = []
    for f in files:
        raw = await f.read(MAX_RAW_IMAGE_BYTES + 1)
        if len(raw) > MAX_RAW_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail="Each screenshot must be at most 3 MB")
        try:
            processed.append(await _process_one(raw))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    new_id = await run_sync(_insert_submission_sync, world, guild, target, killed_at, note, user, processed)
    if new_id is None:
        raise HTTPException(status_code=409, detail="This guild already has a pending submission for that boss")
    audit_log(
        "progression_submission_created",
        actor=user["id"],
        world=world,
        submission_id=new_id,
        guild_name=guild,
        special_id=target["special_id"],
        zone=target["zone"],
        boss=target["boss"],
        killed_at=killed_at,
        images=len(processed),
        image_bytes=sum(len(p) for p in processed),
    )
    return {"id": new_id, "status": "pending"}


def _printable_ok(value: str) -> bool:
    return all(ch.isprintable() for ch in value)


def _list_mine_sync(world: str, guild_keys: list[str]) -> list[dict]:
    conn = parses_db.init_db()
    try:
        return [dict(r) for r in conn.execute(_SQL["list_submissions_for_guilds"], (world, guild_keys)).fetchall()]
    finally:
        conn.close()


@router.get("/rankings/progression/submissions/mine")
@limiter.limit("60/minute")
async def my_submissions(request: Request) -> dict:
    """The latest 50 submissions of every guild the caller is an officer
    or leader of, newest first."""
    user = _require_user(request)
    world = current_world()
    guilds = await _officer_guilds(user["id"], world)
    if not guilds:
        return {"submissions": []}
    rows = await run_sync(_list_mine_sync, world, list(guilds))
    return {"submissions": [_submission_out(r) for r in rows]}


# ---------------------------------------------------------------------------
# Curator: the submission queue
# ---------------------------------------------------------------------------


def _list_queue_sync(world: str, status: str) -> tuple[list[dict], dict[int, list[dict]], int]:
    block = "list_submissions_oldest_first" if status == "pending" else "list_submissions_newest_first"
    conn = parses_db.init_db()
    try:
        rows = [dict(r) for r in conn.execute(_SQL[block], (world, status)).fetchall()]
        images: dict[int, list[dict]] = {}
        if rows:
            for r in conn.execute(_SQL["list_images_for_submissions"], ([x["id"] for x in rows],)).fetchall():
                images.setdefault(r["submission_id"], []).append({"id": r["id"], "byte_size": r["byte_size"]})
        total = conn.execute(_SQL["sum_image_bytes"], (world,)).fetchone()["total"]
    finally:
        conn.close()
    return rows, images, int(total)


@router.get("/admin/progression/submissions")
async def list_submissions_admin(curator: _Curator, status: str = "pending") -> dict:
    """The queue for one status: pending oldest first, decided ones newest
    first, at most 200. ``images_total_bytes`` is every stored screenshot
    of this server, any status. ``can_decide`` is false for a decided
    submission and for one from the caller's own guild."""
    if status not in _SUBMISSION_STATUSES:
        raise HTTPException(status_code=400, detail="status must be pending, approved or rejected")
    world = current_world()
    rows, images, total = await run_sync(_list_queue_sync, world, status)
    names = await _names_for(rows, "submitted_by", "decided_by")
    conflict = await _conflict_for(curator, world)
    counted: dict[Any, dict[str, dict]] = {}
    if any(r["status"] == "pending" for r in rows):
        counted = await run_sync(_counted_sync, world, await rankings._kills_swr(world))
    return {
        "submissions": [
            {
                **_submission_out(r),
                "submitted_by_name": names.get(r.get("submitted_by") or ""),
                "decided_by_name": names.get(r.get("decided_by") or ""),
                "images": images.get(r["id"], []),
                "can_decide": r["status"] == "pending" and not conflict.blocks(r["guild_name"]),
                **_counted_warning(counted, r),
            }
            for r in rows
        ],
        "images_total_bytes": total,
    }


def _counted_warning(counted: dict[Any, dict[str, dict]], r: dict) -> dict:
    """For a pending submission: the kill the board already counts for the
    guild and target (``existing_kill``, with ``delta_s`` = submitted time
    minus counted time, negative when the submission is earlier), the
    target's current server-first time, and whether the submitted time
    would take it. Decided submissions carry nulls."""
    if r["status"] != "pending":
        return {"existing_kill": None, "server_first_at": None, "would_be_server_first": False}
    existing = _existing_for(counted, r, r["guild_name"])
    first_at = _server_first_at(counted, r)
    return {
        "existing_kill": None
        if existing is None
        else {
            "killed_at": existing["killed_at"],
            "encounter_id": existing["encounter_id"],
            "source": existing["source"],
            "delta_s": r["killed_at"] - existing["killed_at"],
        },
        "server_first_at": first_at,
        "would_be_server_first": first_at is None or r["killed_at"] < first_at,
    }


def _image_sync(world: str, submission_id: int, image_id: int) -> dict | None:
    conn = parses_db.init_db()
    try:
        row = conn.execute(_SQL["select_submission_image"], (image_id, submission_id, world)).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


@router.get("/admin/progression/submissions/{submission_id}/images/{image_id}")
async def get_submission_image_admin(submission_id: int, image_id: int, curator: _Curator) -> Response:
    """One screenshot, while it is kept (pending, or decided and inside
    IMAGE_RETENTION_AFTER_DECISION_S); 404 once purged."""
    row = await run_sync(_image_sync, current_world(), submission_id, image_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Image not found")
    return Response(
        content=bytes(row["data"]),
        media_type=row["content_type"],
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


def _decide_sync(
    world: str,
    submission_id: int,
    *,
    approve: bool,
    actor: SessionUser,
    conflict: Conflict,
    killed_at: int | None,
    note: str | None,
) -> tuple[str, dict | None]:
    """Decide one pending submission in one transaction, with its activity
    row. Approval writes the guild's manual kill and stores its id on the
    submission (``kill_id``), except that it never moves the guild's manual
    kill of the target later: when the one on record is at or before the
    approved time it stays and ``kill_id`` stays null. The screenshots are
    deleted here only when IMAGE_RETENTION_AFTER_DECISION_S is 0.
    The live kill an approval replaces is recorded as ``replaced_kill_id`` so a
    reopen can bring it back.
    ('ok', {"submission", "kill", "approved_at"}) | ('missing' | 'decided' |
    'conflict' | 'gone' | 'busy', None)."""
    try:
        return _decide_tx(
            world, submission_id, approve=approve, actor=actor, conflict=conflict, killed_at=killed_at, note=note
        )
    except psycopg.errors.UniqueViolation:
        # A curator recorded the same guild's kill of the target meanwhile.
        return "busy", None


def _decide_tx(
    world: str,
    submission_id: int,
    *,
    approve: bool,
    actor: SessionUser,
    conflict: Conflict,
    killed_at: int | None,
    note: str | None,
) -> tuple[str, dict | None]:
    now = int(time.time())
    with parses_db.init_db() as conn:
        sub = conn.execute(_SQL["select_submission_for_update"], (submission_id, world)).fetchone()
        if sub is None:
            return "missing", None
        if sub["status"] != "pending":
            return "decided", None
        if conflict.blocks(sub["guild_name"]):
            return "conflict", None
        if approve and not _target_listed(conn, world, sub):
            return "gone", None
        approved_at = killed_at if killed_at is not None else sub["killed_at"]
        result: dict = {"submission": dict(sub), "kill": None, "approved_at": approved_at}
        target = _kill_target_name(sub)
        written_id: int | None = None
        replaced_id: int | None = None
        # killed_at: the time the decision stands on; a curator's corrected
        # time shows as old_killed_at (submitted) -> new_killed_at.
        detail: dict[str, Any] = {"killed_at": approved_at if approve else sub["killed_at"]}
        if approve and approved_at != sub["killed_at"]:
            detail |= {"old_killed_at": sub["killed_at"], "new_killed_at": approved_at}
        if approve:
            kept = conn.execute(
                _SQL["select_manual_kill_for_target"],
                (world, sub["guild_name"], sub["special_id"], sub["zone"], sub["boss"]),
            ).fetchone()
            if kept is not None and kept["killed_at"] <= approved_at:
                result["kill"] = {**kept, "special_name": sub["special_name"]}
                detail |= {"kept_kill_id": kept["id"], "kept_killed_at": kept["killed_at"]}
            else:
                row, old = _write_kill(
                    conn,
                    world,
                    actor,
                    special_id=sub["special_id"],
                    zone=sub["zone"],
                    boss=sub["boss"],
                    guild_name=sub["guild_name"],
                    killed_at=approved_at,
                    note=note or _APPROVED_NOTE,
                )
                written_id = row["id"]
                result["kill"] = {**row, "special_name": sub["special_name"]}
                if old is not None:
                    replaced_id = old["id"]
                    detail |= {"replaced_kill_id": old["id"], "replaced_killed_at": old["killed_at"]}
        elif note:
            detail["reason"] = note
        conn.execute(
            _SQL["decide_submission"],
            ("approved" if approve else "rejected", actor["id"], now, note, written_id, replaced_id, submission_id),
        )
        if IMAGE_RETENTION_AFTER_DECISION_S <= 0:
            conn.execute(_SQL["delete_submission_images"], (submission_id,))
        _activity(
            conn,
            world,
            actor,
            "submission_approved" if approve else "submission_rejected",
            guild_name=sub["guild_name"],
            target=target,
            zone=sub["zone"],
            submission_id=submission_id,
            kill_id=written_id,
            special_id=sub["special_id"],
            detail=detail,
            at=now,
        )
    return "ok", result


async def _decide(world: str, submission_id: int, curator: SessionUser, **kwargs: Any) -> dict:
    conflict = await _conflict_for(curator, world)
    status, row = await run_sync(_decide_sync, world, submission_id, actor=curator, conflict=conflict, **kwargs)
    if status == "conflict":
        raise HTTPException(status_code=403, detail=_OWN_GUILD_DECIDE)
    if status == "gone":
        raise HTTPException(status_code=409, detail=_GONE)
    if status == "busy":
        raise HTTPException(status_code=409, detail=_BUSY)
    if status == "missing" or row is None and status != "decided":
        raise HTTPException(status_code=404, detail="Submission not found")
    if status == "decided" or row is None:
        raise HTTPException(status_code=409, detail="That submission has already been decided")
    _invalidate_board(world)
    return row


@router.post("/admin/progression/submissions/{submission_id}/approve")
async def approve_submission_admin(submission_id: int, curator: _Curator, body: ApproveInput | None = None) -> dict:
    """Approve: the guild's manual kill for the target is written (the
    curator may correct the time)."""
    body = body or ApproveInput()
    if body.killed_at is not None:
        _check_killed_at(body.killed_at)
    world = current_world()
    # What the board counted before this approval, for ``changed``.
    counted = await run_sync(_counted_sync, world, await rankings._kills_swr(world))
    result = await _decide(
        world, submission_id, curator, approve=True, killed_at=body.killed_at, note=body.note or None
    )
    sub, kill = result["submission"], result["kill"]
    existing = _existing_for(counted, sub, sub["guild_name"])
    changed = existing is None or result["approved_at"] < existing["killed_at"]
    audit_log(
        "progression_submission_approved",
        actor=curator["id"],
        world=world,
        submission_id=submission_id,
        kill_id=kill["id"],
        guild_name=kill["guild_name"],
        killed_at=result["approved_at"],
        changed=changed,
    )
    return {"ok": True, "changed": changed, "kill": _kill_full_out(kill)}


@router.post("/admin/progression/submissions/{submission_id}/reject")
async def reject_submission_admin(submission_id: int, curator: _Curator, body: RejectInput | None = None) -> dict:
    """Reject with an optional reason; no kill is written."""
    body = body or RejectInput()
    world = current_world()
    result = await _decide(world, submission_id, curator, approve=False, killed_at=None, note=body.reason or None)
    audit_log(
        "progression_submission_rejected",
        actor=curator["id"],
        world=world,
        submission_id=submission_id,
        guild_name=result["submission"]["guild_name"],
    )
    return {"ok": True}


def _reopen_sync(world: str, submission_id: int, actor: SessionUser) -> tuple[str, dict | None]:
    """Return a decided submission to pending in one transaction. Reopening
    an approval removes the kill it wrote (``kill_id``) and, when that
    approval had replaced the guild's earlier live kill
    (``replaced_kill_id``) and the guild has no live kill of the target
    now, restores that one; each change is logged.
    ('ok', {"previous_status", "removed_kill_id", "restored_kill_id",
    "guild_name"}) | ('missing' | 'pending' | 'pending_exists' | 'gone',
    None)."""
    now = int(time.time())
    try:
        with parses_db.init_db() as conn:
            sub = conn.execute(_SQL["select_submission_for_update"], (submission_id, world)).fetchone()
            if sub is None:
                return "missing", None
            if sub["status"] == "pending":
                return "pending", None
            if not _target_listed(conn, world, sub):
                return "gone", None
            other = conn.execute(
                _SQL["find_pending_submission"],
                (world, sub["guild_name"], sub["special_id"], sub["zone"], sub["boss"]),
            ).fetchone()
            if other is not None:
                return "pending_exists", None
            target = _kill_target_name(sub)
            removed: int | None = None
            restored: int | None = None
            if sub["status"] == "approved" and sub["kill_id"] is not None:
                kill = conn.execute(_SQL["select_manual_kill_for_update"], (sub["kill_id"], world)).fetchone()
                if kill is not None and kill["deleted_at"] is None:
                    conn.execute(_SQL["soft_delete_manual_kill"], (now, actor["id"], kill["id"]))
                    removed = kill["id"]
            if sub["status"] == "approved" and sub["replaced_kill_id"] is not None:
                live = conn.execute(
                    _SQL["select_manual_kill_for_target"],
                    (world, sub["guild_name"], sub["special_id"], sub["zone"], sub["boss"]),
                ).fetchone()
                old = conn.execute(_SQL["select_manual_kill_for_update"], (sub["replaced_kill_id"], world)).fetchone()
                if live is None and old is not None and old["deleted_at"] is not None:
                    conn.execute(_SQL["restore_manual_kill"], (old["id"],))
                    restored = old["id"]
                    _activity(
                        conn,
                        world,
                        actor,
                        "kill_restored",
                        guild_name=old["guild_name"],
                        target=target,
                        zone=old["zone"],
                        submission_id=submission_id,
                        kill_id=old["id"],
                        special_id=old["special_id"],
                        detail={"killed_at": old["killed_at"], "reason": "the approval that replaced it was reopened"},
                        at=now,
                    )
            conn.execute(_SQL["reopen_submission"], (now, submission_id))
            detail: dict[str, Any] = {"previous_status": sub["status"]}
            if removed is not None:
                detail["removed_kill_id"] = removed
            if restored is not None:
                detail["restored_kill_id"] = restored
            _activity(
                conn,
                world,
                actor,
                "submission_reopened",
                guild_name=sub["guild_name"],
                target=target,
                zone=sub["zone"],
                submission_id=submission_id,
                kill_id=removed,
                special_id=sub["special_id"],
                detail=detail,
                at=now,
            )
    except psycopg.errors.UniqueViolation:
        return "pending_exists", None
    return "ok", {
        "previous_status": sub["status"],
        "removed_kill_id": removed,
        "restored_kill_id": restored,
        "guild_name": sub["guild_name"],
    }


@router.post("/admin/progression/submissions/{submission_id}/reopen")
async def reopen_submission_admin(submission_id: int, admin: _Admin) -> dict:
    """Return a decided submission to the queue (admin only). Reopening an
    approval removes (soft-deletes) the manual kill that approval wrote and
    brings back the kill it had replaced, if the guild has no live one now
    (``restored_kill_id``). 409 when the target is no longer listed. Its
    screenshots are there only if still kept."""
    world = current_world()
    status, row = await run_sync(_reopen_sync, world, submission_id, admin)
    if status == "missing":
        raise HTTPException(status_code=404, detail="Submission not found")
    if status == "pending":
        raise HTTPException(status_code=409, detail="That submission is already pending")
    if status == "gone":
        raise HTTPException(status_code=409, detail=_GONE)
    if status == "pending_exists" or row is None:
        raise HTTPException(status_code=409, detail="The guild has another pending submission for that boss")
    _invalidate_board(world)
    audit_log(
        "progression_submission_reopened",
        actor=admin["id"],
        world=world,
        submission_id=submission_id,
        guild_name=row["guild_name"],
        previous_status=row["previous_status"],
        removed_kill_id=row["removed_kill_id"],
        restored_kill_id=row["restored_kill_id"],
    )
    return {"ok": True, "removed_kill_id": row["removed_kill_id"], "restored_kill_id": row["restored_kill_id"]}


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------


def purge_stale_submissions_sync(conn: Any, now: int) -> int:
    """Delete undecided submissions SUBMISSION_RETENTION_DAYS after they
    were submitted or last reopened (their images cascade), one
    ``submission_purged`` activity row each (no actor). Called by the
    parses retention sweep (``parses/cleanup.py run_tombstone_sweeps``),
    which commits."""
    rows = conn.execute(_SQL["purge_stale_submissions"], (now - SUBMISSION_RETENTION_DAYS * _DAY_S,)).fetchall()
    for r in rows:
        _activity(
            conn,
            r["world"],
            None,
            "submission_purged",
            guild_name=r["guild_name"],
            target=r["special_name"] if r["special_id"] is not None else r["boss"],
            zone=r["zone"],
            submission_id=r["id"],
            special_id=r["special_id"],
            detail={"killed_at": r["killed_at"], "submitted_at": r["submitted_at"]},
            at=now,
        )
    return len(rows)


def purge_decided_images_sync(conn: Any, now: int) -> int:
    """Delete the screenshots of submissions decided at least
    IMAGE_RETENTION_AFTER_DECISION_S ago. Same caller as above."""
    return len(conn.execute(_SQL["purge_decided_images"], (now - IMAGE_RETENTION_AFTER_DECISION_S,)).fetchall())


def image_bytes_total_sync(conn: Any) -> int:
    """Bytes of every stored screenshot, all servers (the sweep's summary)."""
    return int(conn.execute(_SQL["sum_image_bytes_all"]).fetchone()["total"])
