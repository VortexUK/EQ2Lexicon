"""scripts/dev/apply_zone_content.py: researched boss lists, strategies and overviews
loaded into leased zones + raids schemas.

The boss list is additive only, text a person wrote survives unless --overwrite-manual,
--dry-run writes nothing, and a second run changes nothing.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

from backend.eq2db import raids as raids_module
from backend.eq2db import zones as zones_module
from tests.fixtures.pg import pg_conn

REPO = Path(__file__).resolve().parents[2]


def _load_script():
    key = "_dev_apply_zone_content"
    spec = importlib.util.spec_from_file_location(key, REPO / "scripts" / "dev" / "apply_zone_content.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    spec.loader.exec_module(module)
    return module


loader = _load_script()

PERSON = "112233445566778899"  # a Discord-id-shaped editor


# ---------------------------------------------------------------------------
# Seeding helpers
# ---------------------------------------------------------------------------


def _zone(schema: str, zone_id: int, name: str, *, types=("raid_x4",), aliases=()) -> None:
    with pg_conn(schema) as conn:
        conn.execute(
            "INSERT INTO zones (id, name, name_lower, expansion_short, expansion_name, "
            "expansion_confidence, expansion_source) VALUES (%s, %s, %s, 'TSO', 'The Shadow Odyssey', 'test', 'test')",
            (zone_id, name, name.lower()),
        )
        for t in types:
            conn.execute("INSERT INTO zone_types (zone_id, type) VALUES (%s, %s)", (zone_id, t))
        for a in aliases:
            conn.execute(
                "INSERT INTO zone_aliases (alias, alias_lower, zone_id) VALUES (%s, %s, %s)", (a, a.lower(), zone_id)
            )


def _encounter(schema: str, zone_id: int, position: int, mobs: list[str], stage: str | None = None) -> None:
    with pg_conn(schema) as conn:
        enc_id = conn.execute(
            "INSERT INTO zone_encounters (zone_id, encounter_name, position, stage) VALUES (%s, %s, %s, %s) "
            "RETURNING id",
            (zone_id, mobs[0], position, stage),
        ).fetchone()["id"]
        for i, mob in enumerate(mobs):
            conn.execute(
                "INSERT INTO zone_encounter_mobs (encounter_id, mob_name, mob_name_lower, position) "
                "VALUES (%s, %s, %s, %s)",
                (enc_id, mob, mob.lower(), i),
            )


def _bosses(zone_name: str) -> list[tuple[str, int, str | None, list[str]]]:
    return [
        (b["encounter_name"], b["position"], b["stage"], [m["mob_name"] for m in b["mobs"]])
        for b in zones_module.catalogue.list_bosses_for_zone(zone_name)
    ]


def _enc(primary: str, others=(), stage=None, strategy=None, **extra) -> dict:
    enc = {
        "primary_mob": primary,
        "other_mobs": list(others),
        "stage": stage,
        "sources": ["https://example.invalid/wiki"],
        "name_confidence": "wiki",
        **extra,
    }
    if strategy is not None:
        enc["strategy_md"] = strategy
    return enc


def _content(zone_name: str, encounters: list[dict], **extra) -> dict:
    return {"zone_name": zone_name, "sources": ["https://example.invalid/zone"], "encounters": encounters, **extra}


def _strategy_row(zone_name: str, mob: str) -> dict | None:
    with raids_module.catalogue.init_db() as conn:
        return conn.execute(
            "SELECT e.id, e.strategy_md, e.source, e.last_edited_by, e.wiki_url FROM raid_encounters e "
            "JOIN raid_zones z ON z.id = e.raid_zone_id WHERE z.zone_name_lower = %s AND e.mob_name_lower = %s",
            (zone_name.lower(), mob.lower()),
        ).fetchone()


def _zone_row(zone_name: str) -> dict | None:
    with raids_module.catalogue.init_db() as conn:
        return conn.execute(
            "SELECT id, overview_md, source, last_edited_by FROM raid_zones WHERE zone_name_lower = %s",
            (zone_name.lower(),),
        ).fetchone()


def _seed_person_strategy(zone_name: str, mob: str, text: str) -> None:
    with raids_module.catalogue.init_db() as conn:
        zid = raids_module.catalogue.upsert_raid_zone(
            conn, zone_name=zone_name, expansion_short="TSO", source=raids_module.SOURCE_MANUAL
        )
        raids_module.catalogue.upsert_raid_encounter(
            conn, raid_zone_id=zid, mob_name=mob, strategy_md=text, source=raids_module.SOURCE_MANUAL, edited_by=PERSON
        )


def _changes(stats: dict) -> int:
    return sum(stats[k] for k in (*loader.ZONES_CHANGE_KEYS, *loader.RAIDS_CHANGE_KEYS))


@pytest.fixture
def schemas(zones_schema, raids_schema):
    return zones_schema, raids_schema


# ---------------------------------------------------------------------------
# Boss list
# ---------------------------------------------------------------------------


def test_creates_list_on_empty_zone_with_siblings_and_stage(schemas):
    _zone(schemas[0], 1, "Vexing Spire")
    data = _content(
        "Vexing Spire",
        [
            _enc("Gorvath the Unbent", wiki_url="https://example.invalid/gorvath"),
            _enc("Zelka", others=["Morrun", "Tisk"], stage="Upper Wing"),
            _enc("The Hollow Regent", stage="Throne"),
        ],
    )
    stats = loader.apply_zone(data)

    assert _bosses("Vexing Spire") == [
        ("Gorvath the Unbent", 1, None, ["Gorvath the Unbent"]),
        ("Zelka", 2, "Upper Wing", ["Zelka", "Morrun", "Tisk"]),
        ("The Hollow Regent", 3, "Throne", ["The Hollow Regent"]),
    ]
    assert (
        zones_module.catalogue.list_bosses_for_zone("Vexing Spire")[0]["wiki_url"] == "https://example.invalid/gorvath"
    )
    assert stats["encounters_created"] == 3 and stats["mobs_added"] == 2
    assert _zone_row("Vexing Spire") is None  # no text in the file → raids schema untouched


def test_existing_list_is_only_appended_to(schemas, capsys):
    _zone(schemas[0], 1, "Vexing Spire")
    _encounter(schemas[0], 1, 1, ["Brask's Fury"], stage="Gate")
    _encounter(schemas[0], 1, 2, ["Zelka", "Morrun"])
    _encounter(schemas[0], 1, 3, ["Site Only Boss"])
    data = _content(
        "Vexing Spire",
        [
            _enc("Zelka", others=["Morrun", "Tisk"]),  # Tisk must NOT be added to an existing encounter
            _enc("brask’s fury", stage="Courtyard"),  # curly apostrophe + case: same boss
            _enc("Newcomer", others=["Morrun", "Pell"]),  # Morrun already lives in Zelka's encounter
        ],
    )
    stats = loader.apply_zone(data)

    assert _bosses("Vexing Spire") == [
        ("Brask's Fury", 1, "Gate", ["Brask's Fury"]),
        ("Zelka", 2, None, ["Zelka", "Morrun"]),
        ("Site Only Boss", 3, None, ["Site Only Boss"]),
        ("Newcomer", 4, None, ["Newcomer", "Pell"]),
    ]
    assert stats["encounters_created"] == 1 and stats["mobs_added"] == 1
    out = capsys.readouterr().out
    assert "site has 'Site Only Boss'" in out
    assert "order differs" in out
    assert "file only ['Tisk']" in out
    assert "spelling differs" in out
    assert 'stage of "Brask\'s Fury" differs' in out
    assert "'Morrun' of 'Newcomer' is already in 'Zelka'" in out


# ---------------------------------------------------------------------------
# Strategy + overview text
# ---------------------------------------------------------------------------


def test_strategy_and_overview_written_with_revisions(schemas):
    _zone(schemas[0], 1, "Vexing Spire")
    _encounter(schemas[0], 1, 1, ["Zelka"])
    # A scraped strategy is not protected: research replaces it without the flag.
    with raids_module.catalogue.init_db() as conn:
        zid = raids_module.catalogue.upsert_raid_zone(conn, zone_name="Vexing Spire", expansion_short="TSO")
        raids_module.catalogue.upsert_raid_encounter(
            conn, raid_zone_id=zid, mob_name="Zelka", strategy_md="scraped", wiki_url="https://example.invalid/old"
        )
    data = _content(
        "Vexing Spire",
        [_enc("Zelka", strategy="## Zelka\n\nTank and spank."), _enc("Gorvath", strategy="Burn the adds.")],
        overview_md="  Clear the courtyard first.  ",
    )
    stats = loader.apply_zone(data)

    zelka = _strategy_row("Vexing Spire", "Zelka")
    assert zelka["strategy_md"] == "## Zelka\n\nTank and spank."
    assert zelka["source"] == "manual" and zelka["last_edited_by"] == "ai-research"
    assert zelka["wiki_url"] == "https://example.invalid/old"  # kept, not nulled
    revs = raids_module.catalogue.encounter_revisions(zelka["id"])
    assert revs[0]["edited_by"] == "ai-research" and revs[0]["edit_note"] == "researched strategy"
    assert revs[0]["before_md"] == "scraped"

    gorvath = _strategy_row("Vexing Spire", "Gorvath")  # created this run, then given its strategy
    assert gorvath["strategy_md"] == "Burn the adds." and gorvath["last_edited_by"] == "ai-research"

    zone = _zone_row("Vexing Spire")
    assert zone["overview_md"] == "Clear the courtyard first."
    assert zone["last_edited_by"] == "ai-research"
    zrevs = raids_module.catalogue.list_zone_revisions(zone["id"])
    assert zrevs[0]["after_md"] == "Clear the courtyard first." and zrevs[0]["edit_note"] == "researched strategy"
    assert stats["strategies_written"] == 2 and stats["overviews_written"] == 1


def test_empty_text_writes_nothing_to_raids(schemas):
    _zone(schemas[0], 1, "Vexing Spire")
    loader.apply_zone(_content("Vexing Spire", [_enc("Zelka", strategy="   ")], overview_md=""))
    assert _zone_row("Vexing Spire") is None


def test_manual_text_skipped_then_overwritten_with_flag(schemas):
    from backend.server.api.raid_strategies import _write_overview_sync

    _zone(schemas[0], 1, "Vexing Spire")
    _encounter(schemas[0], 1, 1, ["Zelka"])
    _seed_person_strategy("Vexing Spire", "Zelka", "Written by a raid leader.")
    _write_overview_sync(
        zone_name="Vexing Spire", markdown="Officer notes.", editor_discord_id=PERSON, expansion_short="TSO"
    )
    data = _content("Vexing Spire", [_enc("Zelka", strategy="Researched.")], overview_md="Researched overview.")

    stats = loader.apply_zone(data)
    assert stats["strategies_skipped"] == 1 and stats["overviews_skipped"] == 1
    assert _strategy_row("Vexing Spire", "Zelka")["strategy_md"] == "Written by a raid leader."
    assert _zone_row("Vexing Spire")["overview_md"] == "Officer notes."

    stats = loader.apply_zone(data, overwrite_manual=True)
    assert stats["strategies_written"] == 1 and stats["overviews_written"] == 1
    row = _strategy_row("Vexing Spire", "Zelka")
    assert row["strategy_md"] == "Researched." and row["last_edited_by"] == "ai-research"
    assert _zone_row("Vexing Spire")["overview_md"] == "Researched overview."


def test_earlier_ai_pass_is_protected_but_own_output_is_not(schemas):
    _zone(schemas[0], 1, "Vexing Spire")
    _encounter(schemas[0], 1, 1, ["Zelka"])
    _encounter(schemas[0], 1, 2, ["Gorvath"])
    with raids_module.catalogue.init_db() as conn:
        zid = raids_module.catalogue.upsert_raid_zone(
            conn, zone_name="Vexing Spire", expansion_short="TSO", source=raids_module.SOURCE_MANUAL
        )
        raids_module.catalogue.upsert_raid_encounter(
            conn, raid_zone_id=zid, mob_name="Zelka", strategy_md="polished", source="manual", edited_by="ai-polish"
        )
        raids_module.catalogue.upsert_raid_encounter(
            conn, raid_zone_id=zid, mob_name="Gorvath", strategy_md="v1", source="manual", edited_by="ai-research"
        )
    stats = loader.apply_zone(_content("Vexing Spire", [_enc("Zelka", strategy="new"), _enc("Gorvath", strategy="v2")]))
    assert _strategy_row("Vexing Spire", "Zelka")["strategy_md"] == "polished"
    assert _strategy_row("Vexing Spire", "Gorvath")["strategy_md"] == "v2"
    assert stats["strategies_skipped"] == 1 and stats["strategies_written"] == 1


# ---------------------------------------------------------------------------
# Dry run, idempotency, unknown zones, dungeon tag, zone resolution
# ---------------------------------------------------------------------------


def test_dry_run_writes_nothing(schemas, capsys):
    _zone(schemas[0], 1, "Vexing Spire", types=("group",))
    data = _content(
        "Vexing Spire",
        [_enc("Zelka", others=["Morrun"], strategy="Researched.")],
        overview_md="Overview.",
        dungeon=True,
    )
    stats = loader.apply_zone(data, dry_run=True)

    assert stats["encounters_created"] == 1 and stats["strategies_written"] == 1
    assert stats["overviews_written"] == 1 and stats["dungeon_tagged"] == 1
    assert _bosses("Vexing Spire") == []
    assert _zone_row("Vexing Spire") is None
    assert "dungeon" not in zones_module.catalogue.find_by_name("Vexing Spire")["types"]
    assert "[dry-run] would create encounter 'Zelka'" in capsys.readouterr().out


def test_second_run_is_a_no_op(schemas, tmp_path, capsys):
    _zone(schemas[0], 1, "Vexing Spire", types=("group",))
    _encounter(schemas[0], 1, 1, ["Brask"])
    path = tmp_path / "spire.json"
    path.write_text(
        json.dumps(
            _content(
                "Vexing Spire",
                [_enc("Brask", strategy="Kite him."), _enc("Zelka", others=["Morrun"], strategy="Burn.")],
                overview_md="Overview.",
                dungeon=True,
            )
        ),
        encoding="utf-8",
    )
    assert loader.main(["--in", str(path)]) == 0
    first = capsys.readouterr().out
    assert "RESTART NEEDED" in first

    assert loader.main(["--in", str(path)]) == 0
    second = capsys.readouterr().out
    assert re.search(r"^\s+changes\s+0$", second, re.MULTILINE)
    assert "No changes: no restart needed." in second
    assert _bosses("Vexing Spire") == [("Brask", 1, None, ["Brask"]), ("Zelka", 2, None, ["Zelka", "Morrun"])]


def test_text_only_change_needs_no_restart(schemas, tmp_path, capsys):
    _zone(schemas[0], 1, "Vexing Spire")
    _encounter(schemas[0], 1, 1, ["Zelka"])
    path = tmp_path / "spire.json"
    path.write_text(json.dumps(_content("Vexing Spire", [_enc("Zelka", strategy="Burn.")])), encoding="utf-8")
    assert loader.main(["--in", str(path)]) == 0
    assert "No restart needed" in capsys.readouterr().out


def test_unknown_zone_is_skipped(schemas, capsys):
    stats = loader.apply_zone(_content("Nowhere In Particular", [_enc("Zelka", strategy="x")]))
    assert stats["zones_unknown"] == 1 and _changes(stats) == 0
    assert "zone not in the zones catalogue: 'Nowhere In Particular'" in capsys.readouterr().out
    with pg_conn(schemas[1]) as conn:
        assert conn.execute("SELECT count(*) AS n FROM raid_zones").fetchone()["n"] == 0


def test_dungeon_flag_adds_the_type_once_and_never_removes(schemas):
    _zone(schemas[0], 1, "Vexing Spire", types=("group",))
    _zone(schemas[0], 2, "Old Crypt", types=("group", "dungeon"))
    stats = loader.apply_zone(_content("Vexing Spire", [], dungeon=True))
    assert stats["dungeon_tagged"] == 1
    assert sorted(zones_module.catalogue.find_by_name("Vexing Spire")["types"]) == ["dungeon", "group"]
    assert loader.apply_zone(_content("Vexing Spire", [], dungeon=True))["dungeon_tagged"] == 0
    # false (or absent) never takes a tag away
    loader.apply_zone(_content("Old Crypt", [], dungeon=False))
    assert "dungeon" in zones_module.catalogue.find_by_name("Old Crypt")["types"]


@pytest.mark.parametrize(
    ("catalogue_name", "aliases", "file_name"),
    [
        ("Kurn's Tower", ["Kurn's Tower (Zone)"], "Kurn's Tower"),  # carried-over SQLite shape
        ("Kurn's Tower", ["Kurn's Tower (Zone)"], "Kurn's Tower (Zone)"),
        ("Kurn's Tower (Zone)", [], "Kurn's Tower"),  # fresh build from the cleaned wiki JSON
    ],
)
def test_zone_suffix_resolves_either_way(schemas, catalogue_name, aliases, file_name):
    _zone(schemas[0], 1, catalogue_name, aliases=aliases)
    stats = loader.apply_zone(_content(file_name, [_enc("Warden Skarn", strategy="Stay spread.")]))
    assert stats["zones"] == 1 and stats["encounters_created"] == 1
    # Text is keyed by the catalogue's canonical name, as the site's routes key it.
    assert _strategy_row(catalogue_name, "Warden Skarn")["strategy_md"] == "Stay spread."


def test_invalid_file_is_reported_and_not_applied(schemas, tmp_path, capsys):
    _zone(schemas[0], 1, "Vexing Spire")
    bad = _content("Vexing Spire", [_enc("Zelka"), _enc("zelka")])
    (tmp_path / "bad.json").write_text(json.dumps(bad), encoding="utf-8")
    assert loader.main(["--in", str(tmp_path)]) == 1
    assert "duplicate primary_mob" in capsys.readouterr().out
    assert _bosses("Vexing Spire") == []


def test_reclassify_parses_resets_canonical_and_alias_names(schemas, monkeypatch):
    from backend.server.parses.db import store as parses_store

    _zone(schemas[0], 1, "Kurn's Tower", aliases=["Kurn's Tower (Zone)"])
    seen: list[str] = []
    monkeypatch.setattr(parses_store, "invalidate_is_player_cache", lambda zone=None: seen.append(zone) or 2)
    assert loader.reclassify_parses(_content("Kurn's Tower", [])) == 4
    assert seen == ["Kurn's Tower", "Kurn's Tower (Zone)"]
    seen.clear()
    assert loader.reclassify_parses(_content("Kurn's Tower", []), dry_run=True) == 0
    assert seen == []
