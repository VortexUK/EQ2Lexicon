"""Import eq2tleraid.com's first-kill times into the progression board.

eq2tleraid.com tracked Wuoshi's Echoes of Faydwer and Rise of Kunark raid
progression (it stops before TSO). It is an Angular page over an openly
readable Firebase Realtime Database; the four collections it serves
(``expansion``, ``zone``, ``boss``, ``guild``) are read as JSON from
``FIREBASE_URL``. Each guild carries ``bossProgression``: boss id ->
``{points, timestamp}``, the timestamp an ISO UTC time to the minute (checked
against our own uploads: where a guild uploaded the kill too, the two agree
to the minute).

Two steps, each behind a flag, both dry runs unless ``--write`` is given:

``--fetch``
    Read the collections (or ``--from-dir DIR`` holding ``<collection>.json``
    copies) and store every record in ``parses.progression_imports``
    (migration 0032), all rows of one fetch sharing ``fetched_at``.

``--apply``
    Build kills from the newest stored snapshot (or ``--fetched-at N``) and
    write them as the board's manual kills (``progression_manual_kills``):

    * tleraid's zone codes map to our canonical zone names (``ZONES``) and a
      few boss names to our encounter names (``BOSS_ALIASES``); everything
      else must match a curated encounter of a ``raid_x4`` zone of that
      expansion, case-insensitively. Bosses our raid lists do not carry
      (the Avatars, contested Mayong Mistmoore, The Pumpkin Headed Horseman,
      The Tangrin) become **specials** (``SPECIALS``, created when missing).
      A kill that resolves to nothing is listed in the summary, never
      written.
    * Per guild and target the **earliest kill wins**: no live manual row ->
      insert; a live row later than tleraid's time -> soft-delete it and
      insert; a live row at or before it -> skip. Parse kills are never
      touched: the board already prefers the earlier of a parse and a manual
      kill at read time.
    * Every write adds a ``progression_activity`` row (``kill_imported`` /
      ``special_added``, actor NULL, actor_name ``eq2tleraid import``) in the
      same transaction.
    * A kill before the server's launch or in the future is refused, and the
      run stops before writing anything if a required roster entry (Sawtooth
      the Ancient in The Emerald Halls) is missing, so it can be added through
      the zone admin page first (that path also clears the live process's
      boss caches, which a direct database write would not).

Usage (from the repo root; the database is the app's ``DATABASE_URL`` chain)::

    uv run python scripts/dev/import_eq2tleraid.py --fetch --world Wuoshi
    uv run python scripts/dev/import_eq2tleraid.py --fetch --world Wuoshi --write
    uv run python scripts/dev/import_eq2tleraid.py --apply --world Wuoshi
    uv run python scripts/dev/import_eq2tleraid.py --apply --world Wuoshi --write

Guild names and kill times are the only personal-ish data involved; nothing
here touches uploads, parses or accounts.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(REPO / ".env")

from backend.eq2db.zones import catalogue as zones_db  # noqa: E402
from backend.server.api import raid_progression as rp  # noqa: E402
from backend.server.parses.boss import boss_key  # noqa: E402
from backend.server.parses.db import store as parses_db  # noqa: E402
from backend.sql_loader import load_sql  # noqa: E402

_SQL = load_sql(__file__)
_RP_SQL = load_sql(rp.__file__)

SOURCE = "eq2tleraid"
FIREBASE_URL = "https://wuoshi-raid-progression-default-rtdb.firebaseio.com"
COLLECTIONS = ("expansion", "zone", "boss", "guild")
NOTE = "Imported from eq2tleraid.com"
ACTOR_NAME = "eq2tleraid import"

#: tleraid expansion name -> our expansion short code.
XPACS = {"Echoes of Faydwer": "EoF", "Rise of Kunark": "RoK"}

#: (expansion short, tleraid zone code) -> our canonical raid zone.
ZONES = {
    ("EoF", "CMF"): "The Clockwork Menace Factory",
    ("EoF", "EH"): "The Emerald Halls",
    ("EoF", "FTH"): "Freethinker Hideout",
    ("EoF", "MMIS"): "Mistmoore's Inner Sanctum",
    ("EoF", "TNT"): "Throne of New Tunaria",
    ("RoK", "Kor'Sha"): "The Temple of Kor-Sha",
    ("RoK", "Levi"): "The Chamber of Destiny",
    ("RoK", "PR"): "The Protector's Realm",
    ("RoK", "Pawbuster"): "The Execution Throne Room",
    ("RoK", "SoH"): "Shard of Hate",
    ("RoK", "Thuuga"): "The Tomb of Thuuga",
    ("RoK", "Trak"): "Trakanon's Lair",
    ("RoK", "VP"): "Veeshan's Peak",
    ("RoK", "VS Lair"): "Venril Sathir's Lair",
}

#: (expansion short, tleraid zone code) -> the special's name, formatted with
#: tleraid's boss name. The Avatars are one set of specials (a special's name
#: is unique per server), so RoK avatar kills land only for a guild without
#: an EoF one.
SPECIAL_ZONES = {
    ("EoF", "Avatars"): "Avatar of {boss}",
    ("RoK", "Avatars"): "Avatar of {boss}",
    ("EoF", "CMM"): "Mayong Mistmoore (contested)",
    ("EoF", "LP"): "{boss}",
    ("RoK", "Fens"): "{boss}",
}

#: Special name -> the expansion it is created in.
SPECIALS = {
    "Avatar of Growth": "EoF",
    "Avatar of Fear": "EoF",
    "Avatar of Mischief": "EoF",
    "The Pumpkin Headed Horseman": "EoF",
    "Mayong Mistmoore (contested)": "EoF",
    "The Tangrin": "RoK",
}

#: boss_key of a tleraid boss name -> our encounter name, where they differ.
BOSS_ALIASES = {
    "the clockwork menace": "Clockwork Menace",
    "the earth rumbler": "The Segmented Rumbler",
    "kodux and zarda": "Zarda and Kodux",
    "aktar the dark": "Uthtak the Cruel",
    "raiding party": "Ludmila Kystov",
    "sisters": "Ire",
}

#: tleraid guild name -> the name our parses carry.
GUILD_ALIASES = {"Cheese & Burn": "Cheese and Burn"}

#: (expansion short, zone) -> encounter names the roster must hold before
#: that expansion is applied.
REQUIRED_ROSTER = {("EoF", "The Emerald Halls"): ("Sawtooth the Ancient",)}

_DAY_S = 86_400


# ---------------------------------------------------------------------------
# Pure pieces
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Kill:
    """One resolved tleraid kill. ``special`` is the special's name and
    ``zone``/``boss`` are None for a special; the reverse for a raid boss."""

    xpac: str
    guild: str
    killed_at: int
    zone: str | None = None
    boss: str | None = None
    special: str | None = None

    @property
    def target(self) -> str:
        return self.special or self.boss or ""


@dataclass
class Snapshot:
    expansions: dict[str, dict]
    zones: dict[str, dict]
    bosses: dict[str, dict]
    guilds: dict[str, dict]

    @classmethod
    def from_collections(cls, data: dict[str, dict]) -> Snapshot:
        return cls(*(dict(data.get(c) or {}) for c in COLLECTIONS))


@dataclass
class Resolution:
    kills: list[Kill] = field(default_factory=list)
    #: Human-readable reasons, one per kill that was not resolved.
    unresolved: list[str] = field(default_factory=list)


def parse_timestamp(value: str) -> int:
    """Epoch seconds of tleraid's ISO UTC timestamp ('2026-06-15T03:37:00.000Z')."""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return int(parsed.timestamp())


