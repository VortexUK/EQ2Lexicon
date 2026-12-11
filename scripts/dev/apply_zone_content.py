"""Load researched zone content (boss lists, strategies, overviews) into the zones and raids schemas.

    uv run python scripts/dev/apply_zone_content.py [--in <file-or-dir>] [--dry-run] [--overwrite-manual]
    uv run python scripts/dev/apply_zone_content.py --reclassify-parses [--in <file-or-dir>] [--dry-run]

Reads every data/raids/content/**/*.json (or the file / directory given with --in), one zone
per file. The boss list is additive only: encounters whose primary name the site does not
have yet are appended, in file order, with their sibling mobs and stage; nothing is renamed,
reordered or deleted, and differences from the site's list are printed for a person to act on.
strategy_md / overview_md are written stamped source=manual, last_edited_by='ai-research',
with a revision row; text a person (or an earlier manual pass) wrote is skipped unless
--overwrite-manual. The optional "dungeon": true adds the zone's dungeon type tag.

The web process caches boss lists in process-local memory, so a run that changed a boss list
needs a restart; then run once more with --reclassify-parses. The closing message says which.
Workflow and file shape: docs/runbooks/raid-strategy-agent-polish.md.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

_REPO = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_REPO))

from backend.eq2db.raids import catalogue as raids_db  # noqa: E402
from backend.eq2db.zones import catalogue as zones_db  # noqa: E402
from backend.server.api.raid_strategies import _write_overview_sync  # noqa: E402
from backend.server.parses.boss import boss_key  # noqa: E402
from backend.sql_loader import load_sql  # noqa: E402

_SQL = load_sql(__file__)

_CONTENT_DIR = _REPO / "data" / "raids" / "content"

#: last_edited_by stamp and revision note for everything this loader writes.
AI_ACTOR = "ai-research"
EDIT_NOTE = "researched strategy"

#: Who this run stamps as last_edited_by: AI_ACTOR, or the Discord ID passed with --editor
#: (or ZONE_CONTENT_EDITOR) so the text shows on the site under that person's name.
_editor = AI_ACTOR

#: Set by --add-siblings: also add a file's other_mobs to encounters the site already has.
#: Off by default because a new sibling changes which stored kills rank.
_add_siblings = False

#: last_edited_by values that are not a person (scrape ingest, the upsert's
#: fallback actor). Every "ai-*" token is a machine pass too.
_MACHINE_ACTORS = frozenset({"eq2i_scrape", "unknown"})

#: The wiki's disambiguator suffix. Zones built from the cleaned wiki JSON keep it
#: ("Kurn's Tower (Zone)"); zones carried over from the old SQLite catalogue had it
#: stripped, with the suffixed name kept as an alias.
_ZONE_SUFFIX = " (Zone)"

# ---------------------------------------------------------------------------
# Content-file shape (also used by tests/scripts/test_zone_content_files.py)
# ---------------------------------------------------------------------------

NAME_CONFIDENCE = frozenset({"parse", "wiki"})
_TOP_REQUIRED = ("zone_name", "sources", "encounters")
_TOP_OPTIONAL = ("overview_md", "dungeon")
_ENC_REQUIRED = ("primary_mob", "other_mobs", "stage", "sources", "name_confidence")
_ENC_OPTIONAL = ("wiki_url", "strategy_md")


def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value)


def _check_keys(obj: dict, required: tuple[str, ...], optional: tuple[str, ...], where: str) -> list[str]:
    errors = [f"{where}: missing key {k!r}" for k in required if k not in obj]
    errors += [f"{where}: unknown key {k!r}" for k in sorted(set(obj) - set(required) - set(optional))]
    return errors


def _validate_encounter(enc: Any, where: str) -> list[str]:
    if not isinstance(enc, dict):
        return [f"{where}: must be an object"]
    errors = _check_keys(enc, _ENC_REQUIRED, _ENC_OPTIONAL, where)
    primary = enc.get("primary_mob")
    if "primary_mob" in enc and not (isinstance(primary, str) and primary.strip()):
        errors.append(f"{where}.primary_mob: must be a non-empty string")
    others = enc.get("other_mobs")
    if "other_mobs" in enc:
        if not _is_str_list(others):
            errors.append(f"{where}.other_mobs: must be a list of non-empty strings")
        else:
            seen = {boss_key(primary)} if isinstance(primary, str) else set()
            for mob in others or []:
                if boss_key(mob) in seen:
                    errors.append(f"{where}.other_mobs: {mob!r} repeats a name already in this encounter")
                seen.add(boss_key(mob))
    for key in ("stage", "wiki_url", "strategy_md"):
        if enc.get(key) is not None and not isinstance(enc[key], str):
            errors.append(f"{where}.{key}: must be a string or null")
    if "sources" in enc and not _is_str_list(enc["sources"]):
        errors.append(f"{where}.sources: must be a list of non-empty strings")
    if "name_confidence" in enc and enc["name_confidence"] not in NAME_CONFIDENCE:
        errors.append(f"{where}.name_confidence: must be one of {sorted(NAME_CONFIDENCE)}")
    return errors


def validate_content(data: Any) -> list[str]:
    """Every shape problem in one content file (empty list = valid)."""
    if not isinstance(data, dict):
        return ["top level must be an object"]
    errors = _check_keys(data, _TOP_REQUIRED, _TOP_OPTIONAL, "file")
    if "zone_name" in data and not (isinstance(data["zone_name"], str) and data["zone_name"].strip()):
        errors.append("zone_name: must be a non-empty string")
    if "sources" in data and not _is_str_list(data["sources"]):
        errors.append("sources: must be a list of non-empty strings")
    if data.get("overview_md") is not None and not isinstance(data["overview_md"], str):
        errors.append("overview_md: must be a string or null")
    if "dungeon" in data and not isinstance(data["dungeon"], bool):
        errors.append("dungeon: must be true or false")
    encounters = data.get("encounters")
    if "encounters" in data and not isinstance(encounters, list):
        errors.append("encounters: must be a list")
        encounters = []
    primaries: dict[str, str] = {}
    for i, enc in enumerate(encounters or []):
        errors += _validate_encounter(enc, f"encounters[{i}]")
        primary = enc.get("primary_mob") if isinstance(enc, dict) else None
        if isinstance(primary, str) and primary.strip():
            key = boss_key(primary)
            if key in primaries:
                errors.append(f"encounters[{i}]: duplicate primary_mob {primary!r} (also {primaries[key]!r})")
            primaries[key] = primary
    return errors


def collect_files(path: Path) -> list[Path]:
    """A single file, or every *.json under a directory (recursive, sorted). Missing → []."""
    if path.is_file():
        return [path]
    if path.is_dir():
        return sorted(path.rglob("*.json"))
    return []


# ---------------------------------------------------------------------------
# Zone resolution and the boss-list plan
# ---------------------------------------------------------------------------


def resolve_zone(name: str) -> dict | None:
    """The hydrated catalogue zone for ``name``: canonical name or alias first (what
    GET /api/zones/{name} does), then the same name with the wiki's " (Zone)" suffix
    added or removed, so a file may use either the site's display name or the wiki title."""
    zone = zones_db.find_by_name(name)
    if zone is not None:
        return zone
    alt = name.removesuffix(_ZONE_SUFFIX) if name.endswith(_ZONE_SUFFIX) else name + _ZONE_SUFFIX
    return zones_db.find_by_name(alt)


