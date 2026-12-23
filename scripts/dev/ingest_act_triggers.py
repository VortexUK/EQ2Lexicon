"""Hydrate the raids schema with ACT triggers from ``spell_timers.xml``.

Reads ``scripts/dev/spell_timers.xml`` (an ACT export) and writes the relevant
triggers + spell-timers into the raids catalogue, attributed to the right
``(zone_name, position)`` per the manual mapping below.

Scope: the categories in ``DEFAULT_ATTRIBUTION`` (EoF, RoK and TSO). Other
expansions in the XML (SF, DoV, ToV, AoM, …) are ignored. ``--expansion``
narrows a run to one expansion's zones so a mixed export can be loaded one
expansion at a time.

Two kinds of ``<Spell>`` timer are loaded: those a mapped trigger starts
(``Timer="True"`` + ``TimerName``), and standalone timers whose own
``Category`` is mapped (most boss-ability recast timers have no trigger).

Usage
-----

  python scripts/dev/ingest_act_triggers.py                       # dry-run, prints plan
  python scripts/dev/ingest_act_triggers.py --apply               # writes the raids catalogue
  python scripts/dev/ingest_act_triggers.py --xml <path> --expansion TSO
  python scripts/dev/ingest_act_triggers.py --apply --overwrite-timers

Idempotent: re-runs skip triggers whose (encounter_id, regex, sound_data)
already exists in the raids catalogue. A spell timer that already exists for
the encounter (UNIQUE (encounter_id, name_lower)) is kept as it is unless
``--overwrite-timers`` is passed; durations curated on the site survive a
re-import that way. The dry run never creates zones or encounters.
"""

from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

# Path setup so this works when run from the repo root.
ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.eq2db import zones as zones_db  # noqa: E402
from backend.eq2db.raids import catalogue as raids_db  # noqa: E402

# ---------------------------------------------------------------------------
# Attribution: XML Category → default (zone_name, encounter_position)
# ---------------------------------------------------------------------------
#
# The XML's ``Category`` attribute is the contributor's loose grouping in ACT
# — sometimes a zone name, sometimes a boss name. We resolve each Category to
# a single (zone, position) target. For categories where the contributor
# tagged the zone but the triggers actually fire against a specific boss in
# that zone, this is the manually confirmed attribution.

DEFAULT_ATTRIBUTION: dict[str, tuple[str, int]] = {
    # EoF
    "Freethinker Hideout": ("Freethinker Hideout", 4),  # all 3 → Malkonis D'Morte
    # RoK
    "Milyex": ("Veeshan's Peak", 6),  # Milyex Vioren
    "Trakanon": ("Trakanon's Lair", 1),  # Trakanon
    "Venril Sathir": ("Venril Sathir's Lair", 1),  # Venril Sathir
    "Veeshan's Peak": ("Veeshan's Peak", 4),  # all 5 → Druushk (user-confirmed)
    "Shard of Hate": ("Shard of Hate", 4),  # all 4 → Kpul D'Vngur ("Maestro" references)
    # TSO — positions follow the zones catalogue's encounter order.
    "Senior Loyalist Tilas": ("Tomb of the Mad Crusader", 1),
    "Captain Ikalus": ("Tomb of the Mad Crusader", 2),
    "Thet-em-aua": ("Tomb of the Mad Crusader", 3),
    "Xebnok the Wretched": ("Tomb of the Mad Crusader", 4),
    "Gynok Moltor": ("Tomb of the Mad Crusader", 5),
    "Xythus": ("Palace of the Ancient One", 1),
    "Xythus Davian": ("Palace of the Ancient One", 1),
    "Xythus Aransta": ("Palace of the Ancient One", 1),
    "Switchmaster Zaxlyz": ("Palace of the Ancient One", 2),
    "Mynzak": ("Palace of the Ancient One", 3),
    "Tythus Tinzok": ("Palace of the Ancient One", 4),
    "Ultaclypse": ("Palace of the Ancient One", 5),
    "Pentaclypse": ("Palace of the Ancient One", 6),
    "Absatalius": ("Palace of the Ancient One", 7),
    "Anashti Sul": ("Palace of the Ancient One", 8),
    "Strange Stalker": ("Ykesha's Inner Stronghold", 1),
    "Tyrannus the Dark": ("Ykesha's Inner Stronghold", 2),
    "Tyrannus": ("Ykesha's Inner Stronghold", 2),
    "Kultak the Cruel": ("Ykesha's Inner Stronghold", 3),
    "Field General Uktap": ("Ykesha's Inner Stronghold", 4),
    # The zone-tagged "strange troll" sapper warning fires in Uktap's room.
    "Ykesha's Inner Stronghold": ("Ykesha's Inner Stronghold", 4),
    "Ykesha": ("Ykesha's Inner Stronghold", 5),
    "Warlord Ykesha": ("Ykesha's Inner Stronghold", 5),
    "Zarrakon": ("Zarrakon's Abyssal Chamber", 1),
    # Deliberately unmapped: "TSO" and "The Shadow Odyssey" (loose buckets;
    # the latter's only trigger is Drinal's, which is not a TSO fight).
}


