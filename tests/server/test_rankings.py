from __future__ import annotations

from backend.server.api.rankings import _apply_percentiles, _normalise_boss_key, _scope_for


def _zones_data(encounters: set[tuple[str, str]]) -> tuple[dict, list[dict], list[dict], set[str]]:
    """A ``_cached_zones_data()`` value curating exactly ``encounters`` — a set
    of ``(zone, boss)`` raid pairs, each a single-mob encounter named after its
    mob. Only curated encounters rank, so a fixture kill ranks only when its
    (zone, title) is listed here."""
    index: dict[str, list[tuple[str, str]]] = {}
    bosses_by_zone: dict[str, list[str]] = {}
    for zone, boss in sorted(encounters):
        index.setdefault(_normalise_boss_key(boss), []).append((zone, boss))
        bosses_by_zone.setdefault(zone, []).append(boss)
    raid_tree = [{"zone": z, "expansion": None, "expansion_name": None, "bosses": b} for z, b in bosses_by_zone.items()]
    return index, raid_tree, [], set(bosses_by_zone)


class TestApplyPercentiles:
    def test_leader_is_100_rest_relative(self):
        rows = [{"score": 1000.0}, {"score": 500.0}, {"score": 250.0}]
        _apply_percentiles(rows, score_key="score", higher_better=True)
        assert [r["percentile"] for r in rows] == [100, 50, 25]

    def test_single_entry_is_100(self):
        rows = [{"score": 42.0}]
        _apply_percentiles(rows, score_key="score", higher_better=True)
        assert rows[0]["percentile"] == 100

    def test_speed_lower_time_is_better(self):
        rows = [{"duration_s": 100}, {"duration_s": 200}]
        _apply_percentiles(rows, score_key="duration_s", higher_better=False)
        assert [r["percentile"] for r in rows] == [100, 50]

    def test_empty_is_zero(self):
        rows = [{"score": 0.0}]
        _apply_percentiles(rows, score_key="score", higher_better=True)
        assert rows[0]["percentile"] == 0


class TestScopeFor:
    def test_group(self):
        assert _scope_for(2) == "group" and _scope_for(6) == "group"

    def test_raid(self):
        assert _scope_for(7) == "raid" and _scope_for(24) == "raid"

    def test_solo_and_zero_excluded(self):
        assert _scope_for(1) is None and _scope_for(0) is None

    def test_large_raid_not_capped(self):
        # EQ2 ACT counts mercs/pets/swap-ins, so a 24-player raid often tallies
        # higher. Anything above the group max is a raid — never dropped.
        assert _scope_for(25) == "raid"
        assert _scope_for(30) == "raid"  # the real Wuoshi kill counted 30


from backend.server.api.rankings import _build_character_board


def _kill(eid, *, zone, title, pcount, combatants):
    return {
        "id": eid,
        "title": title,
        "zone": zone,
        "guild_name": "Exordium",
        "started_at": 1700000000,
        "duration_s": 60,
        "player_count": pcount,
        "scope": "raid",
        "combatants": combatants,
    }


def _c(name, cls, encdps, *, ally=1, guild="Exordium", level=95, ilvl=None):
    return {
        "name": name,
        "cls": cls,
        "ally": ally,
        "encdps": encdps,
        "enchps": 0.0,
        "guild_name": guild,
        "level": level,
        "ilvl": ilvl,
    }


class TestCharacterBoard:
    def test_keeps_personal_best_per_character(self):
        kills = [
            _kill(1, zone="Z", title="Tarinax", pcount=24, combatants=[_c("Menludiir", "Wizard", 500.0)]),
            _kill(2, zone="Z", title="Tarinax", pcount=24, combatants=[_c("Menludiir", "Wizard", 900.0)]),
        ]
        rows, classes = _build_character_board(kills, size="raid", zone="Z", boss="Tarinax", metric="dps")
        assert len(rows) == 1
        assert rows[0]["score"] == 900.0 and rows[0]["encounter_id"] == 2
        assert classes == ["Wizard"]

    def test_percentile_relative_to_board_leader(self):
        # Only the top scorer is 100%; the rest scale by score vs the leader,
        # across the whole board (not per class) — fixes the "all 100%" bug when
        # each resolved character is a different class.
        kills = [
            _kill(
                1,
                zone="Z",
                title="Tarinax",
                pcount=24,
                combatants=[
                    _c("A", "Wizard", 900.0),
                    _c("B", "Brigand", 450.0),
                    _c("H", "Templar", 90.0),
                ],
            )
        ]
        rows, classes = _build_character_board(kills, size="raid", zone="Z", boss="Tarinax", metric="dps")
        _apply_percentiles(rows, score_key="score", higher_better=True)
        pct = {r["name"]: r["percentile"] for r in rows}
        assert pct["A"] == 100  # leader
        assert pct["B"] == 50  # 450/900
        assert pct["H"] == 10  # 90/900
        assert classes == ["Brigand", "Templar", "Wizard"]

    def test_excludes_unresolved_class_and_pets(self):
        kills = [
            _kill(
                1,
                zone="Z",
                title="Tarinax",
                pcount=24,
                combatants=[
                    _c("Menludiir", "Wizard", 900.0),
                    _c("Nopclass", None, 800.0),  # unresolved class -> excluded
                    _c("a pet thing", "Wizard", 700.0),  # multi-word -> excluded
                    _c("Enemy", "Wizard", 999.0, ally=0),  # not ally -> excluded
                ],
            )
        ]
        rows, _ = _build_character_board(kills, size="raid", zone="Z", boss="Tarinax", metric="dps")
        assert [r["name"] for r in rows] == ["Menludiir"]

    def test_dedupes_case_insensitively(self):
        kills = [
            _kill(1, zone="Z", title="Tarinax", pcount=24, combatants=[_c("Menludiir", "Wizard", 500.0)]),
            _kill(2, zone="Z", title="Tarinax", pcount=24, combatants=[_c("menludiir", "Wizard", 900.0)]),
        ]
        rows, _ = _build_character_board(kills, size="raid", zone="Z", boss="Tarinax", metric="dps")
        assert len(rows) == 1
        assert rows[0]["score"] == 900.0  # same character, higher score kept

    def test_unsupported_metric_raises(self):
        import pytest as _pytest

        with _pytest.raises(ValueError):
            _build_character_board([], size="raid", zone="Z", boss="Tarinax", metric="speed")

    def test_carries_character_ilvl(self):
        kills = [
            _kill(1, zone="Z", title="Tarinax", pcount=24, combatants=[_c("Menludiir", "Wizard", 900.0, ilvl=372.2)])
        ]
        rows, _ = _build_character_board(kills, size="raid", zone="Z", boss="Tarinax", metric="dps")
        assert rows[0]["ilvl"] == 372.2