def plan_boss_list(file_encs: list[dict], db_bosses: list[dict]) -> tuple[list, list, list[str]]:
    """Match file encounters to the site's list by ``boss_key``.

    Returns ``(matched, to_create, info)``: ``matched`` is ``[(file_enc, db_boss)]`` in file
    order; ``to_create`` is ``[(file_enc, siblings_to_add)]`` for primaries the site does not
    have (a primary the site lists as some encounter's sibling counts as present); ``info``
    holds the differences a person may want to fix on the site."""
    by_primary = {boss_key(b["encounter_name"]): b for b in db_bosses}
    by_mob = {boss_key(m["mob_name"]): b for b in db_bosses for m in b.get("mobs", [])}
    matched: list[tuple[dict, dict]] = []
    to_create: list[tuple[dict, list[str]]] = []
    info: list[str] = []

    for fe in file_encs:
        primary = fe["primary_mob"].strip()
        key = boss_key(primary)
        boss = by_primary.get(key)
        if boss is None and key in by_mob:
            boss = by_mob[key]
            info.append(f"{primary!r} is a sibling of the site's encounter {boss['encounter_name']!r}; not created")
        if boss is not None:
            matched.append((fe, boss))
            continue
        siblings: list[str] = []
        for mob in fe.get("other_mobs") or []:
            mob = mob.strip()
            other = by_mob.get(boss_key(mob))
            if other is not None:
                info.append(f"sibling {mob!r} of {primary!r} is already in {other['encounter_name']!r}; not added")
            else:
                siblings.append(mob)
        to_create.append((fe, siblings))

    matched_ids = {b["id"] for _, b in matched}
    for b in db_bosses:
        if b["id"] not in matched_ids:
            info.append(f"site has {b['encounter_name']!r}, the file does not")

    site_order = [b["encounter_name"] for b in sorted((b for _, b in matched), key=lambda b: b["position"])]
    file_order = [b["encounter_name"] for _, b in matched]
    if file_order != site_order:
        info.append(f"order differs: file {file_order} vs site {site_order}")

    for fe, b in matched:
        name = b["encounter_name"]
        if fe["primary_mob"].strip() != name and boss_key(fe["primary_mob"]) == boss_key(name):
            info.append(f"spelling differs: file {fe['primary_mob']!r} vs site {name!r}")
        file_mobs = {boss_key(m): m.strip() for m in [fe["primary_mob"], *(fe.get("other_mobs") or [])]}
        site_mobs = {boss_key(m["mob_name"]): m["mob_name"] for m in b.get("mobs", [])}
        only_file = sorted(v for k, v in file_mobs.items() if k not in site_mobs)
        only_site = sorted(v for k, v in site_mobs.items() if k not in file_mobs)
        if only_file or only_site:
            info.append(f"mobs of {name!r} differ: file only {only_file}, site only {only_site}")
        if fe.get("stage") and fe["stage"] != b.get("stage"):
            info.append(f"stage of {name!r} differs: file {fe['stage']!r} vs site {b.get('stage')!r}")
    return matched, to_create, info