# ---------------------------------------------------------------------------
# XML parsing
# ---------------------------------------------------------------------------


def _xml_bool(s: str | None) -> bool:
    """ACT writes booleans as the strings 'True' / 'False'."""
    return (s or "").strip().lower() == "true"


def _xml_int(s: str | None, default: int = 0) -> int:
    try:
        return int((s or "").strip())
    except (TypeError, ValueError):
        return default


def parse_triggers_xml(path: Path) -> tuple[list[dict], dict[str, dict], list[dict]]:
    """Parse the ACT XML into ``(triggers, timers_by_name, timer_rows)``.

    ``timers_by_name`` is keyed by lower-cased timer name for trigger lookups;
    ``timer_rows`` keeps every ``<Spell>`` with its own ``Category`` so
    standalone timers can be attributed. Each dict is keyed by the snake_case
    raids_db column name so the downstream upsert call sites stay simple."""
    tree = ET.parse(path)
    root = tree.getroot()

    triggers: list[dict] = []
    for t in root.iter("Trigger"):
        triggers.append(
            {
                "active": _xml_bool(t.get("Active")),
                "regex": t.get("Regex") or "",
                "sound_data": t.get("SoundData") or "",
                "sound_type": _xml_int(t.get("SoundType"), 3),
                "category_restrict": _xml_bool(t.get("CategoryRestrict")),
                "category_xml": (t.get("Category") or "").strip(),
                "timer": _xml_bool(t.get("Timer")),
                "timer_name": (t.get("TimerName") or "").strip() or None,
                "tabbed": _xml_bool(t.get("Tabbed")),
            }
        )

    # ACT can define the same Name multiple times in different categories
    # (see Taskmaster Out — appears twice). For trigger lookups the by-name
    # index is last-write-wins; in practice the values are identical across
    # duplicates we care about. ``timer_rows`` keeps every element.
    spell_timers: dict[str, dict] = {}
    timer_rows: list[dict] = []
    for s in root.iter("Spell"):
        name = (s.get("Name") or "").strip()
        if not name:
            continue
        row = {
            "name": name,
            "checked": _xml_bool(s.get("Checked")),
            "timer_duration_s": _xml_int(s.get("Timer"), 30),
            "only_master_ticks": _xml_bool(s.get("OnlyMasterTicks")),
            "restrict": _xml_bool(s.get("Restrict")),
            "absolute_": _xml_bool(s.get("Absolute")),
            "start_wav": s.get("StartWav") or "",
            "warning_wav": s.get("WarningWav") or "",
            "warning_value": _xml_int(s.get("WarningValue"), 10),
            "radial_display": _xml_bool(s.get("RadialDisplay")),
            "modable": _xml_bool(s.get("Modable")),
            "tooltip": s.get("Tooltip") or "",
            "fill_color": _xml_int(s.get("FillColor"), -16776961),
            "panel1": _xml_bool(s.get("Panel1")),
            "panel2": _xml_bool(s.get("Panel2")),
            "remove_value": _xml_int(s.get("RemoveValue"), -15),
            "category_xml": (s.get("Category") or "").strip(),
            "restrict_category": _xml_bool(s.get("RestrictCategory")),
        }
        timer_rows.append(row)
        spell_timers[name.lower()] = row

    return triggers, spell_timers, timer_rows