from backend.server.api.rankings import _build_filters, _build_guild_dps_board, _build_speed_board


class TestSpeedBoard:
    def test_best_time_per_guild(self):
        kills = [
            {
                "id": 1,
                "title": "Tarinax",
                "zone": "Z",
                "guild_name": "Exordium",
                "started_at": 1,
                "duration_s": 200,
                "player_count": 24,
                "scope": "raid",
                "combatants": [],
            },
            {
                "id": 2,
                "title": "Tarinax",
                "zone": "Z",
                "guild_name": "Exordium",
                "started_at": 2,
                "duration_s": 168,
                "player_count": 24,
                "scope": "raid",
                "combatants": [],
            },
            {
                "id": 3,
                "title": "Tarinax",
                "zone": "Z",
                "guild_name": "Misfits",
                "started_at": 3,
                "duration_s": 211,
                "player_count": 24,
                "scope": "raid",
                "combatants": [],
            },
        ]
        rows = _build_speed_board(kills, size="raid", zone="Z", boss="Tarinax")
        _apply_percentiles(rows, score_key="duration_s", higher_better=False)
        assert [r["guild_name"] for r in rows] == ["Exordium", "Misfits"]
        assert rows[0]["duration_s"] == 168 and rows[0]["encounter_id"] == 2
        # Fastest = 100%; slower scales by fastest/this (168/211 ≈ 80).
        assert rows[0]["percentile"] == 100 and rows[1]["percentile"] == 80

    def test_excludes_unresolved_guild(self):
        kills = [
            {
                "id": 1,
                "title": "Tarinax",
                "zone": "Z",
                "guild_name": None,
                "started_at": 1,
                "duration_s": 100,
                "player_count": 24,
                "scope": "raid",
                "combatants": [],
            }
        ]
        assert _build_speed_board(kills, size="raid", zone="Z", boss="Tarinax") == []

    def test_ilvl_is_raid_average(self):
        # Averages resolved players' ilvls; pets/unresolved ilvls excluded.
        kills = [
            _kill(
                1,
                zone="Z",
                title="Tarinax",
                pcount=24,
                combatants=[
                    _c("Menludiir", "Wizard", 900.0, ilvl=400.0),
                    _c("Buddy", "Templar", 100.0, ilvl=300.0),
                    _c("Nogeared", "Brigand", 50.0, ilvl=None),  # no ilvl -> excluded
                    _c("a pet thing", "Wizard", 80.0, ilvl=999.0),  # not a player -> excluded
                ],
            )
        ]
        rows = _build_speed_board(kills, size="raid", zone="Z", boss="Tarinax")
        assert rows[0]["ilvl"] == 350.0  # mean(400, 300)


class TestGuildDpsBoard:
    def test_best_raid_dps_per_guild(self):
        # Two Exordium kills — the higher summed player encDPS wins; the pet
        # never counts toward the raid total. Fully derived from existing
        # kills, so historic data ranks retroactively.
        kills = [
            _kill(
                1,
                zone="Z",
                title="Tarinax",
                pcount=24,
                combatants=[
                    _c("Menludiir", "Wizard", 900.0),
                    _c("Buddy", "Templar", 100.0),
                    _c("a pet thing", "Wizard", 500.0),  # not a player
                ],
            ),
            _kill(
                2,
                zone="Z",
                title="Tarinax",
                pcount=24,
                combatants=[
                    _c("Menludiir", "Wizard", 700.0),
                    _c("Buddy", "Templar", 100.0),
                ],
            ),
            {
                "id": 3,
                "title": "Tarinax",
                "zone": "Z",
                "guild_name": "Misfits",
                "started_at": 3,
                "duration_s": 211,
                "player_count": 24,
                "scope": "raid",
                "combatants": [_c("Rival", "Assassin", 800.0, guild="Misfits")],
            },
        ]
        rows = _build_guild_dps_board(kills, size="raid", zone="Z", boss="Tarinax")
        _apply_percentiles(rows, score_key="score", higher_better=True)
        assert [r["guild_name"] for r in rows] == ["Exordium", "Misfits"]
        assert rows[0]["score"] == 1000.0 and rows[0]["encounter_id"] == 1
        assert rows[1]["score"] == 800.0
        assert rows[0]["percentile"] == 100
        assert all(r["kind"] == "guild" for r in rows)

    def test_unresolved_guild_and_zero_dps_excluded(self):
        kills = [
            _kill(1, zone="Z", title="Tarinax", pcount=24, combatants=[_c("Menludiir", "Wizard", 0.0)]),
            {
                "id": 2,
                "title": "Tarinax",
                "zone": "Z",
                "guild_name": None,
                "started_at": 1,
                "duration_s": 100,
                "player_count": 24,
                "scope": "raid",
                "combatants": [_c("Someone", "Wizard", 500.0, guild=None)],
            },
        ]
        assert _build_guild_dps_board(kills, size="raid", zone="Z", boss="Tarinax") == []