# ---------------------------------------------------------------------------
# Text protection
# ---------------------------------------------------------------------------


def _is_person(actor: str | None) -> bool:
    return bool(actor) and actor not in _MACHINE_ACTORS and not str(actor).startswith("ai-")


def protected_reason(text: str | None, source: str | None, actor: str | None, *, zone_row: bool) -> str | None:
    """Why existing text must not be overwritten without --overwrite-manual, or None.

    Non-empty text is protected when a person last edited it or its source is manual.
    This loader's own earlier output (``ai-research``) is never protected. On a zone row a
    manual source with no ``last_edited_by`` does not count: every strategy write flips the
    raid_zones row to manual without stamping an editor, so that overview is still scrape text."""
    if not (text or "").strip() or actor == AI_ACTOR:
        return None
    if _is_person(actor):
        return "last edited by a person"
    if source == raids_db.SOURCE_MANUAL and (actor or not zone_row):
        return f"source manual, last edited by {actor or 'nobody recorded'}"
    return None


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------

_STAT_KEYS = (
    "zones",
    "zones_unknown",
    "dungeon_tagged",
    "encounters_created",
    "mobs_added",
    "overviews_written",
    "overviews_unchanged",
    "overviews_skipped",
    "strategies_written",
    "strategies_unchanged",
    "strategies_skipped",
    "differences",
)