# ---------------------------------------------------------------------------
# Encounter resolution (the zones catalogue + the raids catalogue lazy-create)
# ---------------------------------------------------------------------------


def resolve_encounter(zone_name: str, position: int, *, create: bool = True) -> tuple[int, str, str] | None:
    """Return ``(encounter_id, mob_name, expansion_short)`` for the target
    encounter, lazy-creating the raid_zones + raid_encounters rows if missing.
    With ``create=False`` (the dry run) a missing row returns ``None`` instead.

    ``zone_name`` must match canonical zones_db naming; lookups go through
    ``find_by_name`` which respects aliases."""
    z = zones_db.catalogue.find_by_name(zone_name)
    if z is None:
        return None
    canonical_zone = z["name"]
    expansion_short = z["expansion_short"]

    mob_name: str | None = None
    for boss in z.get("bosses", []):
        if int(boss.get("position", -1)) == position:
            mob_name = boss["encounter_name"]
            break
    if mob_name is None:
        return None

    with raids_db.init_db() as conn:
        zrow = conn.execute(
            "SELECT id FROM raid_zones WHERE zone_name_lower = %s",
            (canonical_zone.lower(),),
        ).fetchone()
        if zrow is None:
            if not create:
                return None
            zone_id = raids_db.upsert_raid_zone(
                conn,
                zone_name=canonical_zone,
                expansion_short=expansion_short,
                source=raids_db.SOURCE_MANUAL,
            )
        else:
            zone_id = zrow["id"]

        erow = conn.execute(
            "SELECT id FROM raid_encounters WHERE raid_zone_id = %s AND mob_name_lower = %s",
            (zone_id, mob_name.lower()),
        ).fetchone()
        if erow is None:
            if not create:
                return None
            encounter_id = raids_db.upsert_raid_encounter(
                conn,
                raid_zone_id=zone_id,
                mob_name=mob_name,
                position=position,
                strategy_md=None,
                source=raids_db.SOURCE_MANUAL,
            )
        else:
            encounter_id = erow["id"]

    return int(encounter_id), mob_name, expansion_short


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


def _trigger_exists(encounter_id: int, regex: str, sound_data: str) -> bool:
    """Idempotency check — (encounter_id, regex, sound_data) is treated as
    identity. There's no UNIQUE constraint at the DB level (regexes can
    legitimately overlap with different sounds), so we check before insert."""
    with raids_db.init_db() as conn:
        row = conn.execute(
            "SELECT id FROM act_triggers WHERE raid_encounter_id = %s AND regex = %s AND sound_data = %s",
            (encounter_id, regex, sound_data),
        ).fetchone()
    return row is not None


def _timer_exists(encounter_id: int, name: str) -> int | None:
    """The id of the encounter's timer with this name (UNIQUE on name_lower), or None."""
    with raids_db.init_db() as conn:
        row = conn.execute(
            "SELECT id FROM act_spell_timers WHERE raid_encounter_id = %s AND name_lower = %s",
            (encounter_id, name.lower()),
        ).fetchone()
    return int(row["id"]) if row else None


