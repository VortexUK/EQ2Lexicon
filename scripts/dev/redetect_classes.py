"""Re-vote the class of combatants in parses that are already stored.

New uploads get their class voted from the fight's abilities at ingest
(backend/server/parses/class_detection.py). This applies the same vote to
stored fights that still have their ability rows (older ones have had them
pruned and keep the Census class). It changes a row only where the vote
decides a class different from the stored one, or supplies one where none
was stored: ``cls`` becomes the voted class, ``cls_source`` 'parse', and the
old class is kept in ``cls_census``. Level, guild and item level are left as
they are.

    uv run python scripts/dev/redetect_classes.py                    # dry run
    uv run python scripts/dev/redetect_classes.py --since 2026-12-01
    uv run python scripts/dev/redetect_classes.py --world Wuoshi --apply --undo-file out.json

The dry run prints counts only (by day and by class pair), never a name.
``--apply`` needs migration 0031 in the target database, writes every change
to ``--undo-file`` first (combatant id and the class it had), and is safe to
run twice: a row already voted from the fight is skipped.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

from backend.server.core.validation import validate_character_name  # noqa: E402
from backend.server.parses import class_detection  # noqa: E402
from backend.server.parses.db import store as parses_db  # noqa: E402
from backend.server.parses.pet_detection import is_known_pet_name  # noqa: E402

_BATCH = 500

_ENCOUNTERS_SQL = """
SELECT id, started_at FROM encounters
WHERE started_at >= %s AND detail_pruned_at IS NULL AND (%s::text IS NULL OR world = %s)
ORDER BY id
"""

# The stored class is the Census class unless an earlier run already voted it.
_ROWS_SQL = """
SELECT c.id, c.encounter_id, c.name, c.cls, array_agg(DISTINCT a.attack_name) AS abilities
FROM combatants c JOIN attack_types a ON a.combatant_id = c.id
WHERE c.encounter_id = ANY(%s) AND c.ally = 1
GROUP BY c.id, c.encounter_id, c.name, c.cls
"""

_ROWS_NEW_SQL = """
SELECT c.id, c.encounter_id, c.name, c.cls, array_agg(DISTINCT a.attack_name) AS abilities
FROM combatants c JOIN attack_types a ON a.combatant_id = c.id
WHERE c.encounter_id = ANY(%s) AND c.ally = 1 AND c.cls_source IS DISTINCT FROM 'parse'
GROUP BY c.id, c.encounter_id, c.name, c.cls
"""

_UPDATE_SQL = """
UPDATE combatants SET cls_census = cls, cls = %s, cls_source = 'parse'
WHERE id = %s AND cls_source IS DISTINCT FROM 'parse' AND cls IS NOT DISTINCT FROM %s
"""


def _eligible(name: str) -> bool:
    return bool(
        name
        and name != "Unknown"
        and " " not in name
        and validate_character_name(name) is not None
        and not is_known_pet_name(name)
    )


def _has_columns(conn) -> bool:
    row = conn.execute(
        "SELECT count(*) AS n FROM information_schema.columns"
        " WHERE table_schema = current_schema() AND table_name = 'combatants'"
        " AND column_name IN ('cls_census', 'cls_source')"
    ).fetchone()
    return row["n"] == 2


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", default="1970-01-01", help="only fights started on or after this UTC date")
    ap.add_argument("--world", default=None)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--undo-file", default=None, help="required with --apply")
    args = ap.parse_args()
    if args.apply and not args.undo_file:
        ap.error("--apply needs --undo-file")
    since = int(dt.datetime.strptime(args.since, "%Y-%m-%d").replace(tzinfo=dt.UTC).timestamp())

    conn = parses_db.init_db()
    changes: list[dict] = []
    by_day: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    pairs: collections.Counter = collections.Counter()
    try:
        has_columns = _has_columns(conn)
        if args.apply and not has_columns:
            sys.exit("migration 0031 is not applied here: deploy first")
        encounters = conn.execute(_ENCOUNTERS_SQL, (since, args.world, args.world)).fetchall()
        day_of = {e["id"]: dt.datetime.fromtimestamp(e["started_at"], dt.UTC).strftime("%Y-%m-%d") for e in encounters}
        ids = list(day_of)
        conn.rollback()
        print(f"fights with ability rows: {len(ids):,}")
        for start in range(0, len(ids), _BATCH):
            chunk = ids[start : start + _BATCH]
            rows = conn.execute(_ROWS_NEW_SQL if has_columns else _ROWS_SQL, (chunk,)).fetchall()
            conn.rollback()
            for r in rows:
                if not _eligible(r["name"]):
                    continue
                day = by_day[day_of[r["encounter_id"]]]
                day["players"] += 1
                voted = class_detection.detect_class(r["abilities"], r["cls"]).cls
                if not voted or voted == r["cls"]:
                    continue
                day["class changed" if r["cls"] else "class supplied"] += 1
                if r["cls"]:
                    pairs[(r["cls"], voted)] += 1
                changes.append({"id": r["id"], "old": r["cls"], "new": voted})

        print("day         players  changed  supplied")
        for day in sorted(by_day):
            c = by_day[day]
            print(f"{day}  {c['players']:>7,}  {c['class changed']:>7,}  {c['class supplied']:>8,}")
        print(f"rows to change: {len(changes):,}")
        print("most common changes (stored -> voted):")
        for (old, new), n in pairs.most_common(15):
            print(f"  {n:>5}  {old} -> {new}")

        if not args.apply:
            print("dry run: nothing written")
            return
        Path(args.undo_file).write_text(json.dumps(changes), encoding="utf-8")
        written = 0
        for start in range(0, len(changes), _BATCH):
            for ch in changes[start : start + _BATCH]:
                written += conn.execute(_UPDATE_SQL, (ch["new"], ch["id"], ch["old"])).rowcount
            conn.commit()
        print(f"rows written: {written:,} (undo data in {args.undo_file})")
    finally:
        conn.rollback()
        conn.close()


if __name__ == "__main__":
    main()