#: Stats that mean the zones schema (boss lists, zone types) changed.
ZONES_CHANGE_KEYS = ("dungeon_tagged", "encounters_created", "mobs_added")
#: Stats that mean the raids schema changed.
RAIDS_CHANGE_KEYS = ("overviews_written", "strategies_written")


def _new_stats() -> dict[str, int]:
    return dict.fromkeys(_STAT_KEYS, 0)


def _apply_boss_list(zone: dict, data: dict, stats: dict, *, dry_run: bool) -> dict[str, tuple[str, int | None]]:
    """Create the missing encounters. Returns ``boss_key(file primary) → (encounter_name,
    position)`` for every file encounter (position None for a dry-run creation)."""
    label = "[dry-run] would create" if dry_run else "created"
    matched, to_create, info = plan_boss_list(data["encounters"], zone["bosses"])
    targets: dict[str, tuple[str, int | None]] = {
        boss_key(fe["primary_mob"]): (b["encounter_name"], b["position"]) for fe, b in matched
    }
    for fe, siblings in to_create:
        primary = fe["primary_mob"].strip()
        extra = f" + {siblings}" if siblings else ""
        stage = f" [{fe['stage']}]" if fe.get("stage") else ""
        print(f"  {label} encounter {primary!r}{stage}{extra}")
        position: int | None = None
        if not dry_run:
            enc = zones_db.add_encounter(
                zone["id"], primary_mob=primary, stage=fe.get("stage"), wiki_url=fe.get("wiki_url")
            )
            position = enc["position"]
            for mob in siblings:
                zones_db.add_mob(enc["id"], mob_name=mob)
        stats["encounters_created"] += 1
        stats["mobs_added"] += len(siblings)
        targets[boss_key(primary)] = (primary, position)
    if _add_siblings:
        taken = {boss_key(m["mob_name"]) for b in zone["bosses"] for m in b.get("mobs", [])}
        for fe, boss in matched:
            for mob in fe.get("other_mobs") or []:
                mob = mob.strip()
                if boss_key(mob) in taken:
                    continue
                taken.add(boss_key(mob))
                verb = "[dry-run] would add" if dry_run else "added"
                print(f"  {verb} sibling {mob!r} to {boss['encounter_name']!r}")
                if not dry_run:
                    zones_db.add_mob(boss["id"], mob_name=mob)
                stats["mobs_added"] += 1
    for line in info:
        print(f"  [info] {line}")
    stats["differences"] += len(info)
    return targets


def _apply_overview(zone: dict, data: dict, stats: dict, *, dry_run: bool, overwrite_manual: bool) -> None:
    text = (data.get("overview_md") or "").strip()
    if not text:
        return
    canonical = zone["name"]
    with raids_db.init_db() as conn:
        row = conn.execute(_SQL["select_raid_zone"], (canonical.lower(),)).fetchone()
    if row is not None and (row["overview_md"] or "").strip() == text:
        stats["overviews_unchanged"] += 1
        return
    if row is not None:
        reason = protected_reason(row["overview_md"], row["source"], row["last_edited_by"], zone_row=True)
        if reason and not overwrite_manual:
            print(f"  [skip] overview: {reason} (--overwrite-manual to replace)")
            stats["overviews_skipped"] += 1
            return
    if dry_run:
        print(f"  [dry-run] would write overview ({len(text):,} chars)")
    else:
        _write_overview_sync(
            zone_name=canonical,
            markdown=text,
            editor_discord_id=_editor,
            expansion_short=zone["expansion_short"],
            edit_note=EDIT_NOTE,
        )
        print(f"  wrote overview ({len(text):,} chars)")
    stats["overviews_written"] += 1