class TestFilters:
    def test_tree_without_curated_zones_is_empty(self):
        """Curation is the only source of dropdown entries: with an empty
        zones catalogue there are no raid or group scopes and no expansions
        (kills never add zones, bosses or an "Other" bucket)."""
        from unittest.mock import patch

        with patch("backend.server.api.rankings._cached_zones_data", return_value=({}, [], [], set())):
            tree = _build_filters()
        assert tree == {"scopes": [], "raid_expansions": [], "default_expansion": None}

    def test_tree_includes_dungeons_from_curated_overlay(self):
        """Dungeons come from the zones catalogue 'dungeon' type overlay, with
        ALL curated zones appearing even when no group-scope kills exist
        yet (so the rankings UI shows what's being tracked, not what's
        been farmed)."""
        from unittest.mock import patch

        dungeon_tree = [
            {
                "zone": "Crypt of Valdoon",
                "expansion": "EoF",
                "expansion_name": "Echoes of Faydwer",
                "bosses": ["Elenorel", "Irodal", "Count Valdoon"],
            },
            {
                "zone": "Shard of Fear",
                "expansion": "EoF",
                "expansion_name": "Echoes of Faydwer",
                "bosses": ["The Skeletal Lord", "Terror"],
            },
        ]
        with patch("backend.server.api.rankings._cached_zones_data", return_value=({}, [], dungeon_tree, set())):
            # No kills involved — curated dungeons appear in the tree regardless.
            tree = _build_filters()
        group_scope = next((s for s in tree["scopes"] if s["key"] == "group"), None)
        assert group_scope is not None, "group scope missing despite curated dungeons"
        names = {z["zone"] for z in group_scope["zones"]}
        assert names == {"Crypt of Valdoon", "Shard of Fear"}
        # Each curated dungeon zone carries its expansion so the frontend
        # can xpac-filter the Dungeons dropdown parallel to Raids.
        assert all(z["expansion"] == "EoF" for z in group_scope["zones"])

    def test_raid_tree_comes_from_zones_db_only_no_other_expansion(self):
        from unittest.mock import patch

        # the zones catalogue supplies the full raid structure (wing order
        # preserved) and nothing else: no "Other" expansion for uncurated zones.
        raid_tree = [{"zone": "Veeshan's Peak", "expansion": "RoK", "bosses": ["Kluzen", "Nexona", "Phara Dar"]}]
        with patch("backend.server.api.rankings._cached_zones_data", return_value=({}, raid_tree, [], set())):
            tree = _build_filters()
        assert {s["key"] for s in tree["scopes"]} == {"raid"}
        raid = next(s for s in tree["scopes"] if s["key"] == "raid")
        # the zones catalogue zone only, bosses in wing order (not alphabetical).
        assert [z["zone"] for z in raid["zones"]] == ["Veeshan's Peak"]
        assert raid["zones"][0]["bosses"] == ["Kluzen", "Nexona", "Phara Dar"]
        assert raid["zones"][0]["expansion"] == "RoK"
        assert [e["short"] for e in tree["raid_expansions"]] == ["RoK"]

    def test_expansion_list_and_default(self):
        from unittest.mock import patch

        from backend.server import server_context

        raid_tree = [
            {"zone": "VP", "expansion": "RoK", "expansion_name": "Rise of Kunark", "bosses": ["Phara Dar"]},
            {"zone": "EH", "expansion": "EoF", "expansion_name": "Echoes of Faydwer", "bosses": ["Wuoshi"]},
        ]

        def _srv(xpac):
            from backend.server.server_context import Server

            return Server("Varsoon", "varsoon", "Varsoon", 50, xpac, None)

        with patch("backend.server.api.rankings._cached_zones_data", return_value=({}, raid_tree, [], set())):
            with patch("backend.server.api.rankings.current_server", return_value=_srv(None)):
                f = _build_filters()
                # newest expansion first; each raid zone tagged with its expansion.
                assert [e["short"] for e in f["raid_expansions"]] == ["RoK", "EoF"]
                assert f["raid_expansions"][0]["name"] == "Rise of Kunark"
                assert f["default_expansion"] == "RoK"  # no xpac → most recent
                raid = next(s for s in f["scopes"] if s["key"] == "raid")
                assert {z["zone"]: z["expansion"] for z in raid["zones"]} == {"VP": "RoK", "EH": "EoF"}

            with patch("backend.server.api.rankings.current_server", return_value=_srv("EoF")):
                assert _build_filters()["default_expansion"] == "EoF"  # short code

            with patch("backend.server.api.rankings.current_server", return_value=_srv("Echoes of Faydwer")):
                assert _build_filters()["default_expansion"] == "EoF"  # full name

            with patch("backend.server.api.rankings.current_server", return_value=_srv("echoes of faydwer")):
                assert _build_filters()["default_expansion"] == "EoF"  # case-insensitive

            with patch("backend.server.api.rankings.current_server", return_value=_srv("ZZZ")):
                assert _build_filters()["default_expansion"] == "RoK"  # invalid → most recent

    def test_resolve_boss_uses_zones_db_and_uncurated_never_ranks(self):
        from unittest.mock import patch

        from backend.server.api.rankings import _resolve_boss

        index = {
            "phara dar": [("Veeshan's Peak", "Phara Dar")],
            "d'lizta cheroon": [("The Poet's Palace", "D'Lizta Cheroon")],
        }
        with patch("backend.server.api.rankings._cached_zones_data", return_value=(index, [], [], set())):
            # Matches the zones catalogue → canonical zone + encounter.
            assert _resolve_boss("Phara Dar", "ACT Zone Name") == (True, "Veeshan's Peak", "Phara Dar")
            # Unknown to the zones catalogue → never ranks; ACT zone/title kept verbatim.
            assert _resolve_boss("Tarinax", "Vetrovia") == (False, "Vetrovia", "Tarinax")
            # Trash never ranks either.
            assert _resolve_boss("a decaying skeleton", "Vetrovia")[0] is False
            # "Phara Dar" IS in the index but its canonical zone is "Veeshan's
            # Peak", not "Crypt" — a single candidate resolves regardless of
            # the upload's zone.
            assert _resolve_boss("Phara Dar", "Crypt") == (True, "Veeshan's Peak", "Phara Dar")
            # Apostrophe-variant normalisation: parse ships U+2019, index key uses ASCII ' — must match.
            assert _resolve_boss("D’Lizta Cheroon", "Poet's Palace") == (
                True,
                "The Poet's Palace",
                "D'Lizta Cheroon",
            )