def resolve_guild(name: str) -> str:
    return GUILD_ALIASES.get(name.strip(), name.strip())


def resolve_boss(xpac: str, zone: str, boss: str, roster: dict[tuple[str, str], list[str]]) -> str | None:
    """Our encounter name for tleraid's ``boss`` in ``zone``, or None."""
    wanted = boss_key(BOSS_ALIASES.get(boss_key(boss), boss))
    for name in roster.get((xpac, zone), ()):
        if boss_key(name) == wanted:
            return name
    return None


def resolve_kills(snap: Snapshot, roster: dict[tuple[str, str], list[str]]) -> Resolution:
    """Turn every guild's ``bossProgression`` into kills against our names.
    ``roster`` is ``{(expansion short, zone): [encounter names]}`` from the
    zones catalogue."""
    out = Resolution()
    for guild_row in snap.guilds.values():
        guild = resolve_guild(str(guild_row.get("name") or ""))
        if not guild:
            out.unresolved.append("a guild record without a name")
            continue
        for boss_id, entry in (guild_row.get("bossProgression") or {}).items():
            boss_row = snap.bosses.get(boss_id)
            if boss_row is None:
                out.unresolved.append(f"{guild}: boss id {boss_id} no longer exists on tleraid")
                continue
            xpac_name = (snap.expansions.get(boss_row.get("expansion") or "") or {}).get("name")
            zone_code = (snap.zones.get(boss_row.get("zone") or "") or {}).get("name")
            boss = str(boss_row.get("name") or "")
            xpac = XPACS.get(xpac_name or "")
            if xpac is None or zone_code is None:
                out.unresolved.append(f"{guild}: {boss!r} has an unknown expansion or zone on tleraid")
                continue
            try:
                killed_at = parse_timestamp(str((entry or {}).get("timestamp") or ""))
            except ValueError:
                out.unresolved.append(f"{guild}: {boss!r} has no usable timestamp")
                continue
            if (xpac, zone_code) in ZONES:
                zone = ZONES[(xpac, zone_code)]
                name = resolve_boss(xpac, zone, boss, roster)
                if name is None:
                    out.unresolved.append(f"{guild}: {boss!r} ({zone_code}) is not on our {zone} list")
                    continue
                out.kills.append(Kill(xpac, guild, killed_at, zone=zone, boss=name))
            elif (xpac, zone_code) in SPECIAL_ZONES:
                special = SPECIAL_ZONES[(xpac, zone_code)].format(boss=boss.strip())
                if special not in SPECIALS:
                    out.unresolved.append(f"{guild}: {boss!r} ({zone_code}) has no special")
                    continue
                out.kills.append(Kill(SPECIALS[special], guild, killed_at, special=special))
            else:
                out.unresolved.append(f"{guild}: {boss!r} is in an unmapped tleraid zone {zone_code!r}")
    return out


