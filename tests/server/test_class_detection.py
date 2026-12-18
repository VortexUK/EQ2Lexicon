"""Class of a combatant voted from the fight's abilities (personas).

Unit tests use a tiny invented map so they do not move when the real one is
regenerated; the ingest tests pick names out of the real map.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from backend.server.parses import class_detection as cd
from backend.server.parses import db as parses_db
from backend.server.parses.models import AttackType, CombatantSnapshot
from backend.server.parses.pet_detection import classify_combatants
from tests.server.test_parses_ingest_classify import _combatant, _enc

_MAP = {
    "ice comet": ("Wizard",),
    "fusion": ("Wizard",),
    "ball of fire": ("Wizard",),
    "apocalypse": ("Warlock",),
    "absolution": ("Warlock",),
    "magi's shielding": ("Warlock", "Wizard"),
    "solar flare": ("Warlock", "Wizard"),
    "killing": ("Assassin",),
}


def _detect(names, census=None):
    return cd.detect_class(names, census, spell_map=_MAP)


def test_normalize_strips_numeral_and_case():
    assert cd.normalize("  Ice Comet VII ") == "ice comet"
    assert cd.normalize("Fusion") == "fusion"
    # A numeral inside the name is part of it.
    assert cd.normalize("Vox IV Strike") == "vox iv strike"


def test_one_mapped_ability_is_not_enough():
    verdict = _detect(["Ice Comet V", "Some Item Proc"])
    assert verdict.cls is None
    assert verdict.votes == 1


def test_two_abilities_decide():
    verdict = _detect(["Ice Comet V", "Fusion II", "Sword Swing"])
    assert verdict == cd.Detection("Wizard", 2, 2)


def test_tiers_of_one_spell_are_one_vote():
    assert _detect(["Ice Comet V", "Ice Comet VI"]).cls is None


def test_shared_line_plus_own_spell_gives_a_strict_lead():
    assert _detect(["Magi's Shielding", "Solar Flare", "Apocalypse"]).cls == "Warlock"
    assert _detect(["Magi's Shielding", "Solar Flare", "Apocalypse"], "Warlock").cls == "Warlock"


def test_tie_is_undecided():
    assert _detect(["Magi's Shielding", "Solar Flare"]).cls is None


def test_tie_keeps_the_census_class_when_it_is_a_leader():
    assert _detect(["Magi's Shielding", "Solar Flare"], "Wizard").cls == "Wizard"


def test_tie_with_an_unrelated_census_class_is_undecided():
    assert _detect(["Magi's Shielding", "Solar Flare"], "Templar").cls is None


def test_parse_beats_a_different_census_class():
    assert _detect(["Apocalypse", "Absolution III", "Solar Flare"], "Wizard").cls == "Warlock"


def test_contradicting_census_needs_three_abilities():
    assert _detect(["Apocalypse", "Absolution III"], "Templar").cls is None
    assert _detect(["Apocalypse", "Absolution III"]).cls == "Warlock"


def test_contradicting_census_needs_a_lead_of_two_over_it():
    # Warlock 3, Wizard 2: a lead of one over the Census class is too thin.
    used = ["Apocalypse", "Magi's Shielding", "Solar Flare"]
    assert _detect(used, "Wizard").cls is None
    assert _detect([*used, "Absolution"], "Wizard").cls == "Warlock"


def test_system_abilities_and_blanks_never_vote():
    assert _detect(["Killing", "killing", "", "  ", "Auto-Attack"]).cls is None


def test_detect_classes_only_for_the_given_names():
    abilities = [
        ("Alpha", "Ice Comet"),
        ("Alpha", "Fusion"),
        ("Fluffy", "Apocalypse"),
        ("Fluffy", "Absolution"),
        ("Beta", "Solar Flare"),
    ]
    out = cd.detect_classes(abilities, ["alpha", "Beta"], {"beta": "Wizard"}, spell_map=_MAP)
    assert out == {"alpha": "Wizard"}


def test_real_map_loads_with_every_class():
    lookup = cd.voting_map()
    classes = {c for group in lookup.values() for c in group}
    assert len(classes) == 26
    assert len(lookup) > 3000


def test_real_map_matches_the_parser_copy():
    """EQ2Parser embeds the same generated file; the voting layer must agree."""
    theirs = cd.MAP_PATH.parents[3] / "EQ2Parser" / "src" / "EQ2Parser.Core" / "Resources" / "spell_classes.json"
    if not theirs.exists():
        pytest.skip("EQ2Parser checkout not present next to this repo")
    ours = json.loads(Path(cd.MAP_PATH).read_text(encoding="utf-8"))["spells"]
    assert json.loads(theirs.read_text(encoding="utf-8"))["spells"] == ours


# ── pet detection keys on the Census class ──────────────────────────────────


def _ally(cid, name, **extra):
    return {"id": cid, "ally": 1, "name": name, "encdps": 1.0, "enchps": 0.0, **extra}


def test_a_class_voted_from_the_fight_does_not_confirm_a_player():
    rows = [
        _ally(1, "Alpha", cls="Wizard", cls_census="Wizard", cls_source="census"),
        _ally(2, "Beta", cls="Warlock", cls_census=None, cls_source="parse"),
        _ally(3, "Gamma", cls="Templar"),  # row from before cls_source existed
        _ally(4, "Delta", cls="Warlock", cls_census="Wizard", cls_source="parse"),
    ]
    assert classify_combatants(rows, "other") == {1: True, 2: False, 3: True, 4: True}


# ── ingest ──────────────────────────────────────────────────────────────────


def _unique_spells(cls: str, n: int = 3) -> list[str]:
    names = sorted(name for name, classes in cd.voting_map().items() if classes == (cls,))
    assert len(names) >= n
    return names[:n]


def _attack(combatant: str, ability: str, encid: str) -> AttackType:
    return AttackType(
        encid=encid,
        combatant_name=combatant,
        victim="Test Boss",
        swing_type=2,
        attack_name=ability,
        started_at=datetime(2026, 5, 24, 13, 51, 56),
        ended_at=datetime(2026, 5, 24, 13, 52, 42),
        duration_s=46,
        damage=100,
        encdps=1.0,
        char_dps=1.0,
        dps=1.0,
        average=1.0,
        median=1,
        min_hit=1,
        max_hit=1,
        resist=None,
        hits=1,
        crit_hits=0,
        blocked=0,
        misses=0,
        swings=1,
        to_hit=100.0,
        average_delay=0.0,
        crit_perc=0.0,
        crit_types=None,
    )


@pytest.fixture
def parses_conn(parses_db_path):
    conn = parses_db.store.init_db()
    try:
        yield conn
    finally:
        conn.close()


def _ingest(conn, encid, combatants, attacks, snapshots):
    from backend.server.api.parses.ingest import _insert_encounter_rows_sync

    with patch("backend.server.api.parses.ingest._classify_zone", return_value="other"):
        enc_id, _, _ = _insert_encounter_rows_sync(
            conn,
            _enc(encid=encid, zone="Antonica"),
            combatants=combatants,
            damage_types=[],
            attack_types=attacks,
            snapshots=snapshots,
            uploaded_by="Alpha",
            guild_name=None,
            source_dsn="test",
            world="Varsoon",
        )
    return enc_id


def _rows(conn):
    return {
        r["name"]: r for r in conn.execute("SELECT name, cls, cls_census, cls_source, level, is_player FROM combatants")
    }


def test_ingest_stores_the_class_played_not_the_census_class(parses_conn):
    encid = "persona1"
    combatants = [
        _combatant("Alpha", encid=encid, ally=True),  # Census: Wizard, plays Warlock
        _combatant("Bravo", encid=encid, ally=True),  # Census: Templar, nothing decisive
        _combatant("Charlie", encid=encid, ally=True),  # unknown to Census, plays Fury
        _combatant("Gibab", encid=encid, ally=True),  # pet-shaped name casting class spells
        _combatant("Test Boss", encid=encid, ally=False),
    ]
    attacks = (
        [_attack("Alpha", s, encid) for s in _unique_spells("Warlock")]
        + [_attack("Bravo", _unique_spells("Fury")[0], encid)]
        + [_attack("Charlie", s, encid) for s in _unique_spells("Fury")]
        + [_attack("Gibab", s, encid) for s in _unique_spells("Necromancer")]
        + [_attack("Test Boss", s, encid) for s in _unique_spells("Wizard")]
    )
    snapshots = {
        "Alpha": CombatantSnapshot(level=80, cls="Wizard"),
        "Bravo": CombatantSnapshot(level=80, cls="Templar"),
    }

    _ingest(parses_conn, encid, combatants, attacks, snapshots)
    rows = _rows(parses_conn)

    assert (rows["Alpha"]["cls"], rows["Alpha"]["cls_census"], rows["Alpha"]["cls_source"]) == (
        "Warlock",
        "Wizard",
        "parse",
    )
    assert (rows["Bravo"]["cls"], rows["Bravo"]["cls_source"]) == ("Templar", "census")
    assert (rows["Charlie"]["cls"], rows["Charlie"]["cls_census"], rows["Charlie"]["cls_source"]) == (
        "Fury",
        None,
        "parse",
    )
    # Not confirmed as a player by a voted class alone.
    assert rows["Charlie"]["is_player"] == 0
    assert rows["Gibab"]["cls"] is None and rows["Gibab"]["is_player"] == 0
    assert rows["Test Boss"]["cls"] is None


def test_census_fill_keeps_a_voted_class_and_fills_the_rest(parses_conn):
    from backend.server.api.parses.ingest import _update_snapshots_sync

    encid = "persona2"
    combatants = [
        _combatant("Alpha", encid=encid, ally=True),
        _combatant("Bravo", encid=encid, ally=True),
    ]
    attacks = [_attack("Alpha", s, encid) for s in _unique_spells("Warlock")]
    enc_id = _ingest(parses_conn, encid, combatants, attacks, None)

    with patch("backend.server.api.parses.ingest._classify_zone", return_value="other"):
        _update_snapshots_sync(
            enc_id,
            {
                "Alpha": CombatantSnapshot(level=80, cls="Wizard", ilvl=100.0),
                "Bravo": CombatantSnapshot(level=79, cls="Templar"),
            },
        )
    rows = _rows(parses_conn)

    alpha = rows["Alpha"]
    assert (alpha["cls"], alpha["cls_census"], alpha["cls_source"], alpha["level"]) == (
        "Warlock",
        "Wizard",
        "parse",
        80,
    )
    assert alpha["is_player"] == 1  # Census now knows the character
    bravo = rows["Bravo"]
    assert (bravo["cls"], bravo["cls_census"], bravo["cls_source"], bravo["level"]) == (
        "Templar",
        "Templar",
        "census",
        79,
    )


def test_detection_failure_does_not_lose_the_upload(parses_conn):
    encid = "persona3"
    combatants = [_combatant("Alpha", encid=encid, ally=True)]
    with patch("backend.server.parses.class_detection.detect_classes", side_effect=RuntimeError("boom")):
        _ingest(parses_conn, encid, combatants, [], {"Alpha": CombatantSnapshot(cls="Wizard")})
    assert _rows(parses_conn)["Alpha"]["cls"] == "Wizard"