import time as _time

import pytest

from backend.server.parses import db as pdb
from backend.server.parses.models import Combatant, CombatantSnapshot, Encounter


def _ins(conn, encid, title, *, success, players, guild, duration):
    enc = Encounter(
        encid=encid,
        title=title,
        zone="Vetrovia",
        started_at=None,
        ended_at=None,
        duration_s=duration,
        total_damage=1,
        encdps=1.0,
        kills=1,
        deaths=0,
        success_level=success,
    )
    eid = pdb.store.insert_encounter(
        conn, enc, source_dsn="eq2act", ingested_at=int(_time.time()), uploaded_by="Up", guild_name=guild
    )
    combs = [
        Combatant(
            encid=encid,
            name=f"P{i}",
            ally=True,
            started_at=None,
            ended_at=None,
            duration_s=duration,
            damage=1,
            damage_perc=0.0,
            kills=0,
            healed=0,
            healed_perc=0.0,
            crit_heals=0,
            heals=0,
            cure_dispels=0,
            power_drain=0,
            power_replenish=0,
            dps=0.0,
            encdps=float(100 - i),
            enchps=0.0,
            hits=0,
            crit_hits=0,
            blocked=0,
            misses=0,
            swings=0,
            heals_taken=0,
            damage_taken=0,
            deaths=0,
            to_hit=0.0,
            crit_dam_perc=0.0,
            crit_heal_perc=0.0,
            crit_types=None,
            threat_str=None,
            threat_delta=0,
        )
        for i in range(players)
    ]
    snaps = {f"P{i}": CombatantSnapshot(level=95, guild_name=guild, cls="Wizard") for i in range(players)}
    pdb.store.insert_combatants_bulk(conn, eid, combs, snaps)
    # The rankings loader's player_count subquery filters on is_player=1,
    # which insert_combatants_bulk doesn't populate (the classifier runs in
    # the ingest path). Stamp every ally as a player so all 8 count.
    conn.execute("UPDATE combatants SET is_player = 1 WHERE encounter_id = %s AND ally = 1", (eid,))
    conn.commit()


#: The fixture's curated encounters: both bosses are curated, so the loss is
#: excluded for losing (not for being uncurated); the trash is uncurated.
_VETROVIA = _zones_data({("Vetrovia", "Tarinax"), ("Vetrovia", "Cazel")})


@pytest.fixture()
def rankings_db(parses_db_path):
    conn = pdb.store.init_db()
    _ins(conn, "WIN", "Tarinax", success=1, players=8, guild="Exordium", duration=60)  # boss, raid
    _ins(conn, "TRASH", "a krait", success=1, players=8, guild="Exordium", duration=30)  # not boss
    _ins(conn, "LOSS", "Cazel", success=2, players=8, guild="Exordium", duration=90)  # not a win
    conn.close()
    from backend.server.api import rankings as rk
    from backend.server.server_context import default_server

    # Clear per-world cache keys ("{_KILLS_KEY}:{world}") so each test starts with a fresh board.
    world = default_server().world
    rk.rankings_cache.delete(f"{rk._KILLS_KEY}:{world}")
    # Also clear the bare key.
    rk.rankings_cache.delete(rk._KILLS_KEY)
    # Only curated encounters rank: curate exactly the fixture's bosses.
    with patch("backend.server.api.rankings._cached_zones_data", return_value=_VETROVIA):
        yield parses_db_path


def test_loader_keeps_only_winning_boss_kills(rankings_db):
    from backend.server.api.rankings import _load_primary_boss_kills

    kills = _load_primary_boss_kills()
    assert [k["title"] for k in kills] == ["Tarinax"]
    assert kills[0]["scope"] == "raid" and kills[0]["player_count"] == 8
    assert len(kills[0]["combatants"]) == 8


