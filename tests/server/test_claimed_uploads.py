"""Approving a claim credits the uploads made while it was pending."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from backend.server.api.parses import IngestRequest, claimed_uploads
from backend.server.api.parses.claimed_uploads import CREDIT_WINDOW_S, _guild_for, credit_claimed_uploads
from backend.server.api.parses.ingest import _ingest_payload_sync
from backend.server.db import submit_claim, upsert_user
from tests.fixtures.pg import pg_conn
from tests.server._parses_ingest_fixtures import _minimal_payload

pytestmark = pytest.mark.usefixtures("users_schema")

_ADMIN = {"id": "cu-admin", "username": "cu-admin", "is_admin": True}


def _store(encid: str, account: str, uploader: str = "Menludiir", world: str = "Varsoon") -> int:
    body = IngestRequest(**_minimal_payload(encid))
    _, eid, *_ = _ingest_payload_sync(body, uploader, None, f"plugin:{account}", {}, world, False)
    assert eid is not None
    return eid


def _rows(db) -> dict[int, dict]:
    with pg_conn(db) as conn:
        return {
            r["id"]: dict(r)
            for r in conn.execute(
                "SELECT e.id, e.uploader_verified, e.guild_name, e.hidden_at, f.guild_name AS fight_guild,"
                " f.primary_winning_encounter_id AS ranked"
                " FROM encounters e JOIN fights f ON f.id = e.fight_id"
            ).fetchall()
        }


def _guild(value: str | None = "Exordium"):
    return patch("backend.server.api.parses.ingest._resolve_uploader_guild_async", new=AsyncMock(return_value=value))


@pytest.mark.asyncio
async def test_credits_only_the_owners_uploads_as_that_character(parses_db_path):
    mine = _store("CLAIM001", "cu-owner")
    other_account = _store("CLAIM002", "cu-stranger")
    other_character = _store("CLAIM003", "cu-owner", uploader="Sihtric")
    other_world = _store("CLAIM004", "cu-owner", world="Wuoshi")
    with pg_conn(parses_db_path) as conn:
        conn.execute("UPDATE encounters SET success_level = 1")

    with _guild():
        assert await credit_claimed_uploads("cu-owner", "menludiir", "Varsoon") == 1
        assert await credit_claimed_uploads("cu-owner", "Menludiir", "Varsoon") == 0  # idempotent

    rows = _rows(parses_db_path)
    assert (rows[mine]["uploader_verified"], rows[mine]["guild_name"]) == (1, "Exordium")
    assert (rows[mine]["fight_guild"], rows[mine]["ranked"]) == ("Exordium", mine)
    for eid in (other_account, other_character, other_world):
        assert (rows[eid]["uploader_verified"], rows[eid]["guild_name"]) == (0, None)


@pytest.mark.asyncio
async def test_a_hidden_upload_stays_hidden_and_unranked(parses_db_path):
    eid = _store("CLAIM005", "cu-owner")
    with pg_conn(parses_db_path) as conn:
        conn.execute("UPDATE encounters SET success_level = 1, hidden_at = 1 WHERE id = %s", (eid,))
    with _guild():
        await credit_claimed_uploads("cu-owner", "Menludiir", "Varsoon")
    row = _rows(parses_db_path)[eid]
    assert row["hidden_at"] == 1
    assert row["ranked"] is None


@pytest.mark.asyncio
async def test_uploads_older_than_the_window_are_left_alone(parses_db_path):
    eid = _store("CLAIM006", "cu-owner")
    with pg_conn(parses_db_path) as conn:
        conn.execute("UPDATE encounters SET ingested_at = %s", (int(time.time()) - CREDIT_WINDOW_S - 60,))
    with _guild():
        assert await credit_claimed_uploads("cu-owner", "Menludiir", "Varsoon") == 0
    assert _rows(parses_db_path)[eid]["uploader_verified"] == 0


def test_the_guild_frozen_on_the_fight_wins_over_todays():
    assert _guild_for({"snapshot_guild": "Old Guild", "snapshot_level": 80}, "New Guild") == "Old Guild"
    assert _guild_for({"snapshot_guild": None, "snapshot_level": 80}, "New Guild") is None  # was unguilded
    assert _guild_for({"snapshot_guild": None, "snapshot_level": None}, "New Guild") == "New Guild"


@pytest.mark.asyncio
async def test_a_failure_never_raises():
    with patch.object(claimed_uploads, "_pending_sync", side_effect=RuntimeError("db down")):
        assert await credit_claimed_uploads("cu-owner", "Menludiir", "Varsoon") == 0


@pytest.mark.asyncio
async def test_admin_approval_schedules_the_credit(app):
    await upsert_user(discord_id="cu-new", discord_name="n", discord_username="n", avatar=None)
    claim = await submit_claim("cu-new", "Menludiir", world="Varsoon")
    credit = AsyncMock(return_value=0)
    with (
        patch("backend.server.api.admin._require_admin", return_value=_ADMIN),
        patch("backend.server.api.admin.credit_claimed_uploads", new=credit),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r = await client.post(f"/api/admin/claims/{claim['id']}/approve")
    assert r.status_code == 200, r.text
    credit.assert_awaited_once_with("cu-new", "Menludiir", "Varsoon")