def _apply_strategies(
    zone: dict,
    data: dict,
    targets: dict[str, tuple[str, int | None]],
    stats: dict,
    *,
    dry_run: bool,
    overwrite_manual: bool,
) -> None:
    pending = [fe for fe in data["encounters"] if (fe.get("strategy_md") or "").strip()]
    if not pending:
        return
    canonical = zone["name"]
    conn = raids_db.init_db()
    try:
        zrow = conn.execute(_SQL["select_raid_zone"], (canonical.lower(),)).fetchone()
        existing = (
            {r["mob_name_lower"]: r for r in conn.execute(_SQL["list_raid_encounters_for_zone"], (zrow["id"],))}
            if zrow is not None
            else {}
        )
        raid_zone_id: int | None = None
        for fe in pending:
            text = fe["strategy_md"].strip()
            name, position = targets[boss_key(fe["primary_mob"])]
            row = existing.get(name.lower())
            if row is not None and (row["strategy_md"] or "").strip() == text:
                stats["strategies_unchanged"] += 1
                continue
            if row is not None:
                reason = protected_reason(row["strategy_md"], row["source"], row["last_edited_by"], zone_row=False)
                if reason and not overwrite_manual:
                    print(f"  [skip] strategy {name!r}: {reason} (--overwrite-manual to replace)")
                    stats["strategies_skipped"] += 1
                    continue
            if dry_run:
                print(f"  [dry-run] would write strategy {name!r} ({len(text):,} chars)")
                stats["strategies_written"] += 1
                continue
            if raid_zone_id is None:
                # Same parent upsert the site's PUT strategy route makes.
                raid_zone_id = raids_db.upsert_raid_zone(
                    conn,
                    zone_name=canonical,
                    expansion_short=zone["expansion_short"],
                    source=raids_db.SOURCE_MANUAL,
                )
            raids_db.upsert_raid_encounter(
                conn,
                raid_zone_id=raid_zone_id,
                mob_name=name,
                position=position or 0,
                strategy_md=text,
                # The update path writes wiki_url as given: keep the row's own.
                wiki_url=(row["wiki_url"] if row is not None else None) or fe.get("wiki_url"),
                source=raids_db.SOURCE_MANUAL,
                edited_by=_editor,
                edit_note=EDIT_NOTE,
            )
            print(f"  wrote strategy {name!r} ({len(text):,} chars)")
            stats["strategies_written"] += 1
    finally:
        conn.close()


def apply_zone(data: dict, *, dry_run: bool = False, overwrite_manual: bool = False) -> dict[str, int]:
    """Apply one validated content file. Returns the counts for the summary."""
    stats = _new_stats()
    zone = resolve_zone(data["zone_name"])
    if zone is None:
        print(f"  [warn] zone not in the zones catalogue: {data['zone_name']!r}")
        stats["zones_unknown"] += 1
        return stats
    stats["zones"] += 1
    if zone["name"] != data["zone_name"]:
        print(f"  [info] {data['zone_name']!r} resolves to catalogue zone {zone['name']!r}")

    if data.get("dungeon") is True and "dungeon" not in zone["types"]:
        if dry_run:
            print("  [dry-run] would tag zone as dungeon")
        else:
            zones_db.add_zone_type(zone["name"], "dungeon")
            print("  tagged zone as dungeon")
        stats["dungeon_tagged"] += 1

    targets = _apply_boss_list(zone, data, stats, dry_run=dry_run)
    _apply_overview(zone, data, stats, dry_run=dry_run, overwrite_manual=overwrite_manual)
    _apply_strategies(zone, data, targets, stats, dry_run=dry_run, overwrite_manual=overwrite_manual)
    return stats


def reclassify_parses(data: dict, *, dry_run: bool = False) -> int:
    """Mark the zone's stored parses for player/pet re-classification, as a site roster
    edit does (``invalidate_zones_cache(zone)``). Covers the canonical name and every alias,
    since parses keep the zone name ACT logged. Returns rows reset (0 on a dry run)."""
    from backend.server.parses.db import store as parses_db  # noqa: PLC0415 — only this mode needs it

    zone = resolve_zone(data["zone_name"])
    if zone is None:
        print(f"  [warn] zone not in the zones catalogue: {data['zone_name']!r}")
        return 0
    names = sorted({zone["name"], *zone["aliases"]})
    if dry_run:
        print(f"  [dry-run] would reset player classification for {names}")
        return 0
    total = sum(parses_db.invalidate_is_player_cache(n) for n in names)
    print(f"  reset player classification on {total:,} combatant rows for {names}")
    return total


