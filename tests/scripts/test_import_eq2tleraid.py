"""scripts/dev/import_eq2tleraid.py: eq2tleraid.com kill times -> manual kills.

The pure pieces (name resolution, the earliest-wins rule, the time guard)
and one end-to-end apply against leased zones + parses schemas with an
invented snapshot. Guild names here are invented.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from backend.server.api import rankings
from backend.server.parses import db as parses_db
from tests.fixtures.pg import pg_conn

REPO = Path(__file__).resolve().parents[2]


def _load_script():
    key = "_dev_import_eq2tleraid"
    spec = importlib.util.spec_from_file_location(key, REPO / "scripts" / "dev" / "import_eq2tleraid.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    spec.loader.exec_module(module)
    return module


imp = _load_script()

WORLD = "Varsoon"
T0 = 1_780_000_200  # 2026-05-29, a whole minute (tleraid times carry no seconds)
HOUR = 3600

# tleraid-shaped records, keyed like Firebase push ids.
X_EOF, X_ROK = "-Xeof", "-Xrok"
Z_EH, Z_CMF, Z_AVATARS, Z_FENS, Z_ODD = "-Zeh", "-Zcmf", "-Zav", "-Zfens", "-Zodd"
B_WUOSHI, B_RUMBLER, B_SAWTOOTH, B_MENACE, B_GROWTH, B_TANGRIN, B_ODD = (
    "-Bwuoshi",
    "-Brumbler",
    "-Bsaw",
    "-Bmenace",
    "-Bgrowth",
    "-Btangrin",
    "-Bodd",
)

EXPANSIONS = {X_EOF: {"name": "Echoes of Faydwer"}, X_ROK: {"name": "Rise of Kunark"}}
ZONES = {
    Z_EH: {"expansion": X_EOF, "name": "EH"},
    Z_CMF: {"expansion": X_EOF, "name": "CMF"},
    Z_AVATARS: {"expansion": X_EOF, "name": "Avatars"},
    Z_FENS: {"expansion": X_ROK, "name": "Fens"},
    Z_ODD: {"expansion": X_ROK, "name": "Nowhere"},
}
BOSSES = {
    B_WUOSHI: {"expansion": X_EOF, "zone": Z_EH, "name": "Wuoshi", "points": 26},
    B_RUMBLER: {"expansion": X_EOF, "zone": Z_EH, "name": "The Earth Rumbler", "points": 26},
    B_SAWTOOTH: {"expansion": X_EOF, "zone": Z_EH, "name": "Sawtooth the Ancient", "points": 26},
    B_MENACE: {"expansion": X_EOF, "zone": Z_CMF, "name": "The Clockwork Menace", "points": 26},
    B_GROWTH: {"expansion": X_EOF, "zone": Z_AVATARS, "name": "Growth", "points": 54},
    B_TANGRIN: {"expansion": X_ROK, "zone": Z_FENS, "name": "The Tangrin", "points": 1},
    B_ODD: {"expansion": X_ROK, "zone": Z_ODD, "name": "Nobody", "points": 1},
}


def _iso(t: int) -> str:
    import datetime as dt

    return dt.datetime.fromtimestamp(t, dt.UTC).strftime("%Y-%m-%dT%H:%M:00.000Z")


def _guild(name: str, kills: dict[str, int]) -> dict:
    return {"name": name, "bossProgression": {b: {"points": 1, "timestamp": _iso(t)} for b, t in kills.items()}}


GUILDS = {
    "-Gcopper": _guild(
        "Copper Kettle Society",
        {
            B_WUOSHI: T0,
            B_RUMBLER: T0 + HOUR,
            B_SAWTOOTH: T0 + 2 * HOUR,
            B_MENACE: T0 + 3 * HOUR,
            B_GROWTH: T0 + 4 * HOUR,
        },
    ),
    "-Gtide": _guild(
        "Tide and Tallow", {B_WUOSHI: T0 + 5 * HOUR, B_TANGRIN: T0 + 6 * HOUR, B_ODD: T0 + 7 * HOUR, "-Bgone": T0}
    ),
}
COLLECTIONS = {"expansion": EXPANSIONS, "zone": ZONES, "boss": BOSSES, "guild": GUILDS}

ROSTER = {
    ("EoF", "The Emerald Halls"): ["Wuoshi", "The Segmented Rumbler", "Sawtooth the Ancient"],
    ("EoF", "The Clockwork Menace Factory"): ["Clockwork Menace"],
}


# ---------------------------------------------------------------------------
# Pure pieces
# ---------------------------------------------------------------------------


def test_parse_timestamp_reads_tleraid_utc_minutes() -> None:
    assert imp.parse_timestamp("2026-06-15T03:37:00.000Z") == 1_781_494_620
    with pytest.raises(ValueError):
        imp.parse_timestamp("")


def test_resolve_boss_applies_aliases_and_case() -> None:
    assert imp.resolve_boss("EoF", "The Emerald Halls", "The Earth Rumbler", ROSTER) == "The Segmented Rumbler"
    assert imp.resolve_boss("EoF", "The Emerald Halls", "WUOSHI", ROSTER) == "Wuoshi"
    assert imp.resolve_boss("EoF", "The Clockwork Menace Factory", "The Clockwork Menace", ROSTER) == "Clockwork Menace"
    assert imp.resolve_boss("EoF", "The Emerald Halls", "Nobody", ROSTER) is None


def test_resolve_kills_maps_zones_specials_and_reports_the_rest() -> None:
    res = imp.resolve_kills(imp.Snapshot.from_collections(COLLECTIONS), ROSTER)
    by = {(k.guild, k.target): k for k in res.kills}
    assert by[("Copper Kettle Society", "The Segmented Rumbler")].zone == "The Emerald Halls"
    assert by[("Copper Kettle Society", "Avatar of Growth")].special == "Avatar of Growth"
    assert by[("Copper Kettle Society", "Avatar of Growth")].xpac == "EoF"
    assert by[("Tide and Tallow", "The Tangrin")].special == "The Tangrin"
    assert by[("Tide and Tallow", "The Tangrin")].xpac == "RoK"
    assert by[("Tide and Tallow", "Wuoshi")].killed_at == T0 + 5 * HOUR
    assert len(res.kills) == 7
    assert sorted(res.unresolved) == [
        "Tide and Tallow: 'Nobody' is in an unmapped tleraid zone 'Nowhere'",
        "Tide and Tallow: boss id -Bgone no longer exists on tleraid",
    ]


def test_resolve_guild_alias() -> None:
    assert imp.resolve_guild("Cheese & Burn") == "Cheese and Burn"
    assert imp.resolve_guild(" Dread Army ") == "Dread Army"


def test_decide_keeps_the_earliest_kill() -> None:
    assert imp.decide(None, 100) == "insert"
    assert imp.decide(200, 100) == "replace"
    assert imp.decide(100, 100) == "skip"
    assert imp.decide(50, 100) == "skip"


def test_check_killed_at_guards_launch_and_future() -> None:
    assert imp.check_killed_at(T0, min_killed_at=T0 + 1, now=T0 + 10) == "before the server launched"
    assert imp.check_killed_at(T0 + 3 * 86_400, min_killed_at=None, now=T0) == "in the future"
    assert imp.check_killed_at(T0, min_killed_at=T0, now=T0) is None


def test_missing_roster_names_sawtooth_only_for_expansions_in_play() -> None:
    thin = {("EoF", "The Emerald Halls"): ["Wuoshi"]}
    assert imp.missing_roster(thin, {"EoF"}) == ["Sawtooth the Ancient in The Emerald Halls (EoF)"]
    assert imp.missing_roster(thin, {"RoK"}) == []
    assert imp.missing_roster(ROSTER, {"EoF"}) == []


# ---------------------------------------------------------------------------
# Against the database
# ---------------------------------------------------------------------------


def _zone(schema: str, zone_id: int, name: str, xpac: str) -> None:
    with pg_conn(schema) as conn:
        conn.execute(
            "INSERT INTO zones (id, name, name_lower, expansion_short, expansion_name, "
            "expansion_confidence, expansion_source) VALUES (%s, %s, %s, %s, %s, 'test', 'test')",
            (zone_id, name, name.lower(), xpac, xpac),
        )
        conn.execute("INSERT INTO zone_types (zone_id, type) VALUES (%s, 'raid_x4')", (zone_id,))


def _encounter(schema: str, zone_id: int, position: int, name: str) -> None:
    with pg_conn(schema) as conn:
        enc_id = conn.execute(
            "INSERT INTO zone_encounters (zone_id, encounter_name, position) VALUES (%s, %s, %s) RETURNING id",
            (zone_id, name, position),
        ).fetchone()["id"]
        conn.execute(
            "INSERT INTO zone_encounter_mobs (encounter_id, mob_name, mob_name_lower, position) VALUES (%s, %s, %s, 0)",
            (enc_id, name, name.lower()),
        )


@pytest.fixture
def seeded(zones_schema: str, parses_db_path: str) -> tuple[str, str]:
    _zone(zones_schema, 1, "The Emerald Halls", "EoF")
    for i, name in enumerate(ROSTER[("EoF", "The Emerald Halls")], start=1):
        _encounter(zones_schema, 1, i, name)
    _zone(zones_schema, 2, "The Clockwork Menace Factory", "EoF")
    _encounter(zones_schema, 2, 1, "Clockwork Menace")
    rankings.invalidate_zones_cache(reclassify=False)
    return zones_schema, parses_db_path


def _rows(sql: str, params: tuple = ()) -> list[dict]:
    conn = parses_db.store.init_db()
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def test_store_snapshot_keeps_every_record_once(seeded) -> None:
    n = imp.store_snapshot(WORLD, T0, COLLECTIONS, write=False)
    assert n == len(EXPANSIONS) + len(ZONES) + len(BOSSES) + len(GUILDS)
    assert _rows("SELECT count(*) AS n FROM progression_imports")[0]["n"] == 0  # dry run rolled back

    assert imp.store_snapshot(WORLD, T0, COLLECTIONS, write=True) == n
    assert imp.store_snapshot(WORLD, T0, COLLECTIONS, write=True) == n  # re-store: no duplicates
    assert _rows("SELECT count(*) AS n FROM progression_imports")[0]["n"] == n

    fetched_at, snap = imp.load_snapshot(WORLD, None)
    assert fetched_at == T0
    assert snap.bosses[B_RUMBLER]["name"] == "The Earth Rumbler"
    assert snap.guilds["-Gtide"]["bossProgression"][B_TANGRIN]["timestamp"] == _iso(T0 + 6 * HOUR)


def test_load_snapshot_without_a_stored_one_says_so(seeded) -> None:
    with pytest.raises(SystemExit, match="run --fetch --write first"):
        imp.load_snapshot(WORLD, None)


def test_apply_writes_kills_specials_and_activity_earliest_wins(seeded) -> None:
    snap = imp.Snapshot.from_collections(COLLECTIONS)
    now = T0 + 30 * 86_400
    # An earlier curator kill of Wuoshi for Tide and Tallow (kept) and a later
    # one for Copper Kettle Society (replaced).
    conn = parses_db.store.init_db()
    try:
        conn.execute(
            "INSERT INTO progression_manual_kills (zone, boss, world, guild_name, killed_at, recorded_at) "
            "VALUES ('The Emerald Halls', 'Wuoshi', %s, 'Tide and Tallow', %s, %s), "
            "('The Emerald Halls', 'Wuoshi', %s, 'Copper Kettle Society', %s, %s)",
            (WORLD, T0 + HOUR, now, WORLD, T0 + 9 * HOUR, now),
        )
        conn.commit()
    finally:
        conn.close()

    dry = imp.apply_snapshot(WORLD, T0, snap, write=False, now=now, min_killed_at=T0 - 86_400)
    assert dry.counts == {("EoF", "insert"): 4, ("EoF", "replace"): 1, ("EoF", "skip"): 1, ("RoK", "insert"): 1}
    assert dry.specials_created == ["Avatar of Growth (EoF)", "The Tangrin (RoK)"]
    assert len(dry.unresolved) == 2 and not dry.refused
    assert _rows("SELECT count(*) AS n FROM progression_activity")[0]["n"] == 0  # rolled back

    done = imp.apply_snapshot(WORLD, T0, snap, write=True, now=now, min_killed_at=T0 - 86_400)
    assert done.counts == dry.counts

    live = _rows(
        "SELECT guild_name, zone, boss, special_id, killed_at, note, recorded_by FROM progression_manual_kills "
        "WHERE deleted_at IS NULL ORDER BY guild_name, killed_at"
    )
    assert [(r["guild_name"], r["boss"] or r["special_id"] is not None, r["killed_at"]) for r in live] == [
        ("Copper Kettle Society", "Wuoshi", T0),
        ("Copper Kettle Society", "The Segmented Rumbler", T0 + HOUR),
        ("Copper Kettle Society", "Sawtooth the Ancient", T0 + 2 * HOUR),
        ("Copper Kettle Society", "Clockwork Menace", T0 + 3 * HOUR),
        ("Copper Kettle Society", True, T0 + 4 * HOUR),
        ("Tide and Tallow", "Wuoshi", T0 + HOUR),  # the curator's earlier kill stays
        ("Tide and Tallow", True, T0 + 6 * HOUR),
    ]
    assert all(r["note"] == imp.NOTE and r["recorded_by"] is None for r in live if r["note"])
    replaced = _rows("SELECT guild_name, killed_at FROM progression_manual_kills WHERE deleted_at IS NOT NULL")
    assert replaced == [{"guild_name": "Copper Kettle Society", "killed_at": T0 + 9 * HOUR}]

    specials = _rows(
        "SELECT name, name_key, expansion_short, points_top, points_floor FROM progression_specials ORDER BY name"
    )
    assert specials == [
        {
            "name": "Avatar of Growth",
            "name_key": "avatar of growth",
            "expansion_short": "EoF",
            "points_top": 100,
            "points_floor": 50,
        },
        {
            "name": "The Tangrin",
            "name_key": "the tangrin",
            "expansion_short": "RoK",
            "points_top": 100,
            "points_floor": 50,
        },
    ]

    acts = _rows(
        "SELECT action, actor, actor_name, guild_name, target, zone, detail FROM progression_activity ORDER BY id"
    )
    assert [a["action"] for a in acts].count("special_added") == 2
    imported = [a for a in acts if a["action"] == "kill_imported"]
    assert len(imported) == 6
    assert all(a["actor"] is None and a["actor_name"] == imp.ACTOR_NAME for a in acts)
    rumbler = next(a for a in imported if a["target"] == "The Segmented Rumbler")
    assert rumbler["zone"] == "The Emerald Halls"
    detail = rumbler["detail"] if isinstance(rumbler["detail"], dict) else json.loads(rumbler["detail"])
    assert detail == {"source": "eq2tleraid", "fetched_at": T0, "killed_at": T0 + HOUR, "replaced": None}
    wuoshi = next(a for a in imported if a["target"] == "Wuoshi" and a["guild_name"] == "Copper Kettle Society")
    wd = wuoshi["detail"] if isinstance(wuoshi["detail"], dict) else json.loads(wuoshi["detail"])
    assert wd["replaced"] is not None

    # A second apply is a no-op: every kill is already the earliest.
    again = imp.apply_snapshot(WORLD, T0, snap, write=True, now=now, min_killed_at=T0 - 86_400)
    assert again.counts == {("EoF", "skip"): 6, ("RoK", "skip"): 1}
    assert again.specials_created == []


def test_apply_refuses_impossible_times_without_writing_them(seeded) -> None:
    snap = imp.Snapshot.from_collections(COLLECTIONS)
    done = imp.apply_snapshot(WORLD, T0, snap, write=True, now=T0 + 10 * HOUR, min_killed_at=T0 + 1)
    assert done.counts[("EoF", "refused")] == 1  # Wuoshi at T0 is before launch
    assert done.refused == [f"Copper Kettle Society: Wuoshi at {T0} is before the server launched"]
    assert (
        _rows(
            "SELECT count(*) AS n FROM progression_manual_kills WHERE boss = 'Wuoshi' AND guild_name = 'Copper Kettle Society'"
        )[0]["n"]
        == 0
    )


def test_apply_stops_when_sawtooth_is_missing(zones_schema: str, parses_db_path: str) -> None:
    _zone(zones_schema, 1, "The Emerald Halls", "EoF")
    _encounter(zones_schema, 1, 1, "Wuoshi")
    with pytest.raises(SystemExit, match="Sawtooth the Ancient in The Emerald Halls"):
        imp.apply_snapshot(WORLD, T0, imp.Snapshot.from_collections(COLLECTIONS), write=True, now=T0 + 10 * HOUR)
    assert _rows("SELECT count(*) AS n FROM progression_manual_kills")[0]["n"] == 0


def test_special_named_after_a_curated_boss_is_refused(seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(imp.SPECIAL_ZONES, ("EoF", "Avatars"), "Wuoshi")
    monkeypatch.setitem(imp.SPECIALS, "Wuoshi", "EoF")
    with pytest.raises(SystemExit, match="curated boss name"):
        imp.apply_snapshot(WORLD, T0, imp.Snapshot.from_collections(COLLECTIONS), write=True, now=T0 + 10 * HOUR)
