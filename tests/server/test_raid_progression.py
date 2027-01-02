"""Guild progression board (backend/server/api/raid_progression.py): the
scoring, what counts as a kill, the specials tables and the admin routes."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from backend.server.api import raid_progression as rp
from backend.server.parses import db as parses_db
from backend.server.parses import fights
from tests.fixtures.progression import stub_zones
from tests.fixtures.users import make_fake_admin, make_fake_require_user, make_fake_user

WORLD = "Varsoon"
T0 = 1_760_000_000  # 2025-10-09: in the past, so manual kills pass the date check
DAY = 86400

_EMPTY_ZONES = ({}, [], [], set())

# ---------------------------------------------------------------------------
# Unit: scoring
# ---------------------------------------------------------------------------


HOUR = 3600


@pytest.mark.parametrize(
    ("hours", "points"),
    [
        (0, 100),
        (1, 99),
        (3, 98),
        (6, 96),
        (12, 93),
        (24, 87),
        (48, 80),
        (72, 74),
        (120, 67),
        (168, 62),
        (240, 56),
        (336, 50),
        (337, 50),
        (90 * 24, 50),
    ],
)
def test_points_table(hours: int, points: int) -> None:
    assert rp.points_for_hours(hours) == points


@pytest.mark.parametrize(
    ("place", "points"),
    [(1, 100), (2, 90), (3, 80), (9, 20), (10, 10), (11, 10), (40, 10), (0, 100)],
)
def test_place_points_table(place: int, points: int) -> None:
    assert rp.points_for_place(place) == points


def test_place_points_scale_from_a_specials_top() -> None:
    assert [rp.points_for_place(p, 200) for p in (1, 2, 10, 11)] == [200, 180, 20, 20]
    # A top too small to split in ten still loses a point a place, never below one.
    assert [rp.points_for_place(p, 5) for p in (1, 2, 5, 9)] == [5, 4, 1, 1]


@pytest.mark.parametrize(
    ("value", "mode"),
    [(None, "time"), ("", "time"), ("time", "time"), ("place", "place"), (" Place ", "place"), ("nope", "time")],
)
def test_scoring_mode_falls_back_to_time(value: str | None, mode: str) -> None:
    assert rp.scoring_mode(value) == mode


def test_points_use_a_specials_own_range() -> None:
    assert rp.points_for_hours(0, 200, 20) == 200
    assert rp.points_for_hours(14 * 24, 200, 20) == 20


BOSSES = [("Zone One", "Alpha"), ("Zone One", "Beta"), ("Small Raid", "Gamma")]


def _k(title: str, guild: str | None, t: int, *, zone: str = "Zone One", scope: str = "raid", eid: int = 0) -> dict:
    return {"id": eid or t, "title": title, "zone": zone, "guild_name": guild, "started_at": t, "scope": scope}


def _guild(board: list[dict], name: str) -> dict:
    return next(g for g in board if g["guild_name"] == name)


def test_hour_boundaries_place_and_behind() -> None:
    board = rp.build_board(
        [
            _k("Alpha", "Day", T0 + DAY),
            _k("Alpha", "First", T0),
            _k("Alpha", "Close", T0 + HOUR - 1),
            _k("Alpha", "Next", T0 + HOUR),
        ],
        BOSSES,
    )
    got = {g["guild_name"]: g["kills"][0] for g in board}
    assert {n: (k["points"], k["behind_s"], k["place"], k["server_first"]) for n, k in got.items()} == {
        "First": (100, 0, 1, True),
        "Close": (100, HOUR - 1, 2, False),
        "Next": (99, HOUR, 3, False),
        "Day": (87, DAY, 4, False),
    }
    assert "days_behind" not in got["First"]


def test_place_orders_guilds_tied_to_the_second_by_name() -> None:
    board = rp.build_board([_k("Alpha", "Bravo", T0), _k("Alpha", "Able", T0)], BOSSES)
    assert {g["guild_name"]: (g["kills"][0]["place"], g["kills"][0]["server_first"]) for g in board} == {
        "Able": (1, True),
        "Bravo": (2, False),
    }


def test_once_per_guild_per_boss_from_its_earliest_kill() -> None:
    board = rp.build_board([_k("Alpha", "Exordium", T0 + 5 * DAY, eid=2), _k("Alpha", "exordium ", T0, eid=1)], BOSSES)
    (g,) = board
    assert g["bosses_killed"] == 1 and g["points"] == 100
    assert g["kills"][0]["encounter_id"] == 1
    # Display name from the guild's earliest kill.
    assert g["guild_name"] == "exordium"


def test_guildless_kills_are_ignored_and_do_not_start_the_clock() -> None:
    board = rp.build_board(
        [_k("Alpha", None, T0), _k("Alpha", "  ", T0 + 1), _k("Alpha", "Exordium", T0 + 3 * DAY)], BOSSES
    )
    (g,) = board
    assert g["guild_name"] == "Exordium"
    assert g["kills"][0]["server_first"] is True and g["points"] == 100


def test_group_scope_dungeon_and_other_expansion_kills_are_excluded() -> None:
    board = rp.build_board(
        [
            _k("Alpha", "Grouped", T0, scope="group"),
            _k("Dungeon Boss", "Dungeoneers", T0, zone="A Dungeon"),
            _k("Old Boss", "Veterans", T0, zone="Old Raid"),
        ],
        BOSSES,
    )
    assert board == []


def test_the_two_systems_can_rank_guilds_in_opposite_order() -> None:
    # Quick is first to Alpha and an hour behind on Beta, but six guilds got
    # Beta in that hour. Patient is first to Beta and two days behind on Alpha.
    kills = [
        _k("Alpha", "Quick", T0, eid=1),
        _k("Alpha", "Patient", T0 + 2 * DAY, eid=2),
        _k("Beta", "Patient", T0, eid=3),
        *[_k("Beta", f"Filler {i}", T0 + 60 * i, eid=10 + i) for i in range(1, 7)],
        _k("Beta", "Quick", T0 + HOUR, eid=4),
    ]
    by_time = rp.build_board(kills, BOSSES)
    by_place = rp.build_board(kills, BOSSES, scoring="place")
    assert [(g["guild_name"], g["points"]) for g in by_time[:2]] == [("Quick", 199), ("Patient", 180)]
    assert [(g["guild_name"], g["points"]) for g in by_place[:2]] == [("Patient", 190), ("Quick", 130)]
    # Each kill carries both values; ``points`` is the chosen system's.
    late = next(k for k in _guild(by_place, "Quick")["kills"] if k["boss"] == "Beta")
    assert (late["place"], late["points"], late["points_time"], late["points_place"]) == (8, 30, 99, 30)
    same = next(k for k in _guild(by_time, "Quick")["kills"] if k["boss"] == "Beta")
    assert (same["points"], same["points_time"], same["points_place"]) == (99, 99, 30)
    # Place scoring ignores the gap: a minute behind costs a full place.
    assert _guild(by_place, "Filler 1")["points"] == 90 and _guild(by_time, "Filler 1")["points"] == 100


def test_place_scoring_uses_a_specials_top_and_ignores_its_floor() -> None:
    special = {"id": 7, "name": "Doom Rock", "points_top": 200, "points_floor": 150}
    manual = [
        {"special_id": 7, "guild_name": "One", "killed_at": T0},
        {"special_id": 7, "guild_name": "Two", "killed_at": T0 + 30 * DAY},
    ]
    board = rp.build_board([], BOSSES, [special], [], manual, scoring="place")
    assert [(g["guild_name"], g["points"]) for g in board] == [("One", 200), ("Two", 180)]
    board = rp.build_board([], BOSSES, [special], [], manual)
    assert [(g["guild_name"], g["points"]) for g in board] == [("One", 200), ("Two", 150)]


def test_a_second_raid_zones_bosses_count() -> None:
    (g,) = rp.build_board([_k("Gamma", "Exordium", T0, zone="Small Raid")], BOSSES)
    assert g["kills"][0]["boss"] == "Gamma" and g["kills"][0]["zone"] == "Small Raid"


SPECIAL = {"id": 7, "name": "Doom Rock", "points_top": 100, "points_floor": 50}


def test_special_from_a_parse() -> None:
    board = rp.build_board(
        [],
        BOSSES,
        [SPECIAL],
        [{"special_id": 7, "guild_name": "Exordium", "killed_at": T0, "encounter_id": 55}],
    )
    (g,) = board
    kill = g["kills"][0]
    assert kill == {
        "boss": "Doom Rock",
        "zone": None,
        "special": True,
        "killed_at": T0,
        "behind_s": 0,
        "place": 1,
        "points": 100,
        "points_time": 100,
        "points_place": 100,
        "server_first": True,
        "encounter_id": 55,
    }
    assert g["specials_killed"] == 1 and g["zone_kills"] == {}


def test_special_from_a_manual_kill() -> None:
    board = rp.build_board(
        [_k("Alpha", "Other", T0)],
        BOSSES,
        [SPECIAL],
        [],
        [
            {"special_id": 7, "guild_name": "Exordium", "killed_at": T0},
            {"special_id": 7, "guild_name": "Other", "killed_at": T0 + 2 * DAY},
        ],
    )
    other = _guild(board, "Other")
    assert other["points"] == 100 + 80 and other["bosses_killed"] == 2
    special_kill = next(k for k in other["kills"] if k["special"])
    assert special_kill["encounter_id"] is None and special_kill["behind_s"] == 2 * DAY
    assert special_kill["place"] == 2
    assert other["zone_kills"] == {"Zone One": 1} and other["specials_killed"] == 1


def test_parse_and_manual_kill_of_a_special_the_earlier_wins() -> None:
    parse = [{"special_id": 7, "guild_name": "Exordium", "killed_at": T0 + DAY, "encounter_id": 55}]
    manual_earlier = [{"special_id": 7, "guild_name": "EXORDIUM", "killed_at": T0}]
    manual_later = [{"special_id": 7, "guild_name": "Exordium", "killed_at": T0 + 3 * DAY}]

    (g,) = rp.build_board([], BOSSES, [SPECIAL], parse, manual_earlier)
    assert g["kills"][0]["killed_at"] == T0 and g["kills"][0]["encounter_id"] is None

    (g,) = rp.build_board([], BOSSES, [SPECIAL], parse, manual_later)
    assert g["kills"][0]["killed_at"] == T0 + DAY and g["kills"][0]["encounter_id"] == 55


def test_special_top_and_floor_override() -> None:
    special = {"id": 7, "name": "Doom Rock", "points_top": 300, "points_floor": 30}
    board = rp.build_board(
        [],
        BOSSES,
        [special],
        [],
        [
            {"special_id": 7, "guild_name": "Fast", "killed_at": T0},
            {"special_id": 7, "guild_name": "Slow", "killed_at": T0 + 20 * DAY},
        ],
    )
    assert _guild(board, "Fast")["points"] == 300
    assert _guild(board, "Slow")["points"] == 30


def test_kills_of_an_unknown_special_are_ignored() -> None:
    assert rp.build_board([], BOSSES, [SPECIAL], [], [{"special_id": 99, "guild_name": "X", "killed_at": T0}]) == []


def test_ordering_and_tie_break() -> None:
    kills = [
        # Leader: two server firsts.
        _k("Alpha", "Leader", T0),
        _k("Beta", "Leader", T0 + 10),
        # Early and Late both score 100 + 87, Early reached it first.
        _k("Alpha", "Late", T0 + DAY + 5),
        _k("Beta", "Late", T0 + 20),
        _k("Alpha", "Early", T0 + DAY),
        _k("Beta", "Early", T0 + 15),
        # Bravo and Able tie on points and on time: by name (Able takes
        # place 1, Bravo place 2 but still scores 100, under an hour behind).
        _k("Gamma", "Bravo", T0 + 50, zone="Small Raid"),
        _k("Gamma", "Able", T0 + 50, zone="Small Raid"),
    ]
    board = rp.build_board(kills, BOSSES)
    assert [(g["rank"], g["guild_name"], g["points"]) for g in board] == [
        (1, "Leader", 200),
        (2, "Early", 187),
        (3, "Late", 187),
        (4, "Able", 100),
        (5, "Bravo", 100),
    ]
    leader = board[0]
    assert leader["server_firsts"] == 2
    assert [k["boss"] for k in leader["kills"]] == ["Alpha", "Beta"]
    assert list(leader) == [
        "rank",
        "guild_name",
        "points",
        "bosses_killed",
        "server_firsts",
        "zone_kills",
        "zone_clears",
        "wave_clears",
        "specials_killed",
        "kills",
    ]
    assert leader["zone_kills"] == {"Zone One": 2} and leader["specials_killed"] == 0
    assert _guild(board, "Able")["zone_kills"] == {"Small Raid": 1}


def test_zone_entries_follow_the_given_order_with_their_bosses() -> None:
    bosses = [("B Raid", "x"), ("A Raid", "y"), ("B Raid", "z"), ("Unlisted", "w")]
    assert rp.zone_entries(bosses, ["Empty Raid", "B Raid", "A Raid"]) == [
        {"zone": "B Raid", "bosses_total": 2, "bosses": ["x", "z"]},
        {"zone": "A Raid", "bosses_total": 1, "bosses": ["y"]},
        {"zone": "Unlisted", "bosses_total": 1, "bosses": ["w"]},
    ]


# ---------------------------------------------------------------------------
# Unit: zone clears
# ---------------------------------------------------------------------------


def test_a_zone_is_cleared_only_with_every_listed_boss() -> None:
    board = rp.build_board(
        [
            _k("Alpha", "Full", T0),
            _k("Beta", "Full", T0 + 5 * HOUR),
            _k("Alpha", "Short", T0 + HOUR),  # one boss short of Zone One
            _k("Gamma", "Short", T0 + 2 * HOUR, zone="Small Raid"),
        ],
        BOSSES,
    )
    # The clear time is the latest of the zone's kills.
    assert _guild(board, "Full")["zone_clears"] == {
        "Zone One": {"cleared_at": T0 + 5 * HOUR, "place": 1, "behind_s": 0}
    }
    assert _guild(board, "Short")["zone_clears"] == {
        "Small Raid": {"cleared_at": T0 + 2 * HOUR, "place": 1, "behind_s": 0}
    }


def test_zone_clears_are_placed_by_time_then_name() -> None:
    kills = [
        _k("Alpha", "Late", T0),
        _k("Beta", "Late", T0 + 2 * DAY),
        _k("Alpha", "Bravo", T0 + DAY),
        _k("Beta", "Bravo", T0 + DAY + HOUR),
        _k("Beta", "Able", T0 + HOUR),
        _k("Alpha", "Able", T0 + DAY + HOUR),
    ]
    board = rp.build_board(kills, BOSSES)
    clears = {g["guild_name"]: g["zone_clears"]["Zone One"] for g in board}
    assert clears == {
        "Able": {"cleared_at": T0 + DAY + HOUR, "place": 1, "behind_s": 0},
        "Bravo": {"cleared_at": T0 + DAY + HOUR, "place": 2, "behind_s": 0},
        "Late": {"cleared_at": T0 + 2 * DAY, "place": 3, "behind_s": DAY - HOUR},
    }
    # Clears carry no points: the totals are the kills' points alone.
    assert all(g["points"] == sum(k["points"] for k in g["kills"]) for g in board)


def test_specials_are_not_part_of_a_clear() -> None:
    board = rp.build_board(
        [_k("Gamma", "Exordium", T0, zone="Small Raid")],
        BOSSES,
        [SPECIAL],
        [],
        [{"special_id": 7, "guild_name": "Other", "killed_at": T0}],
    )
    assert _guild(board, "Exordium")["zone_clears"] == {"Small Raid": {"cleared_at": T0, "place": 1, "behind_s": 0}}
    assert _guild(board, "Other")["zone_clears"] == {}


def test_a_zone_gaining_a_boss_is_no_longer_cleared() -> None:
    kills = [_k("Gamma", "Exordium", T0, zone="Small Raid")]
    (g,) = rp.build_board(kills, BOSSES)
    assert "Small Raid" in g["zone_clears"]
    (g,) = rp.build_board(kills, [*BOSSES, ("Small Raid", "Delta")])
    assert g["zone_clears"] == {}


# ---------------------------------------------------------------------------
# Unit: wave clears and their bonus
# ---------------------------------------------------------------------------

WAVES = {"Zone One": "launch", "Small Raid": "mid"}


def test_wave_of_reads_the_lane_category() -> None:
    assert rp.wave_of(None) == "launch"
    assert rp.wave_of("Tier 1") == "launch"
    assert rp.wave_of("Mid Content") == "mid"
    assert rp.wave_of("Mid-Content") == "mid"
    assert rp.wave_of("mid") == "mid"


def test_clear_bonus_follows_the_kill_rules_from_its_own_top() -> None:
    # By time: 200 for the first clear, half of it from day 14 on.
    assert rp.points_for_hours(0, 200, rp.clear_bonus_floor(200, "time")) == 200
    assert rp.points_for_hours(24, 200, rp.clear_bonus_floor(200, "time")) == 174
    assert rp.points_for_hours(14 * 24, 200, rp.clear_bonus_floor(200, "time")) == 100
    assert rp.points_for_hours(30 * 24, 100, rp.clear_bonus_floor(100, "time")) == 50
    # By place: a tenth of the top per place, never under a tenth.
    assert [rp.points_for_place(p, 200) for p in (1, 2, 3, 10, 11)] == [200, 180, 160, 20, 20]
    assert [rp.points_for_place(p, 100) for p in (1, 2, 11)] == [100, 90, 10]
    assert (rp.clear_bonus_floor(200, "place"), rp.clear_bonus_floor(100, "place")) == (20, 10)


def test_clearing_every_zone_of_a_wave_earns_its_bonus() -> None:
    kills = [
        # Launch content (Zone One) and mid content (Small Raid): Full clears
        # both, Mid only the mid content, Short neither.
        _k("Alpha", "Full", T0),
        _k("Beta", "Full", T0 + 5 * HOUR),
        _k("Gamma", "Full", T0 + 2 * DAY, zone="Small Raid"),
        _k("Gamma", "Mid", T0 + DAY, zone="Small Raid"),
        _k("Alpha", "Short", T0 + HOUR),
    ]
    board = rp.build_board(kills, BOSSES, waves=WAVES)
    full, mid, short = (_guild(board, g) for g in ("Full", "Mid", "Short"))
    assert full["wave_clears"] == {
        "launch": {
            "cleared_at": T0 + 5 * HOUR,
            "place": 1,
            "behind_s": 0,
            "points": 200,
            "points_time": 200,
            "points_place": 200,
        },
        "mid": {
            "cleared_at": T0 + 2 * DAY,
            "place": 2,
            "behind_s": DAY,
            "points": 87,
            "points_time": 87,
            "points_place": 90,
        },
    }
    assert mid["wave_clears"] == {
        "mid": {
            "cleared_at": T0 + DAY,
            "place": 1,
            "behind_s": 0,
            "points": 100,
            "points_time": 100,
            "points_place": 100,
        }
    }
    assert short["wave_clears"] == {}
    # The bonus is in the total: Full's kills score 100 + 100 + 87 (Gamma a
    # day behind Mid), plus 200 + 87 for the clears.
    assert full["points"] == 287 + 200 + 87
    assert mid["points"] == sum(k["points"] for k in mid["kills"]) + 100
    assert short["points"] == sum(k["points"] for k in short["kills"])


def test_wave_bonus_by_place_and_ties_by_name() -> None:
    kills = [
        _k("Alpha", "Bravo", T0),
        _k("Beta", "Bravo", T0 + DAY),
        _k("Alpha", "Able", T0 + HOUR),
        _k("Beta", "Able", T0 + DAY),  # same second as Bravo: Able first by name
        _k("Alpha", "Late", T0 + 2 * DAY),
        _k("Beta", "Late", T0 + 20 * DAY),
    ]
    board = rp.build_board(kills, BOSSES, scoring="place", waves=WAVES)
    launch = {g["guild_name"]: g["wave_clears"]["launch"] for g in board}
    assert {n: (c["place"], c["points"], c["points_time"]) for n, c in launch.items()} == {
        "Able": (1, 200, 200),
        "Bravo": (2, 180, 200),
        "Late": (3, 160, 100),
    }
    # A zone with a boss but no wave counts as launch content, so Small Raid
    # is needed too; without a waves map there is no bonus at all.
    assert all("launch" not in g["wave_clears"] for g in rp.build_board(kills, BOSSES, waves={"Zone One": "launch"}))
    assert all(g["wave_clears"] == {} for g in rp.build_board(kills, BOSSES))


def test_zone_and_wave_entries_carry_the_wave() -> None:
    bosses = [("B Raid", "x"), ("A Raid", "y"), ("Unlisted", "w")]
    zones = rp.zone_entries(bosses, ["A Raid", "B Raid"], {"A Raid": "launch", "B Raid": "mid"})
    assert [(z["zone"], z["wave"]) for z in zones] == [("A Raid", "launch"), ("B Raid", "mid"), ("Unlisted", "launch")]
    assert rp.wave_entries(zones) == [
        {"key": "launch", "label": "Launch", "zones": ["A Raid", "Unlisted"]},
        {"key": "mid", "label": "Mid content", "zones": ["B Raid"]},
    ]
    assert rp.wave_entries(rp.zone_entries(bosses, [], {"A Raid": "mid", "B Raid": "mid", "Unlisted": "mid"})) == [
        {"key": "mid", "label": "Mid content", "zones": ["A Raid", "B Raid", "Unlisted"]}
    ]


# ---------------------------------------------------------------------------
# Unit: manual raid-boss kills and the counted kills
# ---------------------------------------------------------------------------


def test_manual_raid_boss_kill_vs_parse_kill_the_earlier_wins() -> None:
    parse = [_k("Alpha", "Exordium", T0 + DAY, eid=55)]

    (g,) = rp.build_board(
        parse,
        BOSSES,
        manual_boss_kills=[{"zone": "Zone One", "boss": "Alpha", "guild_name": "EXORDIUM", "killed_at": T0}],
    )
    assert (g["kills"][0]["killed_at"], g["kills"][0]["encounter_id"]) == (T0, None)

    (g,) = rp.build_board(
        parse,
        BOSSES,
        manual_boss_kills=[{"zone": "Zone One", "boss": "Alpha", "guild_name": "Exordium", "killed_at": T0 + 2 * DAY}],
    )
    assert (g["kills"][0]["killed_at"], g["kills"][0]["encounter_id"]) == (T0 + DAY, 55)


def test_manual_raid_boss_kill_starts_the_clock_and_unlisted_ones_are_ignored() -> None:
    board = rp.build_board(
        [_k("Alpha", "Parsed", T0 + DAY, eid=9)],
        BOSSES,
        manual_boss_kills=[
            {"zone": "Zone One", "boss": "Alpha", "guild_name": "Handwritten", "killed_at": T0},
            {"zone": "Zone One", "boss": "Retired Boss", "guild_name": "Ghost", "killed_at": T0 - DAY},
            {"zone": "Zone One", "boss": "Alpha", "guild_name": "  ", "killed_at": T0 - DAY},
        ],
    )
    assert [g["guild_name"] for g in board] == ["Handwritten", "Parsed"]
    parsed = _guild(board, "Parsed")["kills"][0]
    assert (parsed["place"], parsed["behind_s"], parsed["server_first"]) == (2, DAY, False)


def test_a_parse_and_a_manual_kill_at_the_same_second_keep_the_link() -> None:
    (g,) = rp.build_board(
        [_k("Alpha", "Exordium", T0, eid=55)],
        BOSSES,
        manual_boss_kills=[{"zone": "Zone One", "boss": "Alpha", "guild_name": "Exordium", "killed_at": T0}],
    )
    assert g["kills"][0]["encounter_id"] == 55


def test_counted_kills_name_their_source() -> None:
    counted = rp.counted_kills(
        [_k("Alpha", "Exordium", T0, eid=55), _k("Alpha", "Group", T0, scope="group")],
        BOSSES,
        [SPECIAL],
        [],
        [{"special_id": 7, "guild_name": "Exordium", "killed_at": T0 + 1}],
        [{"zone": "Zone One", "boss": "Beta", "guild_name": "Other", "killed_at": T0 + 2}],
    )
    assert counted == {
        ("raid", "Zone One", "Alpha"): {
            "exordium": {
                "guild_name": "Exordium",
                "boss": "Alpha",
                "zone": "Zone One",
                "special": False,
                "killed_at": T0,
                "encounter_id": 55,
                "source": "parse",
            }
        },
        ("special", 7): {
            "exordium": {
                "guild_name": "Exordium",
                "boss": "Doom Rock",
                "zone": None,
                "special": True,
                "killed_at": T0 + 1,
                "encounter_id": None,
                "source": "manual",
            }
        },
        ("raid", "Zone One", "Beta"): {
            "other": {
                "guild_name": "Other",
                "boss": "Beta",
                "zone": "Zone One",
                "special": False,
                "killed_at": T0 + 2,
                "encounter_id": None,
                "source": "manual",
            }
        },
    }


# ---------------------------------------------------------------------------
# Data: the zones boss list and the specials' parse kills
# ---------------------------------------------------------------------------


def _zone(conn: Any, zid: int, name: str, xpac: str, types: tuple[str, ...], encounters: tuple[str, ...]) -> None:
    conn.execute(
        "INSERT INTO zones (id, name, name_lower, expansion_short, expansion_name, expansion_confidence)"
        " VALUES (%s, %s, %s, %s, %s, 'category')",
        (zid, name, name.lower(), xpac, f"{xpac} name"),
    )
    for t in types:
        conn.execute("INSERT INTO zone_types (zone_id, type) VALUES (%s, %s)", (zid, t))
    for i, enc in enumerate(encounters):
        conn.execute(
            "INSERT INTO zone_encounters (zone_id, encounter_name, position) VALUES (%s, %s, %s)", (zid, enc, i)
        )


def test_raid_bosses_by_expansion_reads_raid_x4_zones_only(zones_schema: str) -> None:
    from backend.eq2db.zones import catalogue as zones_db

    conn = zones_db.init_db()
    try:
        _zone(conn, 1, "Big Raid", "TSO", ("raid_x4", "raid_x2"), ("Alpha", "Beta"))
        _zone(conn, 2, "Small Raid", "TSO", ("raid_x2",), ("Gamma",))
        _zone(conn, 3, "A Dungeon", "TSO", ("dungeon",), ("Delta",))
        _zone(conn, 4, "Old Raid", "RoK", ("raid_x4",), ("Epsilon",))
        conn.commit()
    finally:
        conn.close()
    rp._raid_bosses_by_expansion.cache_clear()
    try:
        assert rp._raid_bosses_by_expansion() == (
            ("RoK", "Old Raid", "Epsilon"),
            ("TSO", "Big Raid", "Alpha"),
            ("TSO", "Big Raid", "Beta"),
        )
        # Small Raid is x2 only: ranked per boss, but not a board target.
        assert rp._find_raid_boss("Small Raid", "Gamma") is None
        assert rp._find_raid_boss("big raid", "alpha") == ("Big Raid", "Alpha")
        assert rp._find_expansion_short("tso") == "TSO"
        assert rp._find_expansion_short("nope") is None
        # A curator edit clears the list.
        from backend.server.api import rankings

        with patch.object(rankings.parses_db, "invalidate_is_player_cache"):
            rankings.invalidate_zones_cache(None, reclassify=False)
        assert rp._raid_bosses_by_expansion.cache_info().currsize == 0
    finally:
        rp._raid_bosses_by_expansion.cache_clear()


def test_raid_zones_follow_the_featured_lanes_then_name_and_skip_x2(zones_schema: str) -> None:
    from backend.eq2db.zones import catalogue as zones_db

    conn = zones_db.init_db()
    try:
        _zone(conn, 1, "Big Raid", "TSO", ("raid_x4",), ("Alpha",))
        _zone(conn, 2, "Small Raid", "TSO", ("raid_x2",), ("Gamma",))
        _zone(conn, 3, "Zed Raid", "TSO", ("raid_x4",), ("Zeta",))
        _zone(conn, 4, "Tier One Raid", "TSO", ("raid_x4",), ("Eta",))
        _zone(conn, 5, "Tier Two Raid", "TSO", ("raid_x4",), ("Theta",))
        _zone(conn, 6, "Empty Raid", "TSO", ("raid_x4",), ())
        _zone(conn, 7, "A Dungeon", "TSO", ("dungeon",), ("Delta",))
        _zone(conn, 8, "Old Raid", "RoK", ("raid_x4",), ("Epsilon",))
        conn.execute(
            "INSERT INTO featured_raid_categories (expansion_short, name, position)"
            " VALUES ('TSO', 'Mid-Content', 1), ('TSO', 'Tier One', 0)"
        )
        conn.execute(
            "INSERT INTO featured_raid_zones (zone_id, position, category)"
            " VALUES (5, 0, 'Mid-Content'), (4, 0, 'Tier One'), (1, 0, NULL), (6, 1, NULL)"
        )
        conn.commit()
    finally:
        conn.close()
    rp._raid_zones_by_expansion.cache_clear()
    try:
        assert rp._raid_zones_by_expansion() == (
            ("RoK", "Old Raid", "launch"),
            ("TSO", "Big Raid", "launch"),
            ("TSO", "Tier One Raid", "launch"),
            ("TSO", "Tier Two Raid", "mid"),
            ("TSO", "Zed Raid", "launch"),
        )
    finally:
        rp._raid_zones_by_expansion.cache_clear()


def _seed_encounter(
    conn: Any,
    *,
    title: str,
    uploaded_by: str,
    started_at: int,
    guild_name: str | None,
    players: int,
    world: str = WORLD,
    success_level: int = 1,
    zone: str = "Open Plains",
) -> int:
    row = conn.execute(
        "INSERT INTO encounters (world, act_encid, title, zone, started_at, ended_at, duration_s, success_level,"
        " source_dsn, uploaded_by, guild_name, ingested_at, uploader_verified)"
        " VALUES (%s, %s, %s, %s, %s, %s, 60, %s, 'eq2act', %s, %s, %s, 1) RETURNING id",
        (
            world,
            f"enc-{started_at}-{uploaded_by}-{title}",
            title,
            zone,
            started_at,
            started_at + 60,
            success_level,
            uploaded_by,
            guild_name,
            started_at,
        ),
    ).fetchone()
    eid = row["id"]
    for i in range(players):
        conn.execute(
            "INSERT INTO combatants (encounter_id, name, ally, is_player, encdps, damage) VALUES (%s, %s, 1, 1, %s, %s)",
            (eid, f"{uploaded_by}{i}", float(100 - i), 1000 - i),
        )
    conn.commit()
    return eid


def _insert_special(conn: Any, name: str, *, world: str = WORLD, xpac: str = "TSO", top: int = 100) -> int:
    from backend.server.parses.boss import boss_key

    row = conn.execute(
        "INSERT INTO progression_specials (world, name, name_key, expansion_short, points_top, points_floor,"
        " created_by, created_at) VALUES (%s, %s, %s, %s, %s, 50, 'admin-1', %s) RETURNING id",
        (world, name, boss_key(name), xpac, top, T0),
    ).fetchone()
    conn.commit()
    return row["id"]


def test_special_parse_kills_need_a_guild_and_seven_players(parses_db_path: str) -> None:
    conn = parses_db.store.init_db()
    try:
        sid = _insert_special(conn, "Doom Rock")
        _insert_special(conn, "Other Era Rock", xpac="RoK")
        good = _seed_encounter(
            conn, title="Doom Rock", uploaded_by="Ann", started_at=T0, guild_name="Exordium", players=7
        )
        _seed_encounter(
            conn, title="Doom Rock", uploaded_by="Bob", started_at=T0 + 1000, guild_name="Smalls", players=3
        )
        _seed_encounter(conn, title="Doom Rock", uploaded_by="Cid", started_at=T0 + 2000, guild_name=None, players=8)
        _seed_encounter(
            conn,
            title="Doom Rock",
            uploaded_by="Dee",
            started_at=T0 + 3000,
            guild_name="Losers",
            players=8,
            success_level=3,
        )
        _seed_encounter(
            conn,
            title="Doom Rock",
            uploaded_by="Eve",
            started_at=T0 + 4000,
            guild_name="Elsewhere",
            players=8,
            world="Wuoshi",
        )
        _seed_encounter(
            conn, title="Other Era Rock", uploaded_by="Fay", started_at=T0, guild_name="Exordium", players=8
        )
        with patch("backend.server.api.rankings._cached_zones_data", return_value=_EMPTY_ZONES):
            fights.backfill_world(conn, WORLD)
            fights.backfill_world(conn, "Wuoshi")
        conn.execute(
            "INSERT INTO progression_manual_kills (special_id, world, guild_name, killed_at, recorded_at)"
            " VALUES (%s, %s, 'Handwritten', %s, %s)",
            (sid, WORLD, T0 + 5, T0),
        )
        conn.execute(
            "INSERT INTO progression_manual_kills (zone, boss, world, guild_name, killed_at, recorded_at)"
            " VALUES ('Big Raid', 'Alpha', %s, 'Handwritten', %s, %s), ('Big Raid', 'Alpha', 'Wuoshi', 'X', %s, %s)",
            (WORLD, T0 + 6, T0, T0, T0),
        )
        conn.commit()
    finally:
        conn.close()

    with stub_zones():
        specials, parse_kills, manual, boss_kills = rp._load_board_data(WORLD, "TSO")
    assert [s["name"] for s in specials] == ["Doom Rock"]
    assert parse_kills == [{"special_id": sid, "guild_name": "Exordium", "killed_at": T0, "encounter_id": good}]
    assert [(m["guild_name"], m["killed_at"]) for m in manual] == [("Handwritten", T0 + 5)]
    assert [(b["zone"], b["boss"], b["guild_name"], b["killed_at"]) for b in boss_kills] == [
        ("Big Raid", "Alpha", "Handwritten", T0 + 6)
    ]


def test_special_parse_kills_count_only_in_the_specials_expansion(parses_db_path: str) -> None:
    conn = parses_db.store.init_db()
    try:
        _insert_special(conn, "Doom Rock")  # TSO
        seeds = {
            "Tso": ("Open Plains", T0),  # a TSO zone: counts
            "Rok": ("Far Fields", T0 + 100),  # a RoK zone: not this special's
            "Unknown": ("Nowhere Known", T0 + 200),  # not in the catalogue
            "Early": ("Open Plains", T0 - 10 * DAY),  # before the server's TSO start
        }
        ids = {
            guild: _seed_encounter(
                conn, title="Doom Rock", uploaded_by=guild, started_at=t, guild_name=guild, players=8, zone=zone
            )
            for guild, (zone, t) in seeds.items()
        }
        assert len(set(ids.values())) == 4
        with patch("backend.server.api.rankings._cached_zones_data", return_value=_EMPTY_ZONES):
            fights.backfill_world(conn, WORLD)
        conn.commit()
    finally:
        conn.close()

    def _guilds(era_lock: tuple[str, int] | None) -> list[str]:
        with stub_zones(era_lock=era_lock):
            _, parse_kills, _, _ = rp._load_board_data(WORLD, "TSO")
        return sorted(k["guild_name"] for k in parse_kills)

    # No era lock: zone filter only.
    assert _guilds(None) == ["Early", "Tso"]
    # TSO is the server's current expansion, started a day before T0.
    assert _guilds(("TSO", T0 - DAY)) == ["Tso"]
    # The lock is for another expansion: no date filter on a TSO special.
    assert _guilds(("RoK", T0 + 100 * DAY)) == ["Early", "Tso"]


def test_raid_expansions_skip_an_x2_only_expansion(zones_schema: str) -> None:
    from backend.eq2db.zones import catalogue as zones_db

    conn = zones_db.init_db()
    try:
        _zone(conn, 1, "Big Raid", "TSO", ("raid_x4",), ("Alpha",))
        _zone(conn, 2, "Elder Raid", "EoF", ("raid_x4",), ("Beta",))
        _zone(conn, 5, "Duo Raid", "KoS", ("raid_x2",), ("Gamma",))  # x2 only: not on the board
        _zone(conn, 3, "A Dungeon", "DoV", ("dungeon",), ("Delta",))  # no raids
        _zone(conn, 4, "Empty Raid", "SF", ("raid_x4",), ())  # no roster
        conn.execute("UPDATE zones SET expansion_year = CASE expansion_short WHEN 'TSO' THEN 2008 ELSE 2006 END")
        conn.commit()
    finally:
        conn.close()
    rp._raid_expansions.cache_clear()
    try:
        assert [e["short"] for e in rp._raid_expansions()] == ["TSO", "EoF"]
        assert rp._raid_expansions()[1] == {"short": "EoF", "name": "EoF name"}
        with patch("backend.server.api.raid_progression.current_server") as server:
            server.return_value.current_xpac = "EoF name"
            assert rp._resolve_expansion(None)[0] == "EoF"
            server.return_value.current_xpac = None
            assert rp._resolve_expansion("eof")[0] == "EoF"
            assert rp._resolve_expansion("nope")[0] == "TSO"
    finally:
        rp._raid_expansions.cache_clear()


def test_a_manual_kill_targets_exactly_one_thing(parses_db_path: str) -> None:
    import psycopg

    conn = parses_db.store.init_db()
    try:
        sid = _insert_special(conn, "Doom Rock")
        for vals in ((sid, "Big Raid", "Alpha"), (None, "Big Raid", None), (None, None, None)):
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(
                    "INSERT INTO progression_manual_kills (special_id, zone, boss, world, guild_name, killed_at,"
                    " recorded_at) VALUES (%s, %s, %s, %s, 'G', 1, 1)",
                    (*vals, WORLD),
                )
            conn.rollback()
    finally:
        conn.close()


def test_erasure_nulls_progression_authors(users_schema: str, parses_db_path: str) -> None:
    from backend.server.db.erasure import erase_user_sync

    conn = parses_db.store.init_db()
    try:
        sid = _insert_special(conn, "Doom Rock")
        conn.execute(
            "INSERT INTO progression_manual_kills (special_id, world, guild_name, killed_at, recorded_by, recorded_at)"
            " VALUES (%s, %s, 'Exordium', %s, 'admin-1', %s)",
            (sid, WORLD, T0, T0),
        )
        conn.execute(
            "INSERT INTO progression_submissions (world, guild_name, special_id, killed_at, status, submitted_by,"
            " submitted_at, decided_by, decided_at) VALUES"
            " (%s, 'Exordium', %s, %s, 'approved', 'officer-1', %s, 'admin-1', %s),"
            " (%s, 'Exordium', %s, %s, 'rejected', 'admin-1', %s, 'curator-2', %s)",
            (WORLD, sid, T0, T0, T0, WORLD, sid, T0, T0, T0),
        )
        conn.commit()
    finally:
        conn.close()

    erase_user_sync("admin-1", users_schema=users_schema, parses_schema=parses_db_path, now=T0)

    conn = parses_db.store.init_db()
    try:
        assert conn.execute("SELECT created_by FROM progression_specials").fetchone()["created_by"] is None
        assert conn.execute("SELECT recorded_by FROM progression_manual_kills").fetchone()["recorded_by"] is None
        rows = conn.execute(
            "SELECT status, submitted_by, decided_by FROM progression_submissions ORDER BY id"
        ).fetchall()
        assert [(r["status"], r["submitted_by"], r["decided_by"]) for r in rows] == [
            ("approved", "officer-1", None),
            ("rejected", None, "curator-2"),
        ]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

_ADMIN = make_fake_admin(id="admin-1")
_fake_user = make_fake_require_user(make_fake_user(id="user-1", username="alice"))


def _fake_admin(request: object = None) -> dict:  # noqa: ARG001
    return _ADMIN


@contextmanager
def as_admin() -> Iterator[None]:
    """The curator dependency sees the env admin (``ADMIN_IDS``)."""
    with (
        patch("backend.server.auth_deps.require_user_session", _fake_admin),
        patch("backend.server.auth_deps.ADMIN_IDS", frozenset({_ADMIN["id"]})),
    ):
        yield


def _expansion(short: str) -> str | None:
    return {"tso": "TSO", "rok": "RoK"}.get(short.lower())


@pytest.fixture(autouse=True)
def _fresh_board_cache():
    rp._board_cache.clear()
    yield
    rp._board_cache.clear()


@pytest.fixture
def admin_env(parses_db_path: str):
    """Admin routes with the zones lookups stubbed: TSO and RoK exist,
    "Curated Mob" is a curated encounter mob."""

    def _curated(name: str, zone: str | None):  # noqa: ARG001
        return ("Big Raid", "Curated Mob") if name.lower() == "curated mob" else None

    with (
        as_admin(),
        stub_zones(),
        patch("backend.server.api.raid_progression._find_expansion_short", _expansion),
        patch("backend.server.api.rankings.curated_encounter", _curated),
    ):
        yield parses_db_path


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


#: Every curator route, as (method, path, json body).
CURATOR_ROUTES: list[tuple[str, str, dict | None]] = [
    ("GET", "/api/admin/progression/specials", None),
    ("POST", "/api/admin/progression/specials", {"name": "X", "expansion_short": "TSO"}),
    ("DELETE", "/api/admin/progression/specials/999999", None),
    ("POST", "/api/admin/progression/specials/999999/kills", {"guild_name": "G", "killed_at": T0}),
    ("POST", "/api/admin/progression/kills", {"special_id": 999999, "guild_name": "G", "killed_at": T0}),
    ("GET", "/api/admin/progression/kills", None),
    ("DELETE", "/api/admin/progression/kills/999999", None),
    ("GET", "/api/admin/progression/submissions", None),
    ("GET", "/api/admin/progression/submissions/999999/images/1", None),
    ("POST", "/api/admin/progression/submissions/999999/approve", {}),
    ("POST", "/api/admin/progression/submissions/999999/reject", {}),
]


async def _hit_curator_routes(client: AsyncClient) -> list[int]:
    return [(await client.request(m, path, json=body)).status_code for m, path, body in CURATOR_ROUTES]


@pytest.mark.asyncio
async def test_anonymous_is_refused(app, parses_db_path: str) -> None:
    async with _client(app) as client:
        assert (await client.get("/api/rankings/progression")).status_code == 401
        assert (await client.get("/api/rankings/progression/submit-options")).status_code == 401
        assert (await client.get("/api/rankings/progression/submissions/mine")).status_code == 401
        r = await client.post(
            "/api/rankings/progression/submissions", data={"guild_name": "G", "kind": "boss", "killed_at": str(T0)}
        )
        assert r.status_code == 401
        assert await _hit_curator_routes(client) == [401] * len(CURATOR_ROUTES)


@pytest.mark.asyncio
async def test_plain_user_is_refused_on_every_curator_route(app, users_schema: str, parses_db_path: str) -> None:
    user = make_fake_user(id="user-1")
    with patch("backend.server.auth_deps.require_user_session", lambda request=None: user):  # noqa: ARG005
        async with _client(app) as client:
            assert await _hit_curator_routes(client) == [403] * len(CURATOR_ROUTES)


@pytest.mark.asyncio
async def test_the_curator_role_and_admins_pass_every_curator_route(
    app, users_schema: str, parses_db_path: str
) -> None:
    from backend.server import db as users_db

    # user_roles.discord_id is a foreign key: the user row comes first.
    await users_db.upsert_user(discord_id="curator-1", discord_name="Quillon", discord_username="quillon", avatar=None)
    await users_db.grant_role("curator-1", "progression_curator", granted_by="test")
    curator = make_fake_user(id="curator-1")
    # Past the gate, each route answers for the missing row (or the queue).
    # Adding and removing a special are admin-only: a curator gets 403.
    expected = [200, 400, 404, 404, 404, 200, 404, 200, 404, 404, 404]
    as_curator = [200, 403, 403, *expected[3:]]
    with stub_zones(), patch("backend.server.api.raid_progression._find_expansion_short", return_value=None):
        with patch("backend.server.auth_deps.require_user_session", lambda request=None: curator):  # noqa: ARG005
            async with _client(app) as client:
                assert await _hit_curator_routes(client) == as_curator
                listed = (await client.get("/api/admin/progression/specials")).json()
                assert listed == {"can_manage_specials": False, "specials": []}
        with as_admin():
            async with _client(app) as client:
                assert await _hit_curator_routes(client) == expected
                listed = (await client.get("/api/admin/progression/specials")).json()
                assert listed == {"can_manage_specials": True, "specials": []}


@pytest.mark.asyncio
async def test_add_list_and_delete_a_special(app, admin_env) -> None:
    async with _client(app) as client:
        r = await client.post(
            "/api/admin/progression/specials",
            json={"name": "  Doom Rock ", "expansion_short": "tso", "points_top": 120, "points_floor": 40},
        )
        assert r.status_code == 200, r.text
        special = r.json()
        assert {k: v for k, v in special.items() if k != "id"} == {
            "name": "Doom Rock",
            "expansion_short": "TSO",
            "points_top": 120,
            "points_floor": 40,
            "kills": [],
        }
        listed = (await client.get("/api/admin/progression/specials")).json()
        # The env admin has no users row, so no display name.
        assert listed == {
            "can_manage_specials": True,
            "specials": [{**special, "created_by_name": None, "shadowed": False}],
        }

        assert (await client.delete(f"/api/admin/progression/specials/{special['id']}")).json() == {"ok": True}
        assert (await client.delete(f"/api/admin/progression/specials/{special['id']}")).status_code == 404
        assert (await client.get("/api/admin/progression/specials")).json() == {
            "can_manage_specials": True,
            "specials": [],
        }


@pytest.mark.asyncio
async def test_special_validation(app, admin_env) -> None:
    async with _client(app) as client:
        ok = await client.post("/api/admin/progression/specials", json={"name": "Doom Rock", "expansion_short": "TSO"})
        assert ok.status_code == 200
        assert ok.json()["points_top"] == 100 and ok.json()["points_floor"] == 50
        # Same name_key (case and apostrophe variants) → 409.
        dup = await client.post("/api/admin/progression/specials", json={"name": "DOOM ROCK", "expansion_short": "RoK"})
        assert dup.status_code == 409
        curated = await client.post(
            "/api/admin/progression/specials", json={"name": "Curated Mob", "expansion_short": "TSO"}
        )
        assert curated.status_code == 409
        bad_xpac = await client.post("/api/admin/progression/specials", json={"name": "Rock", "expansion_short": "XYZ"})
        assert bad_xpac.status_code == 400
        for body in (
            {"name": "   ", "expansion_short": "TSO"},
            {"name": "x" * 101, "expansion_short": "TSO"},
            {"name": "Rock", "expansion_short": "TSO", "points_top": 50, "points_floor": 60},
            {"name": "Rock", "expansion_short": "TSO", "points_top": 10001, "points_floor": 0},
            {"name": "Rock", "expansion_short": "TSO", "points_floor": -1},
            {"name": "Ro\nck", "expansion_short": "TSO"},
        ):
            assert (await client.post("/api/admin/progression/specials", json=body)).status_code == 422, body


@pytest.mark.asyncio
async def test_record_replace_and_delete_a_kill(app, admin_env) -> None:
    async with _client(app) as client:
        sid = (
            await client.post("/api/admin/progression/specials", json={"name": "Doom Rock", "expansion_short": "TSO"})
        ).json()["id"]
        url = f"/api/admin/progression/specials/{sid}/kills"
        first = await client.post(url, json={"guild_name": " Exordium ", "killed_at": T0, "note": "screenshot"})
        assert first.status_code == 200, first.text
        kill = first.json()
        assert {k: v for k, v in kill.items() if k != "id"} == {
            "guild_name": "Exordium",
            "killed_at": T0,
            "note": "screenshot",
        }
        # Same guild (any case) replaces the row: the old one is removed
        # (soft, restorable) and a new one written.
        again = (await client.post(url, json={"guild_name": "EXORDIUM", "killed_at": T0 - DAY})).json()
        assert again["id"] != kill["id"] and again["killed_at"] == T0 - DAY and again["note"] is None
        await client.post(url, json={"guild_name": "Second", "killed_at": T0})
        (special,) = (await client.get("/api/admin/progression/specials")).json()["specials"]
        assert [(k["guild_name"], k["killed_at"]) for k in special["kills"]] == [("EXORDIUM", T0 - DAY), ("Second", T0)]
        assert special["kills"][0] == {
            "id": again["id"],
            "guild_name": "EXORDIUM",
            "killed_at": T0 - DAY,
            "note": None,
            "recorded_by_name": None,
            "can_remove": True,
        }

        assert (await client.post(url, json={"guild_name": "G", "killed_at": 1_400_000_000})).status_code == 400
        future = int(time.time()) + 2 * DAY
        assert (await client.post(url, json={"guild_name": "G", "killed_at": future})).status_code == 400
        assert (await client.post(url, json={"guild_name": "", "killed_at": T0})).status_code == 422
        assert (await client.post(url, json={"guild_name": "g" * 65, "killed_at": T0})).status_code == 422
        missing = await client.post(
            "/api/admin/progression/specials/999999/kills", json={"guild_name": "G", "killed_at": T0}
        )
        assert missing.status_code == 404

        # The replaced row is already removed.
        assert (await client.delete(f"/api/admin/progression/kills/{kill['id']}")).status_code == 404
        assert (await client.delete(f"/api/admin/progression/kills/{again['id']}")).json() == {"ok": True}
        assert (await client.delete(f"/api/admin/progression/kills/{again['id']}")).status_code == 404
        (special,) = (await client.get("/api/admin/progression/specials")).json()["specials"]
        assert [k["guild_name"] for k in special["kills"]] == ["Second"]


@pytest.mark.asyncio
async def test_specials_are_world_scoped(app, admin_env, users_schema: str) -> None:
    from backend.server import db, server_context

    db.upsert_server_settings_sync("Varsoon", max_level=50, current_xpac=None, launch_dt=None)
    db.upsert_server_settings_sync("Wuoshi", max_level=70, current_xpac=None, launch_dt=None)
    server_context.load_registry()
    wuoshi = {"x-server": "wuoshi"}
    async with _client(app) as client:
        special = (
            await client.post("/api/admin/progression/specials", json={"name": "Doom Rock", "expansion_short": "TSO"})
        ).json()
        kill = (
            await client.post(
                f"/api/admin/progression/specials/{special['id']}/kills", json={"guild_name": "G", "killed_at": T0}
            )
        ).json()

        assert (await client.get("/api/admin/progression/specials", headers=wuoshi)).json()["specials"] == []
        r = await client.post(
            f"/api/admin/progression/specials/{special['id']}/kills",
            json={"guild_name": "G", "killed_at": T0},
            headers=wuoshi,
        )
        assert r.status_code == 404
        assert (await client.delete(f"/api/admin/progression/kills/{kill['id']}", headers=wuoshi)).status_code == 404
        assert (
            await client.delete(f"/api/admin/progression/specials/{special['id']}", headers=wuoshi)
        ).status_code == 404
        # The same name is free on the other server.
        other = await client.post(
            "/api/admin/progression/specials", json={"name": "Doom Rock", "expansion_short": "TSO"}, headers=wuoshi
        )
        assert other.status_code == 200
        (mine,) = (await client.get("/api/admin/progression/specials")).json()["specials"]
        assert mine["id"] == special["id"] and len(mine["kills"]) == 1


_FILTERS = {
    "scopes": [],
    "raid_expansions": [{"short": "TSO", "name": "The Shadow Odyssey"}, {"short": "RoK", "name": "Rise of Kunark"}],
    "default_expansion": "TSO",
}
# Small Raid listed before Big Raid: the board keeps the catalogue's order.
_ZONE_LIST = (("RoK", "Old Raid", "launch"), ("TSO", "Small Raid", "launch"), ("TSO", "Big Raid", "launch"))
_BOSS_LIST = (
    ("RoK", "Old Raid", "Epsilon"),
    ("TSO", "Big Raid", "Alpha"),
    ("TSO", "Big Raid", "Beta"),
    ("TSO", "Small Raid", "Gamma"),
)


@pytest.mark.asyncio
async def test_board_happy_path(app, admin_env) -> None:
    kills = [
        _k("Alpha", "Exordium", T0, zone="Big Raid", eid=11),
        _k("Beta", "Exordium", T0 + 2 * DAY, zone="Big Raid", eid=12),
        _k("Alpha", "Second", T0 + 3 * DAY, zone="Big Raid", eid=13),
        _k("Epsilon", "Veterans", T0, zone="Old Raid", eid=14),
    ]
    with (
        patch("backend.server.api.raid_progression._require_user", _fake_user),
        patch("backend.server.api.rankings._build_filters", return_value=_FILTERS),
        patch("backend.server.api.rankings._kills_swr", AsyncMock(return_value=kills)),
        patch("backend.server.api.raid_progression._raid_bosses_by_expansion", return_value=_BOSS_LIST),
        patch("backend.server.api.raid_progression._raid_zones_by_expansion", return_value=_ZONE_LIST),
    ):
        async with _client(app) as client:
            sid = (
                await client.post(
                    "/api/admin/progression/specials", json={"name": "Doom Rock", "expansion_short": "TSO"}
                )
            ).json()["id"]
            await client.post(
                f"/api/admin/progression/specials/{sid}/kills", json={"guild_name": "Second", "killed_at": T0 + DAY}
            )
            r = await client.get("/api/rankings/progression")
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["expansion"] == "TSO"
            assert body["expansions"] == _FILTERS["raid_expansions"]
            assert body["bosses_total"] == 4  # three raid bosses + one special
            assert body["specials_total"] == 1
            assert body["zones"] == [
                {"zone": "Small Raid", "bosses_total": 1, "bosses": ["Gamma"], "wave": "launch"},
                {"zone": "Big Raid", "bosses_total": 2, "bosses": ["Alpha", "Beta"], "wave": "launch"},
            ]
            assert body["waves"] == [{"key": "launch", "label": "Launch", "zones": ["Small Raid", "Big Raid"]}]
            assert body["specials"] == [{"name": "Doom Rock"}]
            # Exordium has both Big Raid bosses; Second only one.
            assert [g["zone_clears"] for g in body["guilds"]] == [
                {"Big Raid": {"cleared_at": T0 + 2 * DAY, "place": 1, "behind_s": 0}},
                {},
            ]
            assert body["scoring"] == {
                "mode": "time",
                "modes": ["time", "place"],
                "top": 100,
                "floor": 50,
                "days": 14,
                "step": "hour",
                "clear_bonus": {"launch": {"top": 200, "floor": 100}, "mid": {"top": 100, "floor": 50}},
            }
            # Nobody has cleared Small Raid as well, so no clear bonus is paid.
            assert [g["wave_clears"] for g in body["guilds"]] == [{}, {}]
            assert [(g["guild_name"], g["zone_kills"], g["specials_killed"]) for g in body["guilds"]] == [
                ("Exordium", {"Big Raid": 2}, 0),
                ("Second", {"Big Raid": 1}, 1),
            ]
            assert [
                (g["rank"], g["guild_name"], g["points"], g["bosses_killed"], g["server_firsts"])
                for g in body["guilds"]
            ] == [
                (1, "Exordium", 200, 2, 2),
                (2, "Second", 174, 2, 1),
            ]
            second = body["guilds"][1]["kills"]
            assert second == [
                {
                    "boss": "Doom Rock",
                    "zone": None,
                    "special": True,
                    "killed_at": T0 + DAY,
                    "behind_s": 0,
                    "place": 1,
                    "points": 100,
                    "points_time": 100,
                    "points_place": 100,
                    "server_first": True,
                    "encounter_id": None,
                },
                {
                    "boss": "Alpha",
                    "zone": "Big Raid",
                    "special": False,
                    "killed_at": T0 + 3 * DAY,
                    "behind_s": 3 * DAY,
                    "place": 2,
                    "points": 74,
                    "points_time": 74,
                    "points_place": 90,
                    "server_first": False,
                    "encounter_id": 13,
                },
            ]

            # The other system: same kills, ranked by place. Second was second
            # to Alpha (90) and first to Doom Rock (100).
            place = (await client.get("/api/rankings/progression?scoring=place")).json()
            assert place["scoring"] == {
                "mode": "place",
                "modes": ["time", "place"],
                "top": 100,
                "floor": 10,
                "step_points": 10,
                "clear_bonus": {"launch": {"top": 200, "floor": 20}, "mid": {"top": 100, "floor": 10}},
            }
            assert [(g["rank"], g["guild_name"], g["points"]) for g in place["guilds"]] == [
                (1, "Exordium", 200),
                (2, "Second", 190),
            ]
            alpha = next(k for k in place["guilds"][1]["kills"] if k["boss"] == "Alpha")
            assert (alpha["points"], alpha["points_time"], alpha["points_place"]) == (90, 74, 90)
            # One system's cached board is never served for the other, and an
            # unknown value is the default.
            again = (await client.get("/api/rankings/progression")).json()
            assert again["scoring"]["mode"] == "time" and again["guilds"][1]["points"] == 174
            junk = (await client.get("/api/rankings/progression?scoring=nope")).json()
            assert junk["scoring"]["mode"] == "time" and junk["guilds"][1]["points"] == 174

            # Another expansion, and an unknown one falls back to the default.
            rok = (await client.get("/api/rankings/progression?xpac=rok")).json()
            assert rok["expansion"] == "RoK" and rok["bosses_total"] == 1
            assert [g["guild_name"] for g in rok["guilds"]] == ["Veterans"]
            assert (await client.get("/api/rankings/progression?xpac=nope")).json()["expansion"] == "TSO"

            # An admin write drops the cached board at once.
            await client.post(
                f"/api/admin/progression/specials/{sid}/kills", json={"guild_name": "Exordium", "killed_at": T0}
            )
            body = (await client.get("/api/rankings/progression")).json()
            assert body["guilds"][0]["guild_name"] == "Exordium" and body["guilds"][0]["points"] == 300
            doom = next(k for k in body["guilds"][1]["kills"] if k["special"])
            assert (doom["place"], doom["behind_s"], doom["points"], doom["server_first"]) == (2, DAY, 87, False)


@pytest.mark.asyncio
async def test_board_with_no_curated_expansions(app, parses_db_path: str) -> None:
    with (
        patch("backend.server.api.raid_progression._require_user", _fake_user),
        stub_zones(expansions=[]),
    ):
        async with _client(app) as client:
            body = (await client.get("/api/rankings/progression")).json()
    assert body == {
        "expansion": None,
        "expansions": [],
        "scoring": {
            "mode": "time",
            "modes": ["time", "place"],
            "top": 100,
            "floor": 50,
            "days": 14,
            "step": "hour",
            "clear_bonus": {"launch": {"top": 200, "floor": 100}, "mid": {"top": 100, "floor": 50}},
        },
        "bosses_total": 0,
        "specials_total": 0,
        "zones": [],
        "waves": [],
        "specials": [],
        "guilds": [],
    }