def _read(path: Path) -> tuple[dict | None, list[str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, [f"cannot read JSON: {exc}"]
    errors = validate_content(data)
    return (data if not errors else None), errors


def _closing_message(totals: dict[str, int], *, dry_run: bool) -> list[str]:
    zones_changed = sum(totals[k] for k in ZONES_CHANGE_KEYS)
    raids_changed = sum(totals[k] for k in RAIDS_CHANGE_KEYS)
    if dry_run:
        return ["Dry run: nothing was written."]
    if zones_changed:
        return [
            "RESTART NEEDED: boss lists or zone types changed. The web process caches them in",
            "process-local memory with no expiry (rankings, fight grouping, parse classification,",
            "the parser's raid-boss list), and only a site edit clears that cache. Restart or",
            "redeploy the web service; zone pages and strategies already show the new rows.",
            "After the restart, run this script again with --reclassify-parses (same --in).",
        ]
    if raids_changed:
        return ["No restart needed: strategies and overviews are read from the database on every request."]
    return ["No changes: no restart needed."]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--in",
        dest="path",
        type=Path,
        default=_CONTENT_DIR,
        help="Content file or directory (recursive). Default: data/raids/content/.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Check and report everything, write nothing.")
    parser.add_argument(
        "--add-siblings",
        action="store_true",
        help="Also add other_mobs to encounters the site already has (changes which kills rank).",
    )
    parser.add_argument(
        "--editor",
        default=os.environ.get("ZONE_CONTENT_EDITOR", AI_ACTOR),
        help="Discord ID to record as the author (default: ZONE_CONTENT_EDITOR, else ai-research).",
    )
    parser.add_argument(
        "--overwrite-manual",
        action="store_true",
        help="Replace strategy/overview text a person or a manual pass wrote.",
    )
    parser.add_argument(
        "--reclassify-parses",
        action="store_true",
        help="Only reset stored parses' player classification for these zones (run after the restart).",
    )
    args = parser.parse_args(argv)
    global _editor, _add_siblings
    _editor = args.editor
    _add_siblings = args.add_siblings

    files = collect_files(args.path)
    if not files:
        print("No content JSON files found.", file=sys.stderr)
        print(f"Looked in: {args.path}")
        return 1

    totals = _new_stats()
    invalid = 0
    reset = 0
    for path in files:
        print(f"\nReading {path.relative_to(args.path) if path != args.path else path.name}")
        data, errors = _read(path)
        if data is None:
            for err in errors:
                print(f"  [error] {err}")
            invalid += 1
            continue
        if args.reclassify_parses:
            reset += reclassify_parses(data, dry_run=args.dry_run)
            continue
        stats = apply_zone(data, dry_run=args.dry_run, overwrite_manual=args.overwrite_manual)
        for k, v in stats.items():
            totals[k] += v
        print(f"  {stats}")

    label = "(dry-run) " if args.dry_run else ""
    if args.reclassify_parses:
        print(f"\n{label}Reclassify totals:")
        print(f"  {'combatant_rows_reset':20s} {reset}")
        print(f"  {'files_invalid':20s} {invalid}")
        return 1 if invalid else 0

    print(f"\n{label}Apply totals:")
    for k, v in totals.items():
        print(f"  {k:20s} {v}")
    print(f"  {'files_invalid':20s} {invalid}")
    changes = sum(totals[k] for k in (*ZONES_CHANGE_KEYS, *RAIDS_CHANGE_KEYS))
    print(f"  {'changes':20s} {changes}")
    print()
    for line in _closing_message(totals, dry_run=args.dry_run):
        print(line)
    return 1 if invalid else 0


if __name__ == "__main__":
    raise SystemExit(main())
