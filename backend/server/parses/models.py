"""
Dataclasses for the server's in-memory representation of a parse.

Four nested levels that mirror what the ACT plugin uploads to
``POST /api/parses/ingest``:
  Encounter   – one fight
  Combatant   – one actor per fight (allies + enemies)
  DamageType  – one damage type per combatant per fight
  AttackType  – one ability per combatant per fight

Field naming is snake_case throughout, `*_s` for second-based durations,
and percentage strings (e.g. '93%' or '--') are parsed to floats via
``_to_perc``. The coercion helpers handle the looseness of the wire
shape: missing values, empty strings, ACT's 'T'/'F' bool encoding.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime

# Postgres bigint is signed 64-bit. A payload value outside this range
# raises OverflowError at insert time (an uncaught 500); clamp instead so a
# hostile/garbage number degrades to a bound the plausibility gate then
# rejects, rather than crashing the request.
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1


def _to_unix(dt: datetime | None) -> int:
    """Convert a datetime to unix-seconds for storage.

    Naive datetimes are treated as UTC (see :func:`_to_ts`). ``None`` becomes 0 since the storage columns are
    ``INTEGER NOT NULL DEFAULT 0`` for the started_at/ended_at columns.
    """
    if dt is None:
        return 0
    if dt.tzinfo is None:
        return int(dt.replace(tzinfo=UTC).timestamp())
    return int(dt.timestamp())


def _to_int(v) -> int:
    if v is None or v == "":
        return 0
    try:
        n = int(v)
    except (TypeError, ValueError):
        try:
            f = float(v)
        except (TypeError, ValueError):
            return 0
        # nan/inf have no integer value — treat as missing, not a crash.
        n = int(f) if math.isfinite(f) else 0
    # Clamp to int64 so an absurd magnitude can't OverflowError at insert.
    return max(_INT64_MIN, min(_INT64_MAX, n))


def _to_float(v) -> float:
    if v is None or v == "":
        return 0.0
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    # inf/nan would poison downstream max()/percentile math and JSON encoding —
    # coerce non-finite to 0.0 (missing) here so nothing further has to guard.
    return f if math.isfinite(f) else 0.0


def _to_str_or_none(v) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _to_perc(v) -> float:
    """Parse ACT's percentage strings ('100%', '93%', '--', '') into a float.

    `'--'` and blanks both coerce to 0.0 — ACT uses '--' when a combatant
    contributed no damage/heals so the percentage is meaningless.
    """
    if v is None or v == "" or v == "--":
        return 0.0
    s = str(v).strip().rstrip("%").strip()
    try:
        f = float(s)
    except (TypeError, ValueError):
        return 0.0
    # Non-finite guard (same rationale as _to_float). Range clamping to
    # [0,100] is deliberately NOT done here — the plausibility gate rejects
    # out-of-range percentages so a forged "9999%" surfaces rather than being
    # silently masked to 100.
    return f if math.isfinite(f) else 0.0


def _to_bool_tf(v) -> bool:
    """ACT writes 'T'/'F' for boolean columns (e.g. combatant_table.ally)."""
    if v is None:
        return False
    return str(v).strip().upper() == "T"


def _to_ts(v) -> datetime | None:
    """Parse a timestamp string into a datetime.

    Two input shapes:
      * ``"YYYY-MM-DDTHH:MM:SSZ"`` — explicit UTC, returns a tz-aware
        datetime (what the plugin sends).
      * ``"YYYY-MM-DD HH:MM:SS"`` (and close variants) — naive, the
        player's local clock. ``_to_unix`` treats naive datetimes as UTC:
        off by the local-vs-UTC offset, but self-consistent for one user.
    """
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v
    s = str(v).strip()
    # ISO-with-Z form first — fromisoformat (Python 3.11+) handles trailing Z.
    if s.endswith("Z"):
        try:
            return datetime.fromisoformat(s)
        except ValueError:
            pass
    # Naive shapes (no timezone).
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Encounter:
    encid: str
    title: str
    zone: str | None
    started_at: datetime
    ended_at: datetime
    duration_s: int
    total_damage: int
    encdps: float
    kills: int
    deaths: int
    # ACT's GetEncounterSuccessLevel(): 0=unknown, 1=win, 2=partial/unclear
    # (exactly one of "main enemy died" / "an ally player survived" is true),
    # 3=loss (enemy lived, no player survived). Full rule beside
    # IngestEncounter.success in backend/server/api/parses/models.py. The
    # column comment in db/migrations/0002_parses.sql ("2=loss, 3=mixed") has
    # 2 and 3 swapped and is left as written (applied migration).
    # Defaults to 0 (unknown) for callers that can't compute it.
    success_level: int = 0

    def as_db_params(
        self,
        *,
        world: str,
        source_dsn: str,
        ingested_at: int,
        uploaded_by: str = "local",
        guild_name: str | None = None,
        uploader_verified: bool = True,
    ) -> dict[str, object]:
        """Return a ``{column_name: value}`` dict ready for the ``:name``-style
        ``insert_encounter`` SQL. The model field ``encid`` maps to the
        ``act_encid`` column; datetime fields are converted to unix-seconds."""
        return {
            "world": world,
            "uploader_verified": 1 if uploader_verified else 0,
            "act_encid": self.encid,
            "title": self.title,
            "zone": self.zone,
            "started_at": _to_unix(self.started_at),
            "ended_at": _to_unix(self.ended_at),
            "duration_s": self.duration_s,
            "total_damage": self.total_damage,
            "encdps": self.encdps,
            "kills": self.kills,
            "deaths": self.deaths,
            "success_level": self.success_level,
            "source_dsn": source_dsn,
            "uploaded_by": uploaded_by,
            "guild_name": guild_name,
            "ingested_at": ingested_at,
        }


@dataclass(frozen=True)
class Combatant:
    encid: str
    name: str
    ally: bool  # ACT's 'T'/'F' for friendly vs enemy
    started_at: datetime | None
    ended_at: datetime | None
    duration_s: int
    damage: int
    damage_perc: float  # '100%' / '--' parsed to float (0..100)
    kills: int
    healed: int
    healed_perc: float
    crit_heals: int
    heals: int
    cure_dispels: int
    power_drain: int
    power_replenish: int
    dps: float
    encdps: float
    enchps: float  # heals per second over encounter duration
    hits: int
    crit_hits: int
    blocked: int
    misses: int
    swings: int
    heals_taken: int
    damage_taken: int
    deaths: int
    to_hit: float
    crit_dam_perc: float  # '93%' parsed → 93.0
    crit_heal_perc: float
    crit_types: str | None  # raw, e.g. '0.8%L - 0.0%F - 0.0%M' or '-'
    threat_str: str | None  # raw, e.g. '+(0)20000/-(0)0'
    threat_delta: int

    def as_db_params(
        self,
        *,
        encounter_id: int,
        snapshot: CombatantSnapshot,
        detected_cls: str | None = None,
    ) -> dict[str, object]:
        """Return a ``{column_name: value}`` dict for ``insert_combatant``.
        ``ally`` is converted to its 0/1 stored form; datetimes to unix.
        ``snapshot`` carries the identity fields (level/guild/cls/ilvl)
        resolved at ingest time (NULLs are fine — non-players don't resolve).
        ``detected_cls`` is the class voted from the fight's abilities
        (``class_detection``); when given it is the stored ``cls`` and the
        Census class is kept beside it in ``cls_census``."""
        if detected_cls:
            cls_source: str | None = "parse"
        else:
            cls_source = "census" if snapshot.cls else None
        return {
            "encounter_id": encounter_id,
            "name": self.name,
            "ally": 1 if self.ally else 0,
            "started_at": _to_unix(self.started_at),
            "ended_at": _to_unix(self.ended_at),
            "duration_s": self.duration_s,
            "damage": self.damage,
            "damage_perc": self.damage_perc,
            "kills": self.kills,
            "healed": self.healed,
            "healed_perc": self.healed_perc,
            "crit_heals": self.crit_heals,
            "heals": self.heals,
            "cure_dispels": self.cure_dispels,
            "power_drain": self.power_drain,
            "power_replenish": self.power_replenish,
            "dps": self.dps,
            "encdps": self.encdps,
            "enchps": self.enchps,
            "hits": self.hits,
            "crit_hits": self.crit_hits,
            "blocked": self.blocked,
            "misses": self.misses,
            "swings": self.swings,
            "heals_taken": self.heals_taken,
            "damage_taken": self.damage_taken,
            "deaths": self.deaths,
            "to_hit": self.to_hit,
            "crit_dam_perc": self.crit_dam_perc,
            "crit_heal_perc": self.crit_heal_perc,
            "crit_types": self.crit_types,
            "threat_str": self.threat_str,
            "threat_delta": self.threat_delta,
            "level": snapshot.level,
            "guild_name": snapshot.guild_name,
            "cls": detected_cls or snapshot.cls,
            "ilvl": snapshot.ilvl,
            "cls_census": snapshot.cls,
            "cls_source": cls_source,
        }


@dataclass(frozen=True)
class CombatantSnapshot:
    """A character's identity FROZEN at parse-ingest time. Resolved from the
    website's character_cache (Census-backed) when an upload arrives, then
    written onto the combatant row so it never changes if the player later
    levels up or switches guild. All fields are None for non-players (pets,
    NPCs) and for players we couldn't resolve at ingest time."""

    level: int | None = None
    guild_name: str | None = None
    cls: str | None = None
    ilvl: float | None = None


@dataclass(frozen=True)
class DamageType:
    encid: str
    combatant_name: str  # ACT column is `combatant`
    grouping_label: str | None  # ACT column is `grouping` (lives here, not on combatant)
    damage_type: str  # ACT column is `type`
    started_at: datetime | None
    ended_at: datetime | None
    duration_s: int
    damage: int
    encdps: float
    char_dps: float
    dps: float
    average: float
    median: int
    min_hit: int
    max_hit: int
    hits: int
    crit_hits: int
    blocked: int
    misses: int
    swings: int
    to_hit: float
    average_delay: float
    crit_perc: float
    crit_types: str | None

    def as_db_params(self, *, combatant_id: int) -> dict[str, object]:
        """Return a ``{column_name: value}`` dict for ``insert_damage_type``.
        ``combatant_name`` (the model's natural key) is replaced by the
        resolved ``combatant_id`` the caller passes in after the parent
        insert; datetimes convert to unix-seconds."""
        return {
            "combatant_id": combatant_id,
            "grouping_label": self.grouping_label,
            "damage_type": self.damage_type,
            "started_at": _to_unix(self.started_at),
            "ended_at": _to_unix(self.ended_at),
            "duration_s": self.duration_s,
            "damage": self.damage,
            "encdps": self.encdps,
            "char_dps": self.char_dps,
            "dps": self.dps,
            "average": self.average,
            "median": self.median,
            "min_hit": self.min_hit,
            "max_hit": self.max_hit,
            "hits": self.hits,
            "crit_hits": self.crit_hits,
            "blocked": self.blocked,
            "misses": self.misses,
            "swings": self.swings,
            "to_hit": self.to_hit,
            "average_delay": self.average_delay,
            "crit_perc": self.crit_perc,
            "crit_types": self.crit_types,
        }


@dataclass(frozen=True)
class AttackType:
    encid: str
    combatant_name: str  # ACT column is `attacker`
    victim: str | None
    # 1=melee, 2=spell/skill, 3=heal, 20=cure. Threat is 100 from the ACT
    # plugin (type='All' at 100 is the rollup, filtered at ingest) and 16
    # from EQ2Parser. EQ2Parser also sends 13 (power replenish) and, up to
    # v0.5.7, 30 (its own status-effect category): stored, shown on no tab. Full table:
    # backend/server/parses/db.py, above SwingType.
    swing_type: int
    attack_name: str  # ACT column is `type`
    started_at: datetime | None
    ended_at: datetime | None
    duration_s: int
    damage: int
    encdps: float
    char_dps: float
    dps: float
    average: float
    median: int
    min_hit: int
    max_hit: int
    resist: str | None
    hits: int
    crit_hits: int
    blocked: int
    misses: int
    swings: int
    to_hit: float
    average_delay: float
    crit_perc: float
    crit_types: str | None

    def as_db_params(self, *, combatant_id: int) -> dict[str, object]:
        """Return a ``{column_name: value}`` dict for ``insert_attack_type``.
        Same shape as :meth:`DamageType.as_db_params` plus the ``victim``,
        ``swing_type``, ``attack_name`` and ``resist`` columns."""
        return {
            "combatant_id": combatant_id,
            "victim": self.victim,
            "swing_type": self.swing_type,
            "attack_name": self.attack_name,
            "started_at": _to_unix(self.started_at),
            "ended_at": _to_unix(self.ended_at),
            "duration_s": self.duration_s,
            "damage": self.damage,
            "encdps": self.encdps,
            "char_dps": self.char_dps,
            "dps": self.dps,
            "average": self.average,
            "median": self.median,
            "min_hit": self.min_hit,
            "max_hit": self.max_hit,
            "resist": self.resist,
            "hits": self.hits,
            "crit_hits": self.crit_hits,
            "blocked": self.blocked,
            "misses": self.misses,
            "swings": self.swings,
            "to_hit": self.to_hit,
            "average_delay": self.average_delay,
            "crit_perc": self.crit_perc,
            "crit_types": self.crit_types,
        }