def apply_ingest(
    *,
    xml_path: Path,
    dry_run: bool,
    expansion: str | None = None,
    overwrite_timers: bool = False,
) -> dict:
    """Drive the full ingest. Returns a small summary dict.

    ``expansion`` keeps only categories whose target zone is in that
    expansion (short code, e.g. ``TSO``). ``overwrite_timers`` lets an XML
    timer replace an existing row of the same name; by default existing
    timers are kept untouched.

    Output:
      * triggers_planned / triggers_written / triggers_skipped
      * spell_timers_planned / spell_timers_written / spell_timers_kept
      * skipped_categories  — counts of (category, reason)
    """
    triggers, spell_timer_lib, timer_rows = parse_triggers_xml(xml_path)

    # Group XML triggers by category → list[trigger_dict]
    by_cat: dict[str, list[dict]] = {}
    for t in triggers:
        by_cat.setdefault(t["category_xml"], []).append(t)

    triggers_planned = 0
    triggers_written = 0
    triggers_skipped_existing = 0
    spell_timers_planned: dict[tuple[int, str], dict] = {}  # (encounter_id, name) -> spell row
    spell_timers_written = 0
    spell_timers_kept = 0
    skipped_unmapped: dict[str, int] = {}
    skipped_expansion: dict[str, int] = {}

    resolved_cache: dict[str, tuple[int, str, str] | None] = {}

    def _target(cat: str) -> tuple[int, str] | None:
        """(encounter_id, mob_name) for a mapped category, or None (reason recorded)."""
        if cat not in resolved_cache:
            target = DEFAULT_ATTRIBUTION.get(cat)
            if target is None:
                resolved_cache[cat] = None
            else:
                zone_name, position = target
                resolved = resolve_encounter(zone_name, position, create=not dry_run)
                if resolved is None:
                    print(f"!! could not resolve {zone_name!r} pos {position} for category {cat!r}", file=sys.stderr)
                resolved_cache[cat] = resolved
        resolved = resolved_cache[cat]
        if resolved is None:
            return None
        encounter_id, mob_name, expansion_short = resolved
        if expansion and expansion_short.lower() != expansion.lower():
            return None
        return encounter_id, mob_name

    def _record_skip(cat: str, n: int) -> None:
        if cat in DEFAULT_ATTRIBUTION and resolved_cache.get(cat) is not None:
            skipped_expansion[cat] = skipped_expansion.get(cat, 0) + n
        else:
            skipped_unmapped[cat] = skipped_unmapped.get(cat, 0) + n

    for cat, ts in by_cat.items():
        hit = _target(cat)
        if hit is None:
            _record_skip(cat, len(ts))
            continue
        encounter_id, mob_name = hit

        for t in ts:
            triggers_planned += 1
            if _trigger_exists(encounter_id, t["regex"], t["sound_data"]):
                triggers_skipped_existing += 1
                print(f"  skip (already exists): [{cat}] {t['regex'][:60]!r}")
                continue
            timer_note = f" starts timer {t['timer_name']!r}" if t["timer"] and t["timer_name"] else ""
            print(f"  add  [{cat} -> {mob_name}] say={t['sound_data']!r} regex={t['regex']!r}{timer_note}")

            if not dry_run:
                conn = raids_db.init_db()
                try:
                    raids_db.upsert_act_trigger(
                        conn,
                        raid_encounter_id=encounter_id,
                        regex=t["regex"],
                        position=0,
                        label=None,
                        notes=f"Ingested from spell_timers.xml (Category={cat!r})",
                        active=t["active"],
                        sound_data=t["sound_data"],
                        sound_type=t["sound_type"],
                        category_restrict=t["category_restrict"],
                        category=mob_name,  # restamp to canonical mob name
                        timer=t["timer"],
                        timer_name=t["timer_name"],
                        tabbed=t["tabbed"],
                        edited_by="ingest_act_triggers",
                    )
                finally:
                    conn.close()
                triggers_written += 1

            # Queue the matching spell-timer (per encounter) if defined in
            # the XML SpellTimers library. Skip if the timer name isn't in
            # the XML — the trigger still ingests, the user can fill in the
            # timer details later via the UI.
            if t["timer"] and t["timer_name"]:
                key = t["timer_name"].lower()
                spell = spell_timer_lib.get(key)
                if spell is None:
                    print(
                        f"     [warn] no <Spell> definition for {t['timer_name']!r} - trigger imported without timer detail"
                    )
                else:
                    spell_timers_planned[(encounter_id, key)] = {**spell, "_mob_name": mob_name}

    # Standalone timers: a <Spell> whose own Category is mapped belongs to
    # that encounter even when no trigger starts it (boss recast timers).
    for spell in timer_rows:
        cat = spell["category_xml"]
        hit = _target(cat) if cat else None
        if hit is None:
            if cat:
                _record_skip(cat, 1)
            continue
        encounter_id, mob_name = hit
        spell_timers_planned.setdefault((encounter_id, spell["name"].lower()), {**spell, "_mob_name": mob_name})

    # Write the spell timers
    for (encounter_id, _name_lower), spell in spell_timers_planned.items():
        timer_id = _timer_exists(encounter_id, spell["name"])
        if timer_id is not None and not overwrite_timers:
            spell_timers_kept += 1
            print(
                f"  = keep existing timer [{spell['_mob_name']}] {spell['name']!r} (xml says {spell['timer_duration_s']}s)"
            )
            continue
        verb = "update" if timer_id is not None else "+ new"
        print(
            f"  {verb} spell-timer [{spell['_mob_name']}] {spell['name']!r} {spell['timer_duration_s']}s"
            f" warn@{spell['warning_value']} start={spell['start_wav']!r} warning={spell['warning_wav']!r}"
        )
        if dry_run:
            continue
        conn = raids_db.init_db()
        try:
            raids_db.upsert_act_spell_timer(
                conn,
                timer_id=timer_id,
                raid_encounter_id=encounter_id,
                name=spell["name"],
                timer_duration_s=spell["timer_duration_s"],
                checked=spell["checked"],
                only_master_ticks=spell["only_master_ticks"],
                restrict=spell["restrict"],
                absolute_=spell["absolute_"],
                start_wav=spell["start_wav"],
                warning_wav=spell["warning_wav"],
                warning_value=spell["warning_value"],
                radial_display=spell["radial_display"],
                modable=spell["modable"],
                tooltip=spell["tooltip"],
                fill_color=spell["fill_color"],
                panel1=spell["panel1"],
                panel2=spell["panel2"],
                remove_value=spell["remove_value"],
                category=spell["_mob_name"],
                restrict_category=spell["restrict_category"],
                edited_by="ingest_act_triggers",
            )
        finally:
            conn.close()
        spell_timers_written += 1

    return {
        "triggers_planned": triggers_planned,
        "triggers_written": triggers_written,
        "triggers_skipped_existing": triggers_skipped_existing,
        "spell_timers_planned": len(spell_timers_planned),
        "spell_timers_written": spell_timers_written,
        "spell_timers_kept": spell_timers_kept,
        "skipped_unmapped": skipped_unmapped,
        "skipped_expansion": skipped_expansion,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--xml",
        type=Path,
        default=Path(__file__).resolve().parent / "spell_timers.xml",
        help="Path to spell_timers.xml (default: scripts/dev/spell_timers.xml)",
    )
    ap.add_argument(
        "--apply",
        action="store_true",
        help="Actually write to the raids schema (default: dry-run, no writes).",
    )
    ap.add_argument(
        "--expansion",
        metavar="SHORT",
        help="Only load categories whose zone is in this expansion (e.g. TSO).",
    )
    ap.add_argument(
        "--overwrite-timers",
        action="store_true",
        help="Replace an existing timer of the same name on the encounter (default: keep it).",
    )
    args = ap.parse_args()

    if not args.xml.exists():
        print(f"error: {args.xml} not found", file=sys.stderr)
        sys.exit(1)

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"=== ingest_act_triggers ({mode}) ===")
    print(f"  source: {args.xml}")
    print(f"  raids schema: {raids_db.schema}")
    if args.expansion:
        print(f"  expansion: {args.expansion}")
    print(f"  existing timers: {'overwritten' if args.overwrite_timers else 'kept'}")
    print()

    summary = apply_ingest(
        xml_path=args.xml,
        dry_run=not args.apply,
        expansion=args.expansion,
        overwrite_timers=args.overwrite_timers,
    )

    print()
    print("=== summary ===")
    print(f"  triggers planned:        {summary['triggers_planned']}")
    print(f"  triggers written:        {summary['triggers_written']}")
    print(f"  triggers skipped (dupe): {summary['triggers_skipped_existing']}")
    print(f"  spell timers planned:    {summary['spell_timers_planned']}")
    print(f"  spell timers kept as-is: {summary['spell_timers_kept']}")
    print(f"  spell timers written:    {summary['spell_timers_written']}")
    if summary["skipped_expansion"]:
        print()
        print("--- mapped categories outside the requested expansion (ignored) ---")
        for cat, n in sorted(summary["skipped_expansion"].items(), key=lambda x: -x[1]):
            print(f"  {n:>3}  {cat!r}")
    if summary["skipped_unmapped"]:
        print()
        print("--- unmapped categories (no attribution; ignored) ---")
        for cat, n in sorted(summary["skipped_unmapped"].items(), key=lambda x: -x[1]):
            print(f"  {n:>3}  {cat!r}")
    if not args.apply:
        print()
        print("(dry-run — re-run with --apply to write)")


if __name__ == "__main__":
    main()
