"""Guild progression board, part three (backend/server/api/raid_progression.py):
the activity log, the conflict-of-interest rule, soft delete and restore,
reopening a decided submission, and erasure of the new columns.

Guild and person names here are invented."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from backend.server.api import raid_progression as rp
from backend.server.parses import db as parses_db
from tests.fixtures.progression import (  # progression_env_fixture is the env fixture
    BOSS_LIST,
    DAY,
    HOUR,
    T0,
    WORLD,
    Env,
    api_client,
    get_queue,
    manual_kills,
    progression_env_fixture,  # noqa: F401
    rank_kill,
    stub_zones,
    submit,
)
from tests.fixtures.users import make_fake_user

_CURATOR = {**make_fake_user(id="curator-2", username="quillon"), "discord_name": "Quillon"}


async def _make_curator() -> None:
    from backend.server import db as users_db

    await users_db.upsert_user(discord_id="curator-2", discord_name="Quillon", discord_username="quillon", avatar=None)
    await users_db.grant_role("curator-2", "progression_curator", granted_by="test")


@contextmanager
def as_curator(guilds: dict[str, str] | None, *, resolved: bool = True) -> Iterator[AsyncMock]:
    """The curator routes see a non-admin curator whose approved characters
    are in ``guilds`` ({character: guild})."""
    claims = AsyncMock(return_value=(guilds or {}, resolved))
    with (
        patch("backend.server.auth_deps.require_user_session", lambda request=None: _CURATOR),  # noqa: ARG005
        patch.object(rp, "_claim_guilds", claims),
    ):
        yield claims


def _activity_rows() -> list[dict]:
    conn = parses_db.store.init_db()
    try:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT actor, actor_name, action, guild_name, target, zone, submission_id, kill_id, special_id,"
                " detail FROM progression_activity ORDER BY id"
            ).fetchall()
        ]
    finally:
        conn.close()


async def _special(client: Any, name: str = "Doom Rock") -> dict:
    with patch.object(rp, "_find_expansion_short", return_value="TSO"):
        r = await client.post("/api/admin/progression/specials", json={"name": name, "expansion_short": "TSO"})
    assert r.status_code == 200, r.text
    return r.json()


async def _boss_kill(client: Any, guild: str = "Exordium", t: int = T0, boss: str = "Alpha") -> Any:
    return await client.post(
        "/api/admin/progression/kills", json={"zone": "Big Raid", "boss": boss, "guild_name": guild, "killed_at": t}
    )


# ---------------------------------------------------------------------------
# The activity log
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_every_change_writes_an_activity_row(app, env: Env) -> None:
    async with api_client(app) as client:
        special = await _special(client)
        first = (await _boss_kill(client, t=T0 + HOUR)).json()
        second = (await _boss_kill(client, t=T0)).json()  # replaces the first
        await client.delete(f"/api/admin/progression/kills/{second['id']}")
        await client.post(f"/api/admin/progression/kills/{second['id']}/restore")
        await client.delete(f"/api/admin/progression/specials/{special['id']}")
        await client.post(f"/api/admin/progression/specials/{special['id']}/restore")
        approved = (await submit(client, boss="Beta")).json()["id"]
        await client.post(f"/api/admin/progression/submissions/{approved}/approve", json={})
        rejected = (await submit(client, boss="Gamma", zone="Small Raid")).json()["id"]
        await client.post(f"/api/admin/progression/submissions/{rejected}/reject", json={"reason": "Blurry"})
        await client.post(f"/api/admin/progression/submissions/{rejected}/reopen")

    rows = _activity_rows()
    assert [(r["action"], r["actor"], r["actor_name"], r["guild_name"], r["target"]) for r in rows] == [
        ("special_added", "admin-1", "boss", None, "Doom Rock"),
        ("kill_recorded", "admin-1", "boss", "Exordium", "Alpha"),
        ("kill_recorded", "admin-1", "boss", "Exordium", "Alpha"),
        ("kill_removed", "admin-1", "boss", "Exordium", "Alpha"),
        ("kill_restored", "admin-1", "boss", "Exordium", "Alpha"),
        ("special_removed", "admin-1", "boss", None, "Doom Rock"),
        ("special_restored", "admin-1", "boss", None, "Doom Rock"),
        ("submission_created", "officer-1", "wrenna", "Exordium", "Beta"),
        ("submission_approved", "admin-1", "boss", "Exordium", "Beta"),
        ("submission_created", "officer-1", "wrenna", "Exordium", "Gamma"),
        ("submission_rejected", "admin-1", "boss", "Exordium", "Gamma"),
        ("submission_reopened", "admin-1", "boss", "Exordium", "Gamma"),
    ]
    assert rows[0]["detail"] == {"points": 100, "points_floor": 50, "expansion": "TSO"}
    assert rows[1]["detail"] == {"killed_at": T0 + HOUR}
    # A replacement keeps the old time.
    assert rows[2]["detail"] == {
        "killed_at": T0,
        "old_killed_at": T0 + HOUR,
        "new_killed_at": T0,
        "replaced_kill_id": first["id"],
    }
    assert (rows[2]["zone"], rows[2]["kill_id"]) == ("Big Raid", second["id"])
    assert rows[8]["submission_id"] == approved and rows[8]["kill_id"] is not None
    assert rows[8]["detail"] == {"killed_at": T0}
    assert rows[10]["detail"] == {"killed_at": T0, "reason": "Blurry"}
    assert rows[11]["detail"] == {"previous_status": "rejected"}


@pytest.mark.asyncio
async def test_activity_endpoint_is_admin_only_paged_and_id_free(app, env: Env) -> None:
    await _make_curator()
    async with api_client(app) as client:
        for t in range(3):
            await _boss_kill(client, guild=f"Guild {t}", t=T0 + t)
        page = (await client.get("/api/admin/progression/activity?limit=2")).json()
        assert [e["guild_name"] for e in page["entries"]] == ["Guild 2", "Guild 1"]
        assert set(page["entries"][0]) == {"id", "at", "actor_name", "action", "guild_name", "target", "zone", "detail"}
        assert page["entries"][0]["actor_name"] == "boss" and page["entries"][0]["detail"] == {"killed_at": T0 + 2}
        rest = (await client.get(f"/api/admin/progression/activity?limit=2&before={page['next_before']}")).json()
        assert [e["guild_name"] for e in rest["entries"]] == ["Guild 0"] and rest["next_before"] is None
        # The env admin's Discord id appears nowhere in the response.
        assert "admin-1" not in json.dumps(page) + json.dumps(rest)
        assert (await client.get("/api/admin/progression/activity?limit=0")).status_code == 422

        with as_curator({}):
            assert (await client.get("/api/admin/progression/activity")).status_code == 403
            assert (await client.get("/api/admin/progression/removed")).status_code == 403
            assert (await client.post("/api/admin/progression/kills/1/restore")).status_code == 403
            assert (await client.post("/api/admin/progression/specials/1/restore")).status_code == 403
            assert (await client.post("/api/admin/progression/submissions/1/reopen")).status_code == 403
    async with api_client(app) as client:
        with patch("backend.server.auth_deps.require_user_session", side_effect=_unauthorised):
            assert (await client.get("/api/admin/progression/activity")).status_code == 401


def _unauthorised(request: object = None) -> None:  # noqa: ARG001
    from fastapi import HTTPException

    raise HTTPException(status_code=401, detail="Not logged in")


@pytest.mark.asyncio
async def test_lists_carry_display_names_not_ids(app, env: Env, users_schema: str) -> None:
    from backend.server import db as users_db

    await users_db.upsert_user(discord_id="admin-1", discord_name="Bossk", discord_username="boss", avatar=None)
    async with api_client(app) as client:
        special = await _special(client)
        await client.post(
            f"/api/admin/progression/specials/{special['id']}/kills", json={"guild_name": "G", "killed_at": T0}
        )
        await _boss_kill(client)
        sid = (await submit(client, boss="Beta")).json()["id"]
        await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={})
        specials = (await client.get("/api/admin/progression/specials")).json()["specials"]
        kills = (await client.get("/api/admin/progression/kills")).json()["kills"]
        (decided,) = await get_queue(client, "approved")
    assert specials[0]["created_by_name"] == "Bossk"
    assert specials[0]["kills"][0]["recorded_by_name"] == "Bossk"
    assert {k["recorded_by_name"] for k in kills} == {"Bossk"}
    assert decided["decided_by_name"] == "Bossk"
    text = json.dumps([specials, kills, decided])
    assert "admin-1" not in text and "officer-1" not in text


# ---------------------------------------------------------------------------
# Conflict of interest
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_curator_cannot_act_for_their_own_guild(app, env: Env) -> None:
    await _make_curator()
    async with api_client(app) as client:
        sid = (await submit(client)).json()["id"]
        kill = (await _boss_kill(client, guild="EXORDIUM", boss="Beta")).json()
        with as_curator({"quillsong": "Exordium"}):
            (sub,) = await get_queue(client)
            assert sub["can_decide"] is False
            (listed,) = (await client.get("/api/admin/progression/kills")).json()["kills"]
            assert listed["can_remove"] is False
            approve = await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={})
            assert (approve.status_code, approve.json()["detail"]) == (
                403,
                "You cannot decide a submission from your own guild.",
            )
            assert (await client.post(f"/api/admin/progression/submissions/{sid}/reject", json={})).status_code == 403
            record = await _boss_kill(client, guild=" exordium ")
            assert (record.status_code, record.json()["detail"]) == (
                403,
                "You cannot record or remove kills for your own guild.",
            )
            assert (await client.delete(f"/api/admin/progression/kills/{kill['id']}")).status_code == 403
            # Another guild is fine.
            assert (await _boss_kill(client, guild="Rivals")).status_code == 200
        assert [s["status"] for s in await get_queue(client)] == ["pending"]
        assert {k["guild_name"] for k in manual_kills()} == {"EXORDIUM", "Rivals"}


@pytest.mark.asyncio
async def test_a_curator_of_another_guild_may_decide_and_remove(app, env: Env) -> None:
    await _make_curator()
    async with api_client(app) as client:
        first = (await submit(client)).json()["id"]
        second = (await submit(client, boss="Beta")).json()["id"]
        kill = (await _boss_kill(client, boss="Beta")).json()
        with as_curator({"quillsong": "Lanternfolk"}):
            assert all(s["can_decide"] for s in await get_queue(client))
            assert (
                await client.post(f"/api/admin/progression/submissions/{first}/approve", json={})
            ).status_code == 200
            assert (
                await client.post(f"/api/admin/progression/submissions/{second}/reject", json={})
            ).status_code == 200
            assert (await client.delete(f"/api/admin/progression/kills/{kill['id']}")).status_code == 200
    rows = _activity_rows()
    assert [(r["action"], r["actor_name"]) for r in rows if r["actor"] == "curator-2"] == [
        ("submission_approved", "Quillon"),
        ("submission_rejected", "Quillon"),
        ("kill_removed", "Quillon"),
    ]


@pytest.mark.asyncio
async def test_unresolvable_guilds_deny(app, env: Env) -> None:
    await _make_curator()
    async with api_client(app) as client:
        sid = (await submit(client)).json()["id"]
        kill = (await _boss_kill(client, guild="Rivals", boss="Beta")).json()
        with as_curator({}, resolved=False):
            (sub,) = await get_queue(client)
            assert sub["can_decide"] is False
            assert (await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={})).status_code == 403
            assert (await _boss_kill(client, guild="Anyone")).status_code == 403
            assert (await client.delete(f"/api/admin/progression/kills/{kill['id']}")).status_code == 403


@pytest.mark.asyncio
async def test_an_admin_in_the_guild_is_exempt(app, env: Env) -> None:
    claims = AsyncMock(return_value=({"bossk": "Exordium"}, True))
    with patch.object(rp, "_claim_guilds", claims):
        async with api_client(app) as client:
            sid = (await submit(client)).json()["id"]
            (sub,) = await get_queue(client)
            assert sub["can_decide"] is True
            assert (await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={})).status_code == 200
            kill = (await _boss_kill(client, boss="Beta")).json()
            assert (await client.delete(f"/api/admin/progression/kills/{kill['id']}")).status_code == 200
    claims.assert_not_called()


@pytest.mark.asyncio
async def test_claim_guilds_reports_unresolved_characters() -> None:
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    cache = MagicMock()
    cache.get_stale.side_effect = lambda key: (
        (SimpleNamespace(guild_name="Exordium"), False) if "wrenna" in key.lower() else (None, False)
    )
    claims = {"approved": [{"character_name": "Wrenna"}, {"character_name": "Holtby"}, {"character_name": "Pim"}]}
    with (
        patch.object(rp.users_db, "get_active_claims", AsyncMock(return_value=claims)),
        patch.object(rp, "character_cache", cache),
        patch.object(rp, "_stored_characters_sync", return_value={"holtby": {"guild_name": None}}),
    ):
        # Pim is in neither the cache nor the store: unresolved.
        assert await rp._claim_guilds("curator-2", WORLD) == ({"wrenna": "Exordium"}, False)
    with (
        patch.object(rp.users_db, "get_active_claims", AsyncMock(return_value={"approved": []})),
    ):
        assert await rp._claim_guilds("curator-2", WORLD) == ({}, True)


# ---------------------------------------------------------------------------
# Soft delete and restore
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_removing_a_special_hides_it_and_its_kills_until_restored(app, env: Env) -> None:
    async with api_client(app) as client:
        special = await _special(client)
        await client.post(
            f"/api/admin/progression/specials/{special['id']}/kills", json={"guild_name": "Exordium", "killed_at": T0}
        )
        board = (await client.get("/api/rankings/progression")).json()
        assert board["specials"] == [{"name": "Doom Rock"}] and len(board["guilds"]) == 1

        assert (await client.delete(f"/api/admin/progression/specials/{special['id']}")).json() == {"ok": True}
        board = (await client.get("/api/rankings/progression")).json()
        assert (board["specials"], board["guilds"]) == ([], [])
        assert (await client.get("/api/admin/progression/specials")).json()["specials"] == []
        assert (await client.get("/api/admin/progression/kills")).json() == {"kills": []}
        removed = (await client.get("/api/admin/progression/removed")).json()
        assert [(s["id"], s["deleted_by_name"]) for s in removed["specials"]] == [(special["id"], None)]
        assert removed["specials"][0]["deleted_at"] is not None and removed["kills"] == []
        # The kill row itself was never touched.
        assert [k["guild_name"] for k in manual_kills()] == ["Exordium"]

        # While it is removed, the name is free; a live one blocks the restore.
        other = await _special(client)
        assert (await client.post(f"/api/admin/progression/specials/{special['id']}/restore")).status_code == 409
        await client.delete(f"/api/admin/progression/specials/{other['id']}")
        restored = await client.post(f"/api/admin/progression/specials/{special['id']}/restore")
        assert restored.status_code == 200 and restored.json()["name"] == "Doom Rock"
        assert (await client.post(f"/api/admin/progression/specials/{special['id']}/restore")).status_code == 409
        assert (await client.post("/api/admin/progression/specials/999999/restore")).status_code == 404
        board = (await client.get("/api/rankings/progression")).json()
    assert [k["boss"] for k in board["guilds"][0]["kills"]] == ["Doom Rock"]


@pytest.mark.asyncio
async def test_a_removed_kill_leaves_the_board_and_comes_back(app, env: Env) -> None:
    async with api_client(app) as client:
        kill = (await _boss_kill(client)).json()
        assert len((await client.get("/api/rankings/progression")).json()["guilds"]) == 1
        await client.delete(f"/api/admin/progression/kills/{kill['id']}")
        assert (await client.get("/api/rankings/progression")).json()["guilds"] == []
        assert (await client.get("/api/admin/progression/kills")).json() == {"kills": []}
        (removed,) = (await client.get("/api/admin/progression/removed")).json()["kills"]
        assert (removed["id"], removed["boss"], removed["killed_at"]) == (kill["id"], "Alpha", T0)

        restored = await client.post(f"/api/admin/progression/kills/{kill['id']}/restore")
        assert restored.status_code == 200 and restored.json()["id"] == kill["id"]
        assert (await client.post(f"/api/admin/progression/kills/{kill['id']}/restore")).status_code == 409
        assert (await client.post("/api/admin/progression/kills/999999/restore")).status_code == 404
        board = (await client.get("/api/rankings/progression")).json()
    assert board["guilds"][0]["kills"][0]["killed_at"] == T0


@pytest.mark.asyncio
async def test_restoring_a_kill_replaces_the_live_one(app, env: Env) -> None:
    async with api_client(app) as client:
        old = (await _boss_kill(client, t=T0)).json()
        live = (await _boss_kill(client, t=T0 + DAY)).json()  # replaces (removes) old
        r = await client.post(f"/api/admin/progression/kills/{old['id']}/restore", json={})
        assert r.status_code == 200
        (listed,) = (await client.get("/api/admin/progression/kills")).json()["kills"]
        assert (listed["id"], listed["killed_at"]) == (old["id"], T0)
        removed = (await client.get("/api/admin/progression/removed")).json()["kills"]
        assert [k["id"] for k in removed] == [live["id"]]
    rows = _activity_rows()[-2:]
    assert [(r["action"], r["kill_id"]) for r in rows] == [("kill_removed", live["id"]), ("kill_restored", old["id"])]
    assert rows[0]["detail"] == {"killed_at": T0 + DAY, "reason": "replaced by a restored kill"}
    assert rows[1]["detail"] == {
        "killed_at": T0,
        "old_killed_at": T0 + DAY,
        "new_killed_at": T0,
        "replaced_kill_id": live["id"],
    }


# ---------------------------------------------------------------------------
# Reopen
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reopen_a_rejected_submission(app, env: Env) -> None:
    async with api_client(app) as client:
        sid = (await submit(client)).json()["id"]
        await client.post(f"/api/admin/progression/submissions/{sid}/reject", json={"reason": "Blurry"})
        r = await client.post(f"/api/admin/progression/submissions/{sid}/reopen")
        assert r.status_code == 200
        assert r.json() == {"ok": True, "removed_kill_id": None, "restored_kill_id": None}
        (sub,) = await get_queue(client)
        assert (sub["id"], sub["status"], sub["decided_at"], sub["decision_note"], sub["decided_by_name"]) == (
            sid,
            "pending",
            None,
            None,
            None,
        )
        # Kept screenshots come back with it.
        assert len(sub["images"]) == 1 and sub["can_decide"] is True
        assert (await client.post(f"/api/admin/progression/submissions/{sid}/reopen")).status_code == 409
        assert (await client.post("/api/admin/progression/submissions/999999/reopen")).status_code == 404


@pytest.mark.asyncio
async def test_reopen_an_approval_removes_its_kill(app, env: Env) -> None:
    async with api_client(app) as client:
        sid = (await submit(client)).json()["id"]
        approved = (await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={})).json()
        assert len((await client.get("/api/rankings/progression")).json()["guilds"]) == 1
        r = await client.post(f"/api/admin/progression/submissions/{sid}/reopen")
        assert r.json() == {"ok": True, "removed_kill_id": approved["kill"]["id"], "restored_kill_id": None}
        assert (await client.get("/api/rankings/progression")).json()["guilds"] == []
        removed = (await client.get("/api/admin/progression/removed")).json()["kills"]
        assert [k["id"] for k in removed] == [approved["kill"]["id"]]
        # Approving again writes a fresh kill.
        again = (await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={})).json()
        assert again["changed"] is True and again["kill"]["id"] != approved["kill"]["id"]


@pytest.mark.asyncio
async def test_reopen_an_approval_that_kept_an_earlier_kill_removes_nothing(app, env: Env) -> None:
    async with api_client(app) as client:
        sid = (await submit(client, killed_at=T0)).json()["id"]
        kept = (await _boss_kill(client, t=T0 - DAY)).json()
        await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={})
        r = await client.post(f"/api/admin/progression/submissions/{sid}/reopen")
        assert r.json()["removed_kill_id"] is None
        (listed,) = (await client.get("/api/admin/progression/kills")).json()["kills"]
    assert listed["id"] == kept["id"]


@pytest.mark.asyncio
async def test_reopen_refused_while_another_is_pending(app, env: Env) -> None:
    async with api_client(app) as client:
        sid = (await submit(client)).json()["id"]
        await client.post(f"/api/admin/progression/submissions/{sid}/reject", json={})
        assert (await submit(client)).status_code == 200
        r = await client.post(f"/api/admin/progression/submissions/{sid}/reopen")
    assert r.status_code == 409


# ---------------------------------------------------------------------------
# Erasure
# ---------------------------------------------------------------------------


def test_erasure_nulls_removers_and_activity_actors(users_schema: str, parses_db_path: str) -> None:
    from backend.server.db.erasure import erase_user_sync

    conn = parses_db.store.init_db()
    try:
        conn.execute(
            "INSERT INTO progression_specials (world, name, name_key, expansion_short, created_at, deleted_at,"
            " deleted_by) VALUES (%s, 'Rock', 'rock', 'TSO', 1, 2, 'curator-2')",
            (WORLD,),
        )
        conn.execute(
            "INSERT INTO progression_manual_kills (zone, boss, world, guild_name, killed_at, recorded_at, deleted_at,"
            " deleted_by) VALUES ('Big Raid', 'Alpha', %s, 'G', 1, 1, 2, 'curator-2')",
            (WORLD,),
        )
        for actor, name in (("curator-2", "Quillon"), ("admin-1", "Bossk")):
            conn.execute(
                "INSERT INTO progression_activity (world, at, actor, actor_name, action) VALUES (%s, 1, %s, %s, 'x')",
                (WORLD, actor, name),
            )
        conn.commit()
    finally:
        conn.close()

    erase_user_sync("curator-2", users_schema=users_schema, parses_schema=parses_db_path, now=T0)

    conn = parses_db.store.init_db()
    try:
        assert conn.execute("SELECT deleted_by FROM progression_specials").fetchone()["deleted_by"] is None
        assert conn.execute("SELECT deleted_by FROM progression_manual_kills").fetchone()["deleted_by"] is None
        rows = conn.execute("SELECT actor, actor_name FROM progression_activity ORDER BY id").fetchall()
    finally:
        conn.close()
    assert [(r["actor"], r["actor_name"]) for r in rows] == [(None, None), ("admin-1", "Bossk")]


@pytest.mark.asyncio
async def test_a_corrected_time_on_approve_logs_old_and_new(app, env: Env) -> None:
    async with api_client(app) as client:
        sid = (await submit(client, killed_at=T0)).json()["id"]
        await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={"killed_at": T0 - HOUR})
        # Restore and reopen take an empty JSON body.
        assert (await client.post(f"/api/admin/progression/submissions/{sid}/reopen", json={})).status_code == 200
    approved = next(r for r in _activity_rows() if r["action"] == "submission_approved")
    assert approved["detail"] == {"killed_at": T0 - HOUR, "old_killed_at": T0, "new_killed_at": T0 - HOUR}


# ---------------------------------------------------------------------------
# Review fixes: replaced kills, vanished targets, races, admin-only specials
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reopen_restores_the_kill_an_approval_replaced(app, env: Env) -> None:
    async with api_client(app) as client:
        earlier = (await _boss_kill(client, t=T0 + DAY)).json()
        sid = (await submit(client, killed_at=T0)).json()["id"]
        approved = (await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={})).json()
        assert approved["kill"]["id"] != earlier["id"]
        r = await client.post(f"/api/admin/progression/submissions/{sid}/reopen", json={})
        assert r.status_code == 200
        assert r.json() == {"ok": True, "removed_kill_id": approved["kill"]["id"], "restored_kill_id": earlier["id"]}
        (live,) = (await client.get("/api/admin/progression/kills")).json()["kills"]
        assert (live["id"], live["killed_at"]) == (earlier["id"], T0 + DAY)
        board = (await client.get("/api/rankings/progression")).json()
    assert board["guilds"][0]["kills"][0]["killed_at"] == T0 + DAY
    restored, reopened = _activity_rows()[-2:]
    assert (restored["action"], restored["kill_id"], restored["submission_id"]) == ("kill_restored", earlier["id"], sid)
    assert restored["detail"] == {"killed_at": T0 + DAY, "reason": "the approval that replaced it was reopened"}
    assert reopened["action"] == "submission_reopened"
    assert reopened["detail"] == {
        "previous_status": "approved",
        "removed_kill_id": approved["kill"]["id"],
        "restored_kill_id": earlier["id"],
    }


@pytest.mark.asyncio
async def test_reopen_does_not_restore_over_a_newer_live_kill(app, env: Env) -> None:
    async with api_client(app) as client:
        await _boss_kill(client, t=T0 + DAY)
        sid = (await submit(client, killed_at=T0 + HOUR)).json()["id"]
        await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={})
        # A curator records the guild again: the approval's own kill goes.
        newest = (await _boss_kill(client, t=T0)).json()
        r = await client.post(f"/api/admin/progression/submissions/{sid}/reopen", json={})
        assert r.json() == {"ok": True, "removed_kill_id": None, "restored_kill_id": None}
        (live,) = (await client.get("/api/admin/progression/kills")).json()["kills"]
    assert live["id"] == newest["id"]


@pytest.mark.asyncio
async def test_a_concurrent_kill_write_on_approve_is_a_409(app, env: Env) -> None:
    import psycopg

    def _clash(*_a: Any, **_k: Any) -> Any:
        raise psycopg.errors.UniqueViolation("duplicate key value violates unique constraint")

    async with api_client(app) as client:
        sid = (await submit(client)).json()["id"]
        with patch.object(rp, "_write_kill", _clash):
            r = await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={})
        assert r.status_code == 409
        assert r.json()["detail"] == "Someone else just changed this kill; try again."
        # Nothing was decided: it is still pending and can be approved.
        (sub,) = await get_queue(client)
        assert sub["id"] == sid
        assert (await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={})).status_code == 200


_GONE = "This boss is no longer on the list."
_WITHOUT_ALPHA = tuple(b for b in BOSS_LIST if b[2] != "Alpha")


@pytest.mark.asyncio
async def test_approve_refuses_a_boss_no_longer_listed(app, env: Env) -> None:
    async with api_client(app) as client:
        sid = (await submit(client)).json()["id"]
        with patch.object(rp, "_raid_bosses_by_expansion", return_value=_WITHOUT_ALPHA):
            r = await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={})
            assert (r.status_code, r.json()["detail"]) == (409, _GONE)
            # A rejection still goes through.
            assert (await client.post(f"/api/admin/progression/submissions/{sid}/reject", json={})).status_code == 200
    assert manual_kills() == []


@pytest.mark.asyncio
async def test_approve_refuses_a_removed_special(app, env: Env) -> None:
    async with api_client(app) as client:
        special = await _special(client)
        r = await submit(client, kind="special", zone=None, boss=None, special_id=special["id"])
        assert r.status_code == 200, r.text
        await client.delete(f"/api/admin/progression/specials/{special['id']}")
        r = await client.post(f"/api/admin/progression/submissions/{r.json()['id']}/approve", json={})
    assert (r.status_code, r.json()["detail"]) == (409, _GONE)
    assert manual_kills() == []


@pytest.mark.asyncio
async def test_restore_and_reopen_refuse_a_target_no_longer_listed(app, env: Env) -> None:
    async with api_client(app) as client:
        kill = (await _boss_kill(client, boss="Beta")).json()
        await client.delete(f"/api/admin/progression/kills/{kill['id']}")
        sid = (await submit(client)).json()["id"]
        await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={})
        unlisted = tuple(b for b in BOSS_LIST if b[2] not in ("Alpha", "Beta"))
        with patch.object(rp, "_raid_bosses_by_expansion", return_value=unlisted):
            restore = await client.post(f"/api/admin/progression/kills/{kill['id']}/restore", json={})
            reopen = await client.post(f"/api/admin/progression/submissions/{sid}/reopen", json={})
        assert (restore.status_code, restore.json()["detail"]) == (409, _GONE)
        assert (reopen.status_code, reopen.json()["detail"]) == (409, _GONE)
        # Listed again, both work.
        assert (await client.post(f"/api/admin/progression/kills/{kill['id']}/restore", json={})).status_code == 200
        assert (await client.post(f"/api/admin/progression/submissions/{sid}/reopen", json={})).status_code == 200


@pytest.mark.asyncio
async def test_restoring_a_kill_of_a_removed_special_is_refused(app, env: Env) -> None:
    async with api_client(app) as client:
        special = await _special(client)
        kill = (
            await client.post(
                f"/api/admin/progression/specials/{special['id']}/kills",
                json={"guild_name": "Exordium", "killed_at": T0},
            )
        ).json()
        await client.delete(f"/api/admin/progression/kills/{kill['id']}")
        await client.delete(f"/api/admin/progression/specials/{special['id']}")
        r = await client.post(f"/api/admin/progression/kills/{kill['id']}/restore", json={})
    assert (r.status_code, r.json()["detail"]) == (409, _GONE)


@pytest.mark.asyncio
async def test_only_admins_add_or_remove_specials(app, env: Env) -> None:
    await _make_curator()
    async with api_client(app) as client:
        special = await _special(client)  # the env admin
        with as_curator({}), patch.object(rp, "_find_expansion_short", return_value="TSO"):
            add = await client.post(
                "/api/admin/progression/specials", json={"name": "Ash Rock", "expansion_short": "TSO"}
            )
            remove = await client.delete(f"/api/admin/progression/specials/{special['id']}")
            listed = (await client.get("/api/admin/progression/specials")).json()
            # A curator still records (and removes) kills of a special.
            kill = await client.post(
                f"/api/admin/progression/specials/{special['id']}/kills",
                json={"guild_name": "Lanternfolk", "killed_at": T0},
            )
            assert kill.status_code == 200, kill.text
            assert (await client.delete(f"/api/admin/progression/kills/{kill.json()['id']}")).status_code == 200
        assert (add.status_code, remove.status_code) == (403, 403)
        assert listed["can_manage_specials"] is False and [s["id"] for s in listed["specials"]] == [special["id"]]
        admin_view = (await client.get("/api/admin/progression/specials")).json()
        assert admin_view["can_manage_specials"] is True
        assert (await client.delete(f"/api/admin/progression/specials/{special['id']}")).json() == {"ok": True}


@pytest.mark.asyncio
async def test_a_special_named_like_a_curated_encounter_is_refused(app, env: Env) -> None:
    # "Zarda and Kodux" is an encounter NAME (its mobs are Zarda and Kodux).
    with stub_zones(curated={"Zarda": "Zarda and Kodux", "Kodux": "Zarda and Kodux"}):
        async with api_client(app) as client:
            with patch.object(rp, "_find_expansion_short", return_value="TSO"):
                for name in ("Zarda and Kodux", "zarda AND kodux", "Zarda"):
                    r = await client.post(
                        "/api/admin/progression/specials", json={"name": name, "expansion_short": "TSO"}
                    )
                    assert r.status_code == 409, name
                    assert r.json()["detail"] == "That boss is already a curated raid encounter"


@pytest.mark.asyncio
async def test_a_special_that_becomes_curated_is_shadowed(app, env: Env) -> None:
    async with api_client(app) as client:
        special = await _special(client)
        await client.post(
            f"/api/admin/progression/specials/{special['id']}/kills", json={"guild_name": "Exordium", "killed_at": T0}
        )
        assert (await client.get("/api/rankings/progression")).json()["specials_total"] == 1
        # A curator later adds Doom Rock to a raid roster.
        rp._board_cache.clear()
        with stub_zones(curated={"Doom Rock": "Doom Rock"}):
            board = (await client.get("/api/rankings/progression")).json()
            (listed,) = (await client.get("/api/admin/progression/specials")).json()["specials"]
            opts = (await client.get("/api/rankings/progression/submit-options")).json()
        assert (board["specials_total"], board["specials"], board["guilds"]) == (0, [], [])
        assert listed["id"] == special["id"] and listed["shadowed"] is True
        assert all(t["kind"] != "special" for t in opts["targets"])
        rp._board_cache.clear()
        (listed,) = (await client.get("/api/admin/progression/specials")).json()["specials"]
    assert listed["shadowed"] is False


@pytest.mark.asyncio
async def test_a_board_build_that_raced_a_write_is_not_cached(app, env: Env) -> None:
    async def _kills_then_a_write(world: str) -> list[dict]:
        rp._invalidate_board(world)  # a curator write lands mid-build
        return []

    async with api_client(app) as client:
        with patch("backend.server.api.rankings._kills_swr", _kills_then_a_write):
            assert (await client.get("/api/rankings/progression")).status_code == 200
        assert rp._board_cache == {}
        assert (await client.get("/api/rankings/progression")).status_code == 200
    assert list(rp._board_cache) == [(WORLD, "TSO", "time")]


@pytest.mark.asyncio
async def test_the_board_cache_is_cleared_by_invalidate_zones_cache(app, env: Env) -> None:
    from backend.server.api import rankings

    async with api_client(app) as client:
        await client.get("/api/rankings/progression")
    assert list(rp._board_cache) == [(WORLD, "TSO", "time")]
    with patch.object(rankings.parses_db, "invalidate_is_player_cache"):
        rankings.invalidate_zones_cache(None, reclassify=False)
    assert rp._board_cache == {}


@pytest.mark.asyncio
async def test_the_submit_limit_ignores_bearer_headers(app, env: Env) -> None:
    async with api_client(app) as client:
        codes = [(await submit(client, headers={"Authorization": f"Bearer junk-{i}"})).status_code for i in range(11)]
    # One bucket for the caller whatever the header: ten, then 429.
    assert codes[:10] == [200] + [409] * 9 and codes[10] == 429


def test_the_session_only_key_ignores_the_authorization_header() -> None:
    from starlette.requests import Request

    from backend.server.limiter import session_user_rate_key

    def _req(auth: str | None) -> Request:
        headers = [(b"authorization", auth.encode())] if auth else []
        return Request({"type": "http", "headers": headers, "client": ("10.1.2.3", 1), "session": {}})

    assert session_user_rate_key(_req("Bearer one")) == session_user_rate_key(_req("Bearer two"))
    assert session_user_rate_key(_req(None)) == session_user_rate_key(_req("Bearer one"))
    with_user = Request({"type": "http", "headers": [], "client": ("10.1.2.3", 1), "session": {"user": {"id": "u-9"}}})
    assert session_user_rate_key(with_user) == "usr:u-9"


@pytest.mark.asyncio
async def test_a_failed_progression_purge_does_not_undo_the_tombstone_sweep(app, env: Env, caplog) -> None:
    import logging

    from backend.server.parses.cleanup import run_tombstone_sweeps

    conn = parses_db.store.init_db()
    try:
        conn.execute(
            "INSERT INTO ingest_log (act_encid, encounter_id, ingested_at, source_dsn) VALUES ('gone-1', NULL, 0, 'x')"
        )
        conn.commit()
    finally:
        conn.close()

    def _boom(*_a: Any) -> int:
        raise RuntimeError("purge exploded")

    with patch.object(rp, "purge_stale_submissions_sync", _boom), caplog.at_level(logging.WARNING):
        result = run_tombstone_sweeps(now=T0)
    assert result["tombstones_expired"] == 1
    assert (result["progression_submissions_expired"], result["progression_images_expired"]) == (0, 0)
    assert any("progression purge failed" in r.getMessage() for r in caplog.records)
    conn = parses_db.store.init_db()
    try:
        assert conn.execute("SELECT count(*) AS n FROM ingest_log").fetchone()["n"] == 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# World scoping of the admin and officer reads and writes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restore_reopen_and_the_admin_lists_are_world_scoped(app, env: Env) -> None:
    from backend.server import db, server_context

    db.upsert_server_settings_sync("Varsoon", max_level=80, current_xpac=None, launch_dt=None)
    db.upsert_server_settings_sync("Wuoshi", max_level=80, current_xpac=None, launch_dt=None)
    server_context.load_registry()
    wuoshi = {"x-server": "wuoshi"}
    async with api_client(app) as client:
        special = await _special(client)
        kill = (await _boss_kill(client)).json()
        await client.delete(f"/api/admin/progression/kills/{kill['id']}")
        await client.delete(f"/api/admin/progression/specials/{special['id']}")
        sid = (await submit(client, boss="Beta")).json()["id"]
        await client.post(f"/api/admin/progression/submissions/{sid}/reject", json={})
        live = await client.post(
            "/api/admin/progression/kills",
            json={"zone": "Small Raid", "boss": "Gamma", "guild_name": "Lanternfolk", "killed_at": T0},
        )
        assert live.status_code == 200, live.text

        post = client.post
        assert (
            await post(f"/api/admin/progression/specials/{special['id']}/restore", headers=wuoshi)
        ).status_code == 404
        assert (await post(f"/api/admin/progression/kills/{kill['id']}/restore", headers=wuoshi)).status_code == 404
        assert (await post(f"/api/admin/progression/submissions/{sid}/reopen", headers=wuoshi)).status_code == 404
        assert (await client.get("/api/admin/progression/removed", headers=wuoshi)).json() == {
            "specials": [],
            "kills": [],
        }
        assert (await client.get("/api/admin/progression/activity", headers=wuoshi)).json()["entries"] == []
        assert (await client.get("/api/admin/progression/kills", headers=wuoshi)).json() == {"kills": []}

        # Home server: all still there.
        removed = (await client.get("/api/admin/progression/removed")).json()
        assert len(removed["specials"]) == 1 and len(removed["kills"]) == 1
        assert len((await client.get("/api/admin/progression/kills")).json()["kills"]) == 1
        assert (await client.get("/api/admin/progression/activity")).json()["entries"]


@pytest.mark.asyncio
async def test_officer_reads_are_world_scoped(app, env: Env) -> None:
    from backend.server import db, server_context

    db.upsert_server_settings_sync("Varsoon", max_level=80, current_xpac=None, launch_dt=None)
    db.upsert_server_settings_sync("Wuoshi", max_level=80, current_xpac=None, launch_dt=None)
    server_context.load_registry()
    # The officer leads a guild of the same name on both servers.
    env.officer_of["Wuoshi"] = {"exordium": "Exordium"}
    wuoshi = {"x-server": "wuoshi"}
    async with api_client(app) as client:
        await _special(client)
        assert (await submit(client)).status_code == 200
        mine = (await client.get("/api/rankings/progression/submissions/mine", headers=wuoshi)).json()
        assert mine == {"submissions": []}
        opts = (await client.get("/api/rankings/progression/submit-options", headers=wuoshi)).json()
        # Varsoon's special is not a target on Wuoshi.
        assert all(t["kind"] != "special" for t in opts["targets"])
        home = (await client.get("/api/rankings/progression/submit-options")).json()
        assert any(t["kind"] == "special" for t in home["targets"])
        assert len((await client.get("/api/rankings/progression/submissions/mine")).json()["submissions"]) == 1


@pytest.mark.asyncio
async def test_already_recorded_matches_the_guild_name_loosely(app, env: Env) -> None:
    # The rankings carry the guild as uploaded; a curator typed it in caps.
    env.kills = [rank_kill("Beta", " exordium ", T0, eid=41)]
    async with api_client(app) as client:
        await client.post(
            "/api/admin/progression/kills",
            json={"zone": "Big Raid", "boss": "Alpha", "guild_name": "EXORDIUM", "killed_at": T0},
        )
        for boss in ("Alpha", "Beta"):
            r = await submit(client, guild_name="  Exordium ", boss=boss, killed_at=T0 + HOUR)
            assert r.status_code == 409, (boss, r.text)
            assert r.json()["detail"].startswith("Your guild already has this kill recorded")