from unittest.mock import patch

from httpx import ASGITransport, AsyncClient

from tests.fixtures.users import make_fake_require_user, make_fake_user

_fake_user = make_fake_require_user(make_fake_user(id="123", username="alice"))


@pytest.mark.asyncio
async def test_filters_endpoint(app, rankings_db):
    with patch("backend.server.api.rankings._require_user", _fake_user):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r = await client.get("/api/rankings/filters")
    assert r.status_code == 200
    scopes = {s["key"]: s for s in r.json()["scopes"]}
    assert set(scopes) == {"raid"}
    # The curated tree alone: the uncurated trash kill never adds a zone or boss.
    assert [(z["zone"], z["bosses"]) for z in scopes["raid"]["zones"]] == [("Vetrovia", ["Cazel", "Tarinax"])]


@pytest.mark.asyncio
async def test_rankings_dps_board(app, rankings_db):
    with patch("backend.server.api.rankings._require_user", _fake_user):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r = await client.get("/api/rankings?size=raid&zone=Vetrovia&boss=Tarinax&metric=dps")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 8 and body["rows"][0]["kind"] == "character"
    assert body["rows"][0]["percentile"] == 100
    assert body["classes"] == ["Wizard"]


@pytest.mark.asyncio
async def test_rankings_rejects_bad_metric(app, rankings_db):
    with patch("backend.server.api.rankings._require_user", _fake_user):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r = await client.get("/api/rankings?size=raid&zone=Vetrovia&boss=Tarinax&metric=bogus")
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_rankings_speed_board(app, rankings_db):
    with patch("backend.server.api.rankings._require_user", _fake_user):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r = await client.get("/api/rankings?size=raid&zone=Vetrovia&boss=Tarinax&metric=speed")
    assert r.status_code == 200
    body = r.json()
    assert body["classes"] == []
    assert body["total"] == 1
    row = body["rows"][0]
    assert row["kind"] == "guild"
    assert row["guild_name"] == "Exordium"
    assert row["duration_s"] == 60
    assert row["score"] is None  # guild rows carry duration, not score


@pytest.mark.asyncio
async def test_rankings_class_filter(app, rankings_db):
    with patch("backend.server.api.rankings._require_user", _fake_user):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            wiz = await client.get("/api/rankings?size=raid&zone=Vetrovia&boss=Tarinax&metric=dps&class=Wizard")
            templar = await client.get("/api/rankings?size=raid&zone=Vetrovia&boss=Tarinax&metric=dps&class=Templar")
    assert wiz.status_code == 200
    wiz_body = wiz.json()
    assert wiz_body["total"] == 8
    assert all(row["cls"] == "Wizard" for row in wiz_body["rows"])
    # No Templar entries on this board → empty rows (classes still lists what exists).
    assert templar.json()["total"] == 0


@pytest.mark.asyncio
async def test_rankings_archetype_filter(app, rankings_db):
    """The class filter also accepts an archetype, ranking every class under it.
    The board is all Wizards (a Mage), so class=Mage matches them and class=Fighter
    matches none."""
    with patch("backend.server.api.rankings._require_user", _fake_user):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            mage = await client.get("/api/rankings?size=raid&zone=Vetrovia&boss=Tarinax&metric=dps&class=Mage")
            fighter = await client.get("/api/rankings?size=raid&zone=Vetrovia&boss=Tarinax&metric=dps&class=Fighter")
    mage_body = mage.json()
    assert mage_body["total"] == 8  # Wizard is a Mage → archetype expands to it
    assert all(row["cls"] == "Wizard" for row in mage_body["rows"])
    assert fighter.json()["total"] == 0  # no fighters on this board