def decide(existing_killed_at: int | None, killed_at: int) -> str:
    """'insert' | 'replace' | 'skip': the earliest kill of a target wins."""
    if existing_killed_at is None:
        return "insert"
    return "replace" if killed_at < existing_killed_at else "skip"


def check_killed_at(killed_at: int, *, min_killed_at: int | None, now: int) -> str | None:
    """A reason the time is impossible, or None."""
    if min_killed_at is not None and killed_at < min_killed_at:
        return "before the server launched"
    if killed_at > now + _DAY_S:
        return "in the future"
    return None


def missing_roster(roster: dict[tuple[str, str], list[str]], xpacs: set[str]) -> list[str]:
    """Required encounters absent from the roster, for the expansions in play."""
    missing = []
    for (xpac, zone), names in REQUIRED_ROSTER.items():
        if xpac not in xpacs:
            continue
        have = {boss_key(n) for n in roster.get((xpac, zone), ())}
        missing.extend(f"{name} in {zone} ({xpac})" for name in names if boss_key(name) not in have)
    return missing


# ---------------------------------------------------------------------------
# Fetch and store
# ---------------------------------------------------------------------------


def fetch_collections(base_url: str = FIREBASE_URL, *, timeout: float = 30.0) -> dict[str, dict]:
    data: dict[str, dict] = {}
    for name in COLLECTIONS:
        req = urllib.request.Request(f"{base_url}/{name}.json", headers={"User-Agent": "EQ2Lexicon-import/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 — fixed https host
            payload = json.load(resp)
        if not isinstance(payload, dict):
            raise SystemExit(f"{name}.json is not an object (got {type(payload).__name__})")
        data[name] = payload
    return data


def read_collections(folder: Path) -> dict[str, dict]:
    data: dict[str, dict] = {}
    for name in COLLECTIONS:
        path = folder / f"{name}.json"
        if not path.is_file():
            raise SystemExit(f"missing {path}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise SystemExit(f"{path} is not an object")
        data[name] = payload
    return data


def store_snapshot(world: str, fetched_at: int, data: dict[str, dict], *, write: bool) -> int:
    """Store every record of every collection; returns the row count."""
    rows = [(world, SOURCE, fetched_at, c, key, json.dumps(rec)) for c in COLLECTIONS for key, rec in data[c].items()]
    conn = parses_db.init_db()
    try:
        for row in rows:
            conn.execute(_SQL["insert_import_row"], row)
        _finish(conn, write=write)
    finally:
        conn.close()
    return len(rows)


def load_snapshot(world: str, fetched_at: int | None) -> tuple[int, Snapshot]:
    conn = parses_db.init_db()
    try:
        if fetched_at is None:
            row = conn.execute(_SQL["latest_fetched_at"], (world, SOURCE)).fetchone()
            fetched_at = row["fetched_at"] if row else None
            if fetched_at is None:
                raise SystemExit(f"no stored snapshot for {world}; run --fetch --write first")
        data: dict[str, dict] = {c: {} for c in COLLECTIONS}
        for r in conn.execute(_SQL["load_snapshot"], (world, SOURCE, fetched_at)).fetchall():
            payload = r["payload"] if isinstance(r["payload"], dict) else json.loads(r["payload"])
            data.setdefault(r["collection"], {})[r["key"]] = payload
    finally:
        conn.close()
    return int(fetched_at), Snapshot.from_collections(data)


def _finish(conn: Any, *, write: bool) -> None:
    """Commit the open transaction, or roll it back on a dry run."""
    if write:
        conn.commit()
    else:
        conn.rollback()


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


def load_roster() -> dict[tuple[str, str], list[str]]:
    """``{(expansion short, zone): [encounter names]}`` of every raid_x4 zone."""
    conn = zones_db.init_db()
    try:
        rows = conn.execute(_RP_SQL["list_raid_bosses_by_expansion"]).fetchall()
    finally:
        conn.close()
    roster: dict[tuple[str, str], list[str]] = {}
    for r in rows:
        roster.setdefault((r["expansion_short"], r["zone"]), []).append(r["encounter_name"])
    return roster


@dataclass
class Summary:
    fetched_at: int
    counts: Counter = field(default_factory=Counter)
    specials_created: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)

    def lines(self, *, write: bool) -> list[str]:
        out = [f"snapshot fetched_at={self.fetched_at} ({'written' if write else 'DRY RUN, nothing written'})"]
        for xpac in sorted({k[0] for k in self.counts}):
            parts = ", ".join(f"{k[1]} {v}" for k, v in sorted(self.counts.items()) if k[0] == xpac)
            out.append(f"  {xpac}: {parts}")
        if self.specials_created:
            out.append("  specials created: " + ", ".join(self.specials_created))
        if self.refused:
            out.append(f"  refused times ({len(self.refused)}):")
            out.extend(f"    {r}" for r in self.refused)
        if self.unresolved:
            out.append(f"  unresolved ({len(self.unresolved)}):")
            out.extend(f"    {r}" for r in self.unresolved)
        return out


def _activity(conn: Any, world: str, now: int, action: str, **fields: Any) -> None:
    detail = fields.pop("detail", None)
    conn.execute(
        _RP_SQL["insert_activity"],
        (
            world,
            now,
            None,
            ACTOR_NAME,
            action,
            fields.get("guild_name"),
            fields.get("target"),
            fields.get("zone"),
            None,
            fields.get("kill_id"),
            fields.get("special_id"),
            json.dumps(detail) if detail else None,
        ),
    )


def _ensure_special(conn: Any, world: str, name: str, xpac: str, now: int, summary: Summary) -> int:
    key = boss_key(name)
    row = conn.execute(_SQL["select_live_special_by_key"], (world, key)).fetchone()
    if row is not None:
        return int(row["id"])
    if rp.is_shadowed(name):
        raise SystemExit(f"special {name!r} is a curated boss name now; rename it in SPECIALS")
    row = conn.execute(_RP_SQL["insert_special"], (world, name, key, xpac, rp.TOP, rp.FLOOR, None, now)).fetchone()
    if row is None:  # a concurrent insert: read it back
        row = conn.execute(_SQL["select_live_special_by_key"], (world, key)).fetchone()
    _activity(conn, world, now, "special_added", target=name, special_id=row["id"], detail={"source": SOURCE})
    summary.specials_created.append(f"{name} ({xpac})")
    return int(row["id"])


def apply_snapshot(
    world: str,
    fetched_at: int,
    snap: Snapshot,
    *,
    write: bool,
    now: int | None = None,
    min_killed_at: int | None = None,
    roster: dict[tuple[str, str], list[str]] | None = None,
) -> Summary:
    """Write the snapshot's kills as manual kills (rolled back unless
    ``write``). Refuses to start while a required roster entry is missing."""
    now = int(time.time()) if now is None else now
    roster = load_roster() if roster is None else roster
    resolution = resolve_kills(snap, roster)
    summary = Summary(fetched_at=fetched_at, unresolved=list(resolution.unresolved))
    missing = missing_roster(roster, {k.xpac for k in resolution.kills})
    if missing:
        report = "\n".join(summary.lines(write=False)[1:])
        raise SystemExit(
            f"resolved {len(resolution.kills)} kills; add these encounters through the zone admin page first: "
            + "; ".join(missing)
            + (f"\n{report}" if report else "")
        )

    kills = sorted(resolution.kills, key=lambda k: (k.killed_at, k.guild, k.target))
    detail = {"source": SOURCE, "fetched_at": fetched_at}
    conn = parses_db.init_db()
    try:  # one transaction: every row commits or rolls back together
        special_ids: dict[str, int] = {}
        for k in kills:
            reason = check_killed_at(k.killed_at, min_killed_at=min_killed_at, now=now)
            if reason is not None:
                summary.refused.append(f"{k.guild}: {k.target} at {k.killed_at} is {reason}")
                summary.counts[(k.xpac, "refused")] += 1
                continue
            special_id = None
            if k.special is not None:
                special_id = special_ids.get(k.special)
                if special_id is None:
                    special_id = _ensure_special(conn, world, k.special, k.xpac, now, summary)
                    special_ids[k.special] = special_id
            old = conn.execute(
                _RP_SQL["select_manual_kill_for_target"], (world, k.guild, special_id, k.zone, k.boss)
            ).fetchone()
            verdict = decide(old["killed_at"] if old else None, k.killed_at)
            summary.counts[(k.xpac, verdict)] += 1
            if verdict == "skip":
                continue
            if verdict == "replace":
                conn.execute(_RP_SQL["soft_delete_manual_kill"], (now, None, old["id"]))
            row = conn.execute(
                _RP_SQL["insert_manual_kill"],
                (special_id, k.zone, k.boss, world, k.guild, k.killed_at, NOTE, None, now),
            ).fetchone()
            _activity(
                conn,
                world,
                now,
                "kill_imported",
                guild_name=k.guild,
                target=k.target,
                zone=k.zone,
                kill_id=row["id"],
                special_id=special_id,
                detail={**detail, "killed_at": k.killed_at, "replaced": old["id"] if old else None},
            )
        _finish(conn, write=write)
    finally:
        conn.close()
    return summary


def server_launch_ts(world: str) -> int | None:
    """Epoch seconds of the server's launch from the server registry, or None."""
    from backend.server.db.servers import store as servers_db  # noqa: PLC0415 — only --apply needs it
    from backend.server.xpac_rollover import parse_dt  # noqa: PLC0415

    row = servers_db.get_server_by_world_sync(world)
    launched = parse_dt(row.get("launch_dt")) if row else None
    return int(launched.timestamp()) if launched else None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Import eq2tleraid.com first-kill times into the progression board.")
    ap.add_argument("--world", required=True, help="server the kills belong to, e.g. Wuoshi")
    ap.add_argument("--fetch", action="store_true", help="read the collections and store a snapshot")
    ap.add_argument(
        "--from-dir",
        type=Path,
        help="read <collection>.json files here instead of the site (--fetch) or the stored snapshot (--apply)",
    )
    ap.add_argument("--apply", action="store_true", help="write the stored snapshot's kills as manual kills")
    ap.add_argument("--fetched-at", type=int, help="with --apply: the stored snapshot to use (default: newest)")
    ap.add_argument("--write", action="store_true", help="commit; without it every step is a dry run")
    args = ap.parse_args(argv)
    if not args.fetch and not args.apply:
        ap.error("give --fetch, --apply or both")

    fetched_at: int | None = args.fetched_at
    data: dict[str, dict] | None = None
    if args.fetch:
        data = read_collections(args.from_dir) if args.from_dir else fetch_collections()
        fetched_at = fetched_at or int(time.time())
        n = store_snapshot(args.world, fetched_at, data, write=args.write)
        counts = ", ".join(f"{c} {len(data[c])}" for c in COLLECTIONS)
        print(f"fetched {counts}: {n} rows {'stored' if args.write else 'would be stored'} as fetched_at={fetched_at}")

    if args.apply:
        if data is not None:
            snap = Snapshot.from_collections(data)
        elif args.from_dir:
            fetched_at = fetched_at or int(time.time())
            snap = Snapshot.from_collections(read_collections(args.from_dir))
        else:
            fetched_at, snap = load_snapshot(args.world, fetched_at)
        assert fetched_at is not None
        summary = apply_snapshot(
            args.world, fetched_at, snap, write=args.write, min_killed_at=server_launch_ts(args.world)
        )
        print("\n".join(summary.lines(write=args.write)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