@pytest.mark.asyncio
async def test_rankings_rejects_bad_size(app, rankings_db):
    with patch("backend.server.api.rankings._require_user", _fake_user):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r = await client.get("/api/rankings?size=bogus&zone=Vetrovia&boss=Tarinax&metric=dps")
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_rankings_default_xpac_per_server(app, users_schema):
    """The rankings /filters endpoint's default_expansion reflects the active
    server's current_xpac, not a global env var."""
    from backend.server import db, server_context

    # Isolated leased schema (seeded with Varsoon + Wuoshi rows) — set
    # Wuoshi's xpac and reload the registry from it.
    db.upsert_server_settings_sync("Wuoshi", max_level=70, current_xpac="Echoes of Faydwer", launch_dt=None)
    server_context.load_registry()

    raid_tree = [
        {"zone": "VP", "expansion": "RoK", "expansion_name": "Rise of Kunark", "bosses": ["Phara Dar"]},
        {"zone": "EH", "expansion": "EoF", "expansion_name": "Echoes of Faydwer", "bosses": ["Wuoshi"]},
    ]
    with (
        patch("backend.server.api.rankings._require_user", _fake_user),
        patch("backend.server.api.rankings._cached_zones_data", return_value=({}, raid_tree, [], set())),
        patch("backend.server.api.rankings._cached_kills", return_value=[]),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            r = await c.get("/api/rankings/filters", headers={"x-server": "wuoshi"})

    assert r.status_code == 200
    body = r.json()
    # Wuoshi's current_xpac is "Echoes of Faydwer" → matches EoF short code.
    assert body["default_expansion"] == "EoF"


@pytest.mark.asyncio
async def test_rankings_leaderboard_is_world_scoped(app, users_schema, parses_db_path):
    """The /rankings leaderboard returns per-world data through the executor path:
    ``world`` is resolved in the async handler and passed to ``_cached_kills`` explicitly.
    """
    from backend.server import db, server_context
    from backend.server.api import rankings as rk

    # Register both servers so x-server: wuoshi resolves correctly (the
    # leased schema seeds both rows; refresh their settings and reload).
    db.upsert_server_settings_sync("Varsoon", max_level=50, current_xpac=None, launch_dt=None)
    db.upsert_server_settings_sync("Wuoshi", max_level=70, current_xpac=None, launch_dt=None)
    server_context.load_registry()

    # Seed a Varsoon boss kill and a distinct Wuoshi boss kill (leased
    # parses schema; the store is already re-pointed by parses_db_path).
    conn = pdb.store.init_db()
    _ins(conn, "V-WIN", "Tarinax", success=1, players=8, guild="Exordium", duration=60)  # defaults to Varsoon
    # Wuoshi kill uses a different boss title so results are unambiguous.
    enc_w = Encounter(
        encid="W-WIN",
        title="Wuoshi",
        zone="Emerald Halls",
        started_at=None,
        ended_at=None,
        duration_s=90,
        total_damage=1,
        encdps=1.0,
        kills=1,
        deaths=0,
        success_level=1,
    )
    weid = pdb.store.insert_encounter(
        conn,
        enc_w,
        source_dsn="eq2act",
        ingested_at=int(_time.time()),
        uploaded_by="Up",
        guild_name="DragonSlayers",
        world="Wuoshi",
    )
    pdb.store.insert_combatants_bulk(
        conn,
        weid,
        [
            Combatant(
                encid="W-WIN",
                name=f"W{i}",
                ally=True,
                started_at=None,
                ended_at=None,
                duration_s=90,
                damage=1,
                damage_perc=0.0,
                kills=0,
                healed=0,
                healed_perc=0.0,
                crit_heals=0,
                heals=0,
                cure_dispels=0,
                power_drain=0,
                power_replenish=0,
                dps=0.0,
                encdps=float(50 - i),
                enchps=0.0,
                hits=0,
                crit_hits=0,
                blocked=0,
                misses=0,
                swings=0,
                heals_taken=0,
                damage_taken=0,
                deaths=0,
                to_hit=0.0,
                crit_dam_perc=0.0,
                crit_heal_perc=0.0,
                crit_types=None,
                threat_str=None,
                threat_delta=0,
            )
            for i in range(8)
        ],
        {f"W{i}": CombatantSnapshot(level=95, guild_name="DragonSlayers", cls="Wizard") for i in range(8)},
    )
    # Mark all 8 Wuoshi allies as players so the
    # rankings loader's is_player=1 player_count subquery yields 8
    # (raid scope), not 6 after the 'other' zone bucket-fill cap.
    # Mirrors the same UPDATE in the _ins helper above.
    conn.execute("UPDATE combatants SET is_player = 1 WHERE encounter_id = %s AND ally = 1", (weid,))
    conn.commit()
    conn.close()

    # Clear all per-world cache entries so the executor actually loads from DB.
    for world in ("Varsoon", "Wuoshi"):
        rk.rankings_cache.delete(f"{rk._KILLS_KEY}:{world}")
    rk.rankings_cache.delete(rk._KILLS_KEY)

    with (
        patch("backend.server.api.rankings._require_user", _fake_user),
        patch(
            "backend.server.api.rankings._cached_zones_data",
            return_value=_zones_data({("Vetrovia", "Tarinax"), ("Emerald Halls", "Wuoshi")}),
        ),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            r_v = await c.get(
                "/api/rankings?size=raid&zone=Vetrovia&boss=Tarinax&metric=dps",
                headers={"x-server": "varsoon"},
            )
            r_w = await c.get(
                "/api/rankings?size=raid&zone=Emerald+Halls&boss=Wuoshi&metric=dps",
                headers={"x-server": "wuoshi"},
            )

    assert r_v.status_code == 200
    assert r_w.status_code == 200

    varsoon_bosses = {row["name"] for row in r_v.json()["rows"]}
    wuoshi_bosses = {row["name"] for row in r_w.json()["rows"]}

    # Each server sees only its own players.
    # Varsoon kill: P0–P7; Wuoshi kill: W0–W7.
    assert any(n.startswith("P") for n in varsoon_bosses), "Varsoon board missing Varsoon players"
    assert not any(n.startswith("W") for n in varsoon_bosses), "Varsoon board leaked Wuoshi players"
    assert any(n.startswith("W") for n in wuoshi_bosses), "Wuoshi board missing Wuoshi players"
    assert not any(n.startswith("P") for n in wuoshi_bosses), "Wuoshi board leaked Varsoon players"

    # The two boards must differ.
    assert r_v.json()["total"] > 0, "Varsoon board is empty — Varsoon kill not loaded"
    assert r_w.json()["total"] > 0, "Wuoshi board is empty — Wuoshi kill not loaded"


def test_resolve_boss_dungeon_multi_mob_consolidates():
    """Curated multi-mob encounters (here a dungeon's) collapse to one
    canonical (zone, encounter_name) — same as raids. Killing any mob in the
    encounter resolves to the same rankings entry."""
    from unittest.mock import patch

    from backend.server.api.rankings import _normalise_boss_key, _resolve_boss

    fake_boss_index = {
        _normalise_boss_key("Mob Alpha"): [("Halls of Fate", "Mob Alpha + Mob Bravo")],
        _normalise_boss_key("Mob Bravo"): [("Halls of Fate", "Mob Alpha + Mob Bravo")],
    }
    with patch("backend.server.api.rankings._cached_zones_data", return_value=(fake_boss_index, [], [], set())):
        # Both mobs in the encounter resolve to the same canonical.
        ok_a, zone_a, title_a = _resolve_boss("Mob Alpha", "Halls of Fate")
        ok_b, zone_b, title_b = _resolve_boss("Mob Bravo", "Halls of Fate")

    assert ok_a is True
    assert ok_b is True
    assert (zone_a, title_a) == (zone_b, title_b) == ("Halls of Fate", "Mob Alpha + Mob Bravo")


def test_resolve_boss_uncurated_never_ranks():
    """An uncurated mob name never ranks, whatever its shape: the is_boss
    capitalised-title fallback is retired, so an empty catalogue ranks
    nothing and the ACT zone/title are passed back verbatim."""
    from unittest.mock import patch

    from backend.server.api.rankings import _resolve_boss

    with patch("backend.server.api.rankings._cached_zones_data", return_value=({}, [], [], set())):
        # Capital first letter — the old heuristic would have ranked it.
        ok, zone, title = _resolve_boss("Random Group Mob", "Some Zone")
    assert ok is False
    assert zone == "Some Zone"
    assert title == "Random Group Mob"


def test_resolve_boss_raid_still_uses_curated_lookup():
    """Regression — a curated raid boss resolves through boss_index."""
    from unittest.mock import patch

    from backend.server.api.rankings import _normalise_boss_key, _resolve_boss

    fake_boss_index = {
        _normalise_boss_key("Vyemm"): [("Plane of War", "Vyemm")],
    }
    with patch("backend.server.api.rankings._cached_zones_data", return_value=(fake_boss_index, [], [], set())):
        ok, zone, title = _resolve_boss("Vyemm", "Plane of War")
    assert ok is True
    assert (zone, title) == ("Plane of War", "Vyemm")


def test_resolve_boss_unmatched_titles_never_rank_in_any_zone():
    """Only the curated roster ranks — a player-shaped kill title
    (article-less, exactly what the retired is_boss heuristic waved through)
    must not rank or reach the boss dropdown, inside a curated zone or out
    of one."""
    from unittest.mock import patch

    from backend.server.api.rankings import _resolve_boss

    with patch(
        "backend.server.api.rankings._cached_zones_data",
        return_value=_zones_data({("Throne of New Tunaria", "Queen Lenya Thex")}),
    ):
        # A player kill shaped like a named: rejected in the curated zone.
        ok, _, _ = _resolve_boss("Ripclaw", "Throne of New Tunaria")
        assert ok is False

        # The curated roster itself still resolves.
        ok, zone, title = _resolve_boss("Queen Lenya Thex", "Throne of New Tunaria")
        assert (ok, zone, title) == (True, "Throne of New Tunaria", "Queen Lenya Thex")

        # An uncurated zone no longer surfaces it either.
        ok, zone, title = _resolve_boss("Ripclaw", "Uncurated Keep")
        assert (ok, zone, title) == (False, "Uncurated Keep", "Ripclaw")


# ---------------------------------------------------------------------------
# Cut-parse gate — multi-mob encounters must be complete to rank
# ---------------------------------------------------------------------------


def _ins_enemy(schema, title, name, deaths=1, *, damage_taken=0):
    """A non-ally row on the fixture's encounter."""
    from tests.fixtures.pg import pg_conn

    with pg_conn(schema) as conn:
        eid = conn.execute("SELECT id FROM encounters WHERE title = %s", (title,)).fetchone()["id"]
        conn.execute(
            "INSERT INTO combatants (encounter_id, name, ally, deaths, damage_taken) VALUES (%s, %s, 0, %s, %s)",
            (eid, name, deaths, damage_taken),
        )


def test_missing_required_mobs():
    from backend.server.api.rankings import _missing_required_mobs

    requirements = {("Vetrovia", "Tarinax"): frozenset({"tarinax", "xygoz"})}
    kill = {"zone": "Vetrovia", "title": "Tarinax"}
    reference = {("Vetrovia", "xygoz"): 1_000_000.0}
    players = [{"name": "P0", "ally": 1, "deaths": 2, "damage_taken": 5_000_000}]  # a player never counts
    tarinax = {"name": "Tarinax", "ally": 0, "deaths": 1, "damage_taken": 9_000_000}
    with patch("backend.server.api.rankings._encounter_required_mobs", return_value=requirements):
        assert _missing_required_mobs(kill, players + [tarinax], reference) == ["xygoz"]
        # Present and alive with a fraction of its health burned: a cut parse.
        cut = {"name": "Xygoz", "ally": 0, "deaths": 0, "damage_taken": 300_000}
        assert _missing_required_mobs(kill, players + [tarinax, cut], reference) == ["xygoz"]
        # Alive in the upload but its health was burned (death line out of the
        # logger's range, or removed by a mechanic): accounted for.
        burned = {"name": "Xygoz", "ally": 0, "deaths": 0, "damage_taken": 700_000}
        assert _missing_required_mobs(kill, players + [tarinax, burned], reference) == []
        # Without a damage reference for the mob only a death counts.
        assert _missing_required_mobs(kill, players + [tarinax, burned], {}) == ["xygoz"]
        dead = {"name": "Xygoz", "ally": 0, "deaths": 1, "damage_taken": 0}
        assert _missing_required_mobs(kill, players + [tarinax, dead], {}) == []
        # Encounters with no requirement list (single-mob / uncurated) never gate.
        assert _missing_required_mobs({"zone": "Vetrovia", "title": "Cazel"}, [], reference) == []


def test_mob_damage_reference_is_the_median_of_dead_rows():
    from backend.server.api.rankings import _mob_damage_reference

    prepared = [({"id": i, "zone": "Vetrovia", "title": "Tarinax"}, "raid") for i in (1, 2, 3, 4)]
    hostiles = {
        1: [{"name": "Xygoz", "deaths": 1, "damage_taken": 900}, {"name": "Tarinax", "deaths": 1, "damage_taken": 50}],
        2: [
            {"name": "Xygoz", "deaths": 1, "damage_taken": 1_000},
            {"name": "Tarinax", "deaths": 1, "damage_taken": 60},
        ],
        3: [{"name": "Xygoz", "deaths": 1, "damage_taken": 5_000}],  # an outlier the median ignores
        4: [{"name": "Xygoz", "deaths": 0, "damage_taken": 1}],  # alive: never a sample
    }
    ref = _mob_damage_reference(prepared, hostiles)
    assert ref == {("Vetrovia", "xygoz"): 1_000.0}  # Tarinax has only two dead samples


def test_loader_excludes_cut_multi_mob_parse(rankings_db):
    from backend.server.api import rankings as rk
    from tests.fixtures.pg import pg_conn

    requirements = {("Vetrovia", "Tarinax"): frozenset({"tarinax", "xygoz"})}
    with (
        patch("backend.server.api.rankings._encounter_required_mobs", return_value=requirements),
        patch.object(rk.zones_db, "find_by_name", return_value=None),
    ):
        # The fixture's Tarinax kill has no enemy rows at all → both named
        # missing → the kill never ranks.
        kills = rk._load_primary_boss_kills()
        assert kills == []
        excluded = rk._EXCLUDED_BY_WORLD["Varsoon"]
        assert len(excluded) == 1
        assert excluded[0]["title"] == "Tarinax"
        assert excluded[0]["missing"] == ["tarinax", "xygoz"]
        assert excluded[0]["uploaded_by"] == "Up"

        # The boss died; the other named is alive with a sliver of damage and
        # there is no damage reference for it → a cut parse, still excluded.
        _ins_enemy(rankings_db, "Tarinax", "Tarinax")
        _ins_enemy(rankings_db, "Tarinax", "Xygoz", deaths=0, damage_taken=500)
        kills = rk._load_primary_boss_kills()
        assert kills == []
        assert rk._EXCLUDED_BY_WORLD["Varsoon"][0]["missing"] == ["xygoz"]

        # Complete parse — every curated named present and dead → ranks again.
        with pg_conn(rankings_db) as conn:
            conn.execute("DELETE FROM combatants WHERE name = 'Xygoz'")
        _ins_enemy(rankings_db, "Tarinax", "Xygoz")
        kills = rk._load_primary_boss_kills()
        assert [k["title"] for k in kills] == ["Tarinax"]
        assert rk._EXCLUDED_BY_WORLD["Varsoon"] == []
        assert rk._DAMAGE_REFERENCE_BY_WORLD["Varsoon"] == {}  # one dead sample each: no reference yet


@pytest.mark.asyncio
async def test_rankings_excluded_endpoint_admin_only(app, rankings_db):
    from backend.server.api import rankings as rk
    from tests.fixtures.users import make_fake_admin

    admin = make_fake_admin(id="admin1")
    requirements = {("Vetrovia", "Tarinax"): frozenset({"tarinax", "xygoz"})}
    with (
        patch("backend.server.api.rankings._encounter_required_mobs", return_value=requirements),
        patch.object(rk.zones_db, "find_by_name", return_value=None),
        patch("backend.server.auth_deps.require_admin", return_value=admin),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r = await client.get("/api/rankings/excluded")
    assert r.status_code == 200
    body = r.json()
    assert body["world"] == "Varsoon"
    assert [e["title"] for e in body["excluded"]] == ["Tarinax"]
    assert body["excluded"][0]["missing"] == ["tarinax", "xygoz"]


# ---------------------------------------------------------------------------
# Stale-while-revalidate: the rebuild must not evict the entry it replaces
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stale_kills_stay_servable_during_the_background_rebuild():
    """The background rebuild once began with ``rankings_cache.get()``, which
    evicts a stale entry — so every visitor during the multi-minute rebuild
    blocked on the shared build instead of being served the stale board."""
    import time

    from backend.server.api import rankings as rk

    world = "SwrWorld"
    key = f"{rk._KILLS_KEY}:{world}"
    old, new = [{"id": 1}], [{"id": 2}]
    cache = rk.rankings_cache
    cache._store[key] = (time.monotonic() - cache._ttl - 1, old)  # aged past ttl, inside max_age
    seen_during_rebuild: list = []

    def _slow_load(w):
        seen_during_rebuild.append(cache.get_stale(key))
        return new

    with patch.object(rk, "_load_primary_boss_kills", side_effect=_slow_load):
        result = await rk._kills_build_task(world)

    assert result == new
    assert seen_during_rebuild == [(old, True)]  # still served, flagged stale
    assert cache.get_stale(key) == (new, False)
    cache.delete(key)
