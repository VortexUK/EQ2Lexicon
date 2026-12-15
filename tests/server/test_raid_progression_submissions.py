"""Guild progression board, part two (backend/server/api/raid_progression.py):
manual raid-boss kills, officer kill submissions with screenshots, the
curator queue, its decisions, the existing-kill warnings and the purge.

Guild and person names here are invented."""

from __future__ import annotations

import io
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from backend.server.api import raid_progression as rp
from backend.server.parses import db as parses_db
from tests.fixtures.progression import (  # progression_env_fixture is the env fixture
    ADMIN,
    BOSS_LIST,
    DAY,
    FILTERS,
    HOUR,
    OFFICER,
    SMALL_PNG,
    T0,
    WORLD,
    ZONE_LIST,
    Env,
    api_client,
    get_queue,
    image_rows,
    manual_kills,
    png,
    progression_env_fixture,  # noqa: F401
    rank_kill,
    submit,
)
from tests.fixtures.users import make_fake_admin, make_fake_user

# ---------------------------------------------------------------------------
# Curator: manual raid-boss kills
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_list_and_replace_a_raid_boss_kill(app, env: Env) -> None:
    async with api_client(app) as client:
        r = await client.post(
            "/api/admin/progression/kills",
            json={"zone": "big raid", "boss": "ALPHA", "guild_name": "Exordium", "killed_at": T0, "note": "vod"},
        )
        assert r.status_code == 200, r.text
        kill = r.json()
        # The boss is stored under its canonical spelling.
        assert {k: v for k, v in kill.items() if k != "id"} == {
            "guild_name": "Exordium",
            "killed_at": T0,
            "note": "vod",
            "special_id": None,
            "special_name": None,
            "zone": "Big Raid",
            "boss": "Alpha",
        }
        again = await client.post(
            "/api/admin/progression/kills",
            json={"zone": "Big Raid", "boss": "Alpha", "guild_name": "exordium", "killed_at": T0 - HOUR},
        )
        # A replacement is a new row; the old one is removed, not lost.
        assert again.json()["id"] != kill["id"] and again.json()["killed_at"] == T0 - HOUR
        assert [(k["killed_at"], k["deleted_at"] is not None) for k in manual_kills(removed=True)] == [
            (T0, True),
            (T0 - HOUR, False),
        ]

        listed = (await client.get("/api/admin/progression/kills")).json()
        assert listed == {
            "kills": [
                {
                    "id": again.json()["id"],
                    "guild_name": "exordium",
                    "killed_at": T0 - HOUR,
                    "note": None,
                    "special_id": None,
                    "special_name": None,
                    "zone": "Big Raid",
                    "boss": "Alpha",
                    "recorded_by_name": None,
                    "can_remove": True,
                }
            ]
        }

        unknown = await client.post(
            "/api/admin/progression/kills",
            json={"zone": "Big Raid", "boss": "Nobody", "guild_name": "Exordium", "killed_at": T0},
        )
        assert unknown.status_code == 400
        for body in (
            {"guild_name": "G", "killed_at": T0},
            {"special_id": 1, "zone": "Big Raid", "boss": "Alpha", "guild_name": "G", "killed_at": T0},
            {"zone": "Big Raid", "guild_name": "G", "killed_at": T0},
            {"special_id": 1, "boss": "Alpha", "guild_name": "G", "killed_at": T0},
        ):
            assert (await client.post("/api/admin/progression/kills", json=body)).status_code == 422, body


@pytest.mark.asyncio
async def test_manual_raid_boss_kill_beats_a_later_parse_on_the_board(app, env: Env) -> None:
    env.kills = [rank_kill("Alpha", "Exordium", T0 + DAY, eid=55), rank_kill("Alpha", "Second", T0 + 2 * DAY, eid=56)]
    async with api_client(app) as client:
        before = (await client.get("/api/rankings/progression")).json()
        assert [(g["guild_name"], g["kills"][0]["encounter_id"]) for g in before["guilds"]] == [
            ("Exordium", 55),
            ("Second", 56),
        ]
        await client.post(
            "/api/admin/progression/kills",
            json={"zone": "Big Raid", "boss": "Alpha", "guild_name": "Second", "killed_at": T0},
        )
        after = (await client.get("/api/rankings/progression")).json()
    second = next(g for g in after["guilds"] if g["guild_name"] == "Second")
    assert (second["kills"][0]["killed_at"], second["kills"][0]["encounter_id"], second["server_firsts"]) == (
        T0,
        None,
        1,
    )


# ---------------------------------------------------------------------------
# Officer gating
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_only_an_officer_of_that_guild_on_this_server_may_submit(app, env: Env) -> None:
    from backend.server import db, server_context

    db.upsert_server_settings_sync("Varsoon", max_level=80, current_xpac=None, launch_dt=None)
    db.upsert_server_settings_sync("Wuoshi", max_level=80, current_xpac=None, launch_dt=None)
    server_context.load_registry()
    async with api_client(app) as client:
        wrong_guild = await submit(client, guild_name="Some Other Guild")
        assert wrong_guild.status_code == 403
        # The same guild name on another server: not an officer there.
        wrong_world = await submit(client, headers={"x-server": "wuoshi"})
        assert wrong_world.status_code == 403
        env.officer_of = {}
        not_officer = await submit(client)
        assert not_officer.status_code == 403
        assert (await client.get("/api/rankings/progression/submit-options")).json()["guilds"] == []
        assert (await client.get("/api/rankings/progression/submissions/mine")).json() == {"submissions": []}
    assert image_rows() == 0


@pytest.mark.asyncio
async def test_officer_guilds_reads_claims_cache_and_ranks_without_census() -> None:
    claims = {
        WORLD: {"approved": [{"character_name": "Wrenna"}, {"character_name": "Holtby"}, {"character_name": "Pim"}]},
        "Wuoshi": {"approved": []},
    }
    cache = MagicMock()
    cache.get_stale.side_effect = lambda key: (
        (SimpleNamespace(guild_name="Exordium"), False) if "wrenna" in key.lower() else (None, False)
    )
    rank_maps = {"Exordium": {"wrenna": 2}, "Lanternfolk": {"holtby": 0}, "Quietmarch": {"pim": 5}}

    async def _rank_map(guild: str) -> dict | None:
        return rank_maps.get(guild)

    with (
        patch.object(rp.users_db, "get_active_claims", AsyncMock(side_effect=lambda d, world: claims[world])),
        patch.object(rp, "character_cache", cache),
        patch.object(
            rp,
            "_stored_characters_sync",
            return_value={"holtby": {"guild_name": "Lanternfolk"}, "pim": {"guild_name": "Quietmarch"}},
        ),
        patch.object(rp.guild_api, "_roster_rank_map_cached", _rank_map),
        # Exordium counts rank 2 as an officer; Lanternfolk's setting leaves
        # rank 0 out, but the leader always counts; Quietmarch's rank 5 is not.
        patch.object(
            rp.guild_api,
            "officer_rank_ids",
            AsyncMock(side_effect=lambda g, w: frozenset({1, 2}) if g != "Quietmarch" else frozenset({0, 1})),
        ),
    ):
        assert await rp._officer_guilds("officer-1", WORLD) == {"exordium": "Exordium", "lanternfolk": "Lanternfolk"}
        assert await rp._officer_guilds("officer-1", "Wuoshi") == {}


# ---------------------------------------------------------------------------
# Screenshots
# ---------------------------------------------------------------------------


def test_a_large_png_becomes_a_smaller_webp_within_1920() -> None:
    raw = png(4000, 3000)
    assert len(raw) < rp.MAX_RAW_IMAGE_BYTES
    out = rp.process_screenshot(raw)
    img = Image.open(io.BytesIO(out))
    assert img.format == "WEBP"
    assert img.size == (1920, 1440)
    assert len(out) < len(raw)


def test_screenshots_refuse_non_images_and_oversized_sources() -> None:
    with pytest.raises(ValueError, match="could not be read"):
        rp.process_screenshot(b"not an image at all")
    huge = io.BytesIO()
    Image.new("L", (10001, 10)).save(huge, format="PNG")
    with pytest.raises(ValueError, match="too large"):
        rp.process_screenshot(huge.getvalue())
    # TIFF is not among the decoders Pillow may pick (``formats=``).
    tiff = io.BytesIO()
    Image.new("RGB", (10, 10)).save(tiff, format="TIFF")
    with pytest.raises(ValueError, match="could not be read"):
        rp.process_screenshot(tiff.getvalue())


def test_the_source_cap_is_20_megapixels_in_total() -> None:
    # Both sides are well under the per-side cap; the total is just over.
    big = io.BytesIO()
    Image.new("L", (5000, 4001)).save(big, format="PNG")
    assert rp._MAX_SOURCE_PIXELS == 20_000_000
    with pytest.raises(ValueError, match="at most 20 megapixels"):
        rp.process_screenshot(big.getvalue())


def test_an_animated_gif_becomes_its_first_frame() -> None:
    colours = [(220, 20, 20), (20, 220, 20), (20, 20, 220)]
    frames = [Image.new("RGB", (40, 30), c) for c in colours]
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    assert Image.open(io.BytesIO(buf.getvalue())).n_frames == 3
    out = Image.open(io.BytesIO(rp.process_screenshot(buf.getvalue())))
    assert out.format == "WEBP"
    assert getattr(out, "n_frames", 1) == 1 and not getattr(out, "is_animated", False)
    assert out.size == (40, 30)
    r, g, b = out.convert("RGB").getpixel((20, 15))
    assert r > 150 and g < 80 and b < 80  # the first frame's red


def _jpeg_with_metadata(size: tuple[int, int], orientation: int) -> bytes:
    from PIL import ImageCms

    img = Image.new("RGB", size, (200, 40, 40))
    # The left half differs, so a rotation is visible in the pixels too.
    img.paste((40, 40, 200), (0, 0, size[0] // 2, size[1]))
    exif = Image.Exif()
    exif[0x0112] = orientation  # Orientation
    exif[0x010F] = "Invented Camera Co"  # Make
    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif, icc_profile=icc, quality=95)
    return buf.getvalue()


def test_the_output_carries_no_exif_or_icc() -> None:
    raw = _jpeg_with_metadata((64, 48), orientation=1)
    src = Image.open(io.BytesIO(raw))
    assert src.info.get("exif") and src.info.get("icc_profile")
    out_bytes = rp.process_screenshot(raw)
    out = Image.open(io.BytesIO(out_bytes))
    assert "exif" not in out.info and "icc_profile" not in out.info and "xmp" not in out.info
    assert len(out.getexif()) == 0
    # No metadata chunks in the WebP container at all.
    assert b"EXIF" not in out_bytes and b"ICCP" not in out_bytes and b"Invented Camera Co" not in out_bytes


def test_exif_orientation_is_applied() -> None:
    # Orientation 6: the camera was turned, the stored 80x40 frame shows
    # upright as 40x80 with the stored left half on top.
    out = Image.open(io.BytesIO(rp.process_screenshot(_jpeg_with_metadata((80, 40), orientation=6))))
    assert out.size == (40, 80)
    rgb = out.convert("RGB")
    top, bottom = rgb.getpixel((20, 10)), rgb.getpixel((20, 70))
    assert top[2] > top[0] and bottom[0] > bottom[2]


@pytest.mark.asyncio
async def test_submission_image_validation(app, env: Env) -> None:
    async with api_client(app) as client:
        not_image = await submit(client, images=[b"GIF89a but not really"])
        assert not_image.status_code == 400
        too_many = await submit(client, images=[SMALL_PNG] * 5)
        assert too_many.status_code == 400
        oversize = await submit(client, images=[b"\x89PNG" + b"\0" * rp.MAX_RAW_IMAGE_BYTES])
        assert oversize.status_code == 413
        none = await client.post(
            "/api/rankings/progression/submissions",
            data={"guild_name": "Exordium", "kind": "boss", "zone": "Big Raid", "boss": "Alpha", "killed_at": str(T0)},
        )
        assert none.status_code == 400
        assert image_rows() == 0

        big = png(4000, 3000)
        ok = await submit(client, images=[big, SMALL_PNG])
        assert ok.status_code == 200, ok.text
        assert ok.json() == {"id": ok.json()["id"], "status": "pending"}
        (sub,) = await get_queue(client)
        assert len(sub["images"]) == 2
        first = await client.get(f"/api/admin/progression/submissions/{sub['id']}/images/{sub['images'][0]['id']}")
        assert first.status_code == 200
        assert first.headers["content-type"] == "image/webp"
        assert first.headers["cache-control"] == "no-store"
        img = Image.open(io.BytesIO(first.content))
        assert img.format == "WEBP" and max(img.size) <= 1920
        assert len(first.content) == sub["images"][0]["byte_size"] < len(big)


# ---------------------------------------------------------------------------
# The submission flow
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_submit_options_and_mine(app, env: Env, users_schema: str) -> None:
    env.kills = [rank_kill("Beta", "Exordium", T0 + HOUR, eid=9), rank_kill("Alpha", "Rivals", T0, eid=8)]
    async with api_client(app) as client:
        opts = (await client.get("/api/rankings/progression/submit-options")).json()
        assert opts == {
            "guilds": ["Exordium"],
            "expansion": "TSO",
            "targets": [
                {"kind": "boss", "zone": "Big Raid", "boss": "Alpha"},
                {"kind": "boss", "zone": "Big Raid", "boss": "Beta"},
                {"kind": "boss", "zone": "Small Raid", "boss": "Gamma"},
            ],
            "existing": {"Exordium": [{"kind": "boss", "zone": "Big Raid", "boss": "Beta", "killed_at": T0 + HOUR}]},
        }
        rok = (await client.get("/api/rankings/progression/submit-options?xpac=rok")).json()
        assert rok["expansion"] == "RoK" and rok["existing"] == {"Exordium": []}
        assert rok["targets"] == [{"kind": "boss", "zone": "Old Raid", "boss": "Epsilon"}]

        r = await submit(client, guild_name="exordium", note="  first pull  ")
        assert r.status_code == 200, r.text
        mine = (await client.get("/api/rankings/progression/submissions/mine")).json()["submissions"]
    assert mine == [
        {
            "id": r.json()["id"],
            "guild_name": "Exordium",
            "kind": "boss",
            "zone": "Big Raid",
            "boss": "Alpha",
            "killed_at": T0,
            "note": "first pull",
            "status": "pending",
            "submitted_at": mine[0]["submitted_at"],
            "decided_at": None,
            "decision_note": None,
        }
    ]


@pytest.mark.asyncio
async def test_submission_target_and_time_checks(app, env: Env) -> None:
    async with api_client(app) as client:
        assert (await submit(client, boss="Nobody")).status_code == 400
        assert (await submit(client, kind="special", zone=None, boss=None, special_id=999999)).status_code == 400
        assert (await submit(client, kind="nonsense")).status_code == 400
        assert (await submit(client, killed_at=1_400_000_000)).status_code == 400
        assert (await submit(client, killed_at=int(time.time()) + 2 * DAY)).status_code == 400
        assert (await submit(client, note="bad\x07note")).status_code == 400
        assert (await submit(client, note="n" * 301)).status_code == 400
        assert image_rows() == 0


@pytest.mark.asyncio
async def test_duplicate_pending_is_refused(app, env: Env) -> None:
    async with api_client(app) as client:
        assert (await submit(client)).status_code == 200
        dup = await submit(client, guild_name="EXORDIUM", killed_at=T0 - HOUR)
        assert dup.status_code == 409
        # Another target is fine.
        assert (await submit(client, boss="Beta")).status_code == 200
    assert image_rows() == 2


@pytest.mark.asyncio
async def test_approve_writes_the_kill_keeps_images_and_shows_on_the_board(app, env: Env) -> None:
    env.kills = [rank_kill("Alpha", "Rivals", T0 + 2 * HOUR, eid=31)]
    async with api_client(app) as client:
        sid = (await submit(client, killed_at=T0 + 5 * HOUR, images=[SMALL_PNG, SMALL_PNG])).json()["id"]
        (sub,) = await get_queue(client)
        image_url = f"/api/admin/progression/submissions/{sid}/images/{sub['images'][0]['id']}"
        assert (await client.get(image_url)).status_code == 200
        # The board is cached before the approval.
        board = (await client.get("/api/rankings/progression")).json()
        assert [g["guild_name"] for g in board["guilds"]] == ["Rivals"]

        # The curator corrects the time: earlier than Rivals' kill.
        r = await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={"killed_at": T0})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True and body["changed"] is True
        assert {k: v for k, v in body["kill"].items() if k != "id"} == {
            "guild_name": "Exordium",
            "killed_at": T0,
            "note": "Approved submission",
            "special_id": None,
            "special_name": None,
            "zone": "Big Raid",
            "boss": "Alpha",
        }
        # The screenshots are kept after the decision (90 days by default).
        assert image_rows() == 2
        assert (await client.get(image_url)).status_code == 200
        assert await get_queue(client) == []
        (decided,) = await get_queue(client, "approved")
        assert decided["status"] == "approved" and decided["decided_at"] is not None
        assert [i["id"] for i in decided["images"]] == [i["id"] for i in sub["images"]]
        assert decided["can_decide"] is False and decided["decided_by_name"] is None
        assert (decided["existing_kill"], decided["server_first_at"], decided["would_be_server_first"]) == (
            None,
            None,
            False,
        )

        board = (await client.get("/api/rankings/progression")).json()
        exordium = board["guilds"][0]
        assert exordium["guild_name"] == "Exordium"
        assert exordium["kills"][0] == {
            "boss": "Alpha",
            "zone": "Big Raid",
            "special": False,
            "killed_at": T0,
            "behind_s": 0,
            "place": 1,
            "points": 100,
            "points_time": 100,
            "points_place": 100,
            "server_first": True,
            "encounter_id": None,
        }

        again = await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={})
        assert again.status_code == 409
        assert (await client.post(f"/api/admin/progression/submissions/{sid}/reject", json={})).status_code == 409
        mine = (await client.get("/api/rankings/progression/submissions/mine")).json()["submissions"]
        assert mine[0]["status"] == "approved"


@pytest.mark.asyncio
async def test_reject_keeps_the_images_and_writes_no_kill(app, env: Env) -> None:
    async with api_client(app) as client:
        sid = (await submit(client)).json()["id"]
        r = await client.post(f"/api/admin/progression/submissions/{sid}/reject", json={"reason": "Wrong boss"})
        assert r.status_code == 200 and r.json() == {"ok": True}
        assert image_rows() == 1 and manual_kills() == []
        (decided,) = await get_queue(client, "rejected")
        assert decided["decision_note"] == "Wrong boss"
        mine = (await client.get("/api/rankings/progression/submissions/mine")).json()["submissions"]
        assert (mine[0]["status"], mine[0]["decision_note"]) == ("rejected", "Wrong boss")
        assert (await client.post(f"/api/admin/progression/submissions/{sid}/reject", json={})).status_code == 409
        assert (await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={})).status_code == 409
        # Rejected, the guild may submit the same boss again.
        assert (await submit(client)).status_code == 200
        assert (await client.get("/api/admin/progression/submissions?status=bogus")).status_code == 400


@pytest.mark.asyncio
async def test_submissions_are_world_scoped(app, env: Env) -> None:
    from backend.server import db, server_context

    db.upsert_server_settings_sync("Varsoon", max_level=80, current_xpac=None, launch_dt=None)
    db.upsert_server_settings_sync("Wuoshi", max_level=80, current_xpac=None, launch_dt=None)
    server_context.load_registry()
    wuoshi = {"x-server": "wuoshi"}
    async with api_client(app) as client:
        sid = (await submit(client)).json()["id"]
        (sub,) = await get_queue(client)
        assert (await client.get("/api/admin/progression/submissions", headers=wuoshi)).json() == {
            "submissions": [],
            "images_total_bytes": 0,
        }
        image = f"/api/admin/progression/submissions/{sid}/images/{sub['images'][0]['id']}"
        assert (await client.get(image, headers=wuoshi)).status_code == 404
        assert (
            await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={}, headers=wuoshi)
        ).status_code == 404
        assert (
            await client.post(f"/api/admin/progression/submissions/{sid}/reject", json={}, headers=wuoshi)
        ).status_code == 404
        assert (await client.get(image)).status_code == 200


# ---------------------------------------------------------------------------
# Existing-kill warnings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_submission_no_earlier_than_the_counted_kill_is_refused(app, env: Env) -> None:
    env.kills = [rank_kill("Alpha", "Exordium", T0, eid=40)]
    async with api_client(app) as client:
        same = await submit(client, killed_at=T0)
        assert same.status_code == 409
        assert same.json()["detail"] == (
            "Your guild already has this kill recorded at 2025-10-09T08:53:20Z; a later time would change nothing."
        )
        assert (await submit(client, killed_at=T0 + HOUR)).status_code == 409
        earlier = await submit(client, killed_at=T0 - HOUR)
        assert earlier.status_code == 200, earlier.text
    assert image_rows() == 1


@pytest.mark.asyncio
async def test_queue_warnings_against_a_parse_kill(app, env: Env, users_schema: str) -> None:
    from backend.server import db as users_db

    await users_db.upsert_user(discord_id="officer-1", discord_name="Wrenna", discord_username="wrenna", avatar=None)
    env.kills = [rank_kill("Alpha", "Exordium", T0 + DAY, eid=40), rank_kill("Alpha", "Rivals", T0 + HOUR, eid=41)]
    async with api_client(app) as client:
        assert (await submit(client, killed_at=T0)).status_code == 200  # earlier than the server first
        assert (await submit(client, boss="Beta", killed_at=T0 + 2 * HOUR)).status_code == 200  # nobody has Beta
        alpha, beta = await get_queue(client)
    assert alpha["submitted_by_name"] == "Wrenna"
    assert alpha["existing_kill"] == {"killed_at": T0 + DAY, "encounter_id": 40, "source": "parse", "delta_s": -DAY}
    assert (alpha["server_first_at"], alpha["would_be_server_first"]) == (T0 + HOUR, True)
    assert (beta["existing_kill"], beta["server_first_at"], beta["would_be_server_first"]) == (None, None, True)
    assert "submitted_by" not in alpha


@pytest.mark.asyncio
async def test_queue_warnings_against_a_manual_kill_and_not_a_server_first(app, env: Env) -> None:
    env.kills = [rank_kill("Alpha", "Rivals", T0, eid=41)]
    async with api_client(app) as client:
        await client.post(
            "/api/admin/progression/kills",
            json={"zone": "Big Raid", "boss": "Alpha", "guild_name": "Exordium", "killed_at": T0 + 3 * HOUR},
        )
        assert (await submit(client, killed_at=T0 + HOUR)).status_code == 200
        (sub,) = await get_queue(client)
    assert sub["existing_kill"] == {
        "killed_at": T0 + 3 * HOUR,
        "encounter_id": None,
        "source": "manual",
        "delta_s": -2 * HOUR,
    }
    assert (sub["server_first_at"], sub["would_be_server_first"]) == (T0, False)


@pytest.mark.asyncio
async def test_approve_reports_whether_the_board_changed(app, env: Env) -> None:
    env.kills = [rank_kill("Alpha", "Exordium", T0 + DAY, eid=40)]
    async with api_client(app) as client:
        sid = (await submit(client, killed_at=T0)).json()["id"]
        # The curator corrects the time to after the parse kill: no change.
        later = await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={"killed_at": T0 + 2 * DAY})
        assert later.status_code == 200 and later.json()["changed"] is False

        sid = (await submit(client, killed_at=T0)).json()["id"]
        earlier = await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={})
        assert earlier.json()["changed"] is True
        assert earlier.json()["kill"]["killed_at"] == T0
    # One row per guild and boss: the second approval moved it earlier.
    assert [(k["boss"], k["killed_at"]) for k in manual_kills()] == [("Alpha", T0)]


@pytest.mark.asyncio
async def test_approve_never_moves_a_manual_kill_later(app, env: Env) -> None:
    async with api_client(app) as client:
        sid = (await submit(client, killed_at=T0 - HOUR)).json()["id"]
        # Meanwhile a curator records an earlier kill by hand.
        await client.post(
            "/api/admin/progression/kills",
            json={"zone": "Big Raid", "boss": "Alpha", "guild_name": "Exordium", "killed_at": T0 - DAY},
        )
        r = await client.post(f"/api/admin/progression/submissions/{sid}/approve", json={})
        assert r.status_code == 200
        assert r.json()["changed"] is False and r.json()["kill"]["killed_at"] == T0 - DAY
    assert [k["killed_at"] for k in manual_kills()] == [T0 - DAY]


# ---------------------------------------------------------------------------
# Specials as submission targets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_special_can_be_submitted_and_approved(app, env: Env) -> None:
    with patch("backend.server.api.raid_progression._find_expansion_short", return_value="TSO"):
        async with api_client(app) as client:
            special = (
                await client.post(
                    "/api/admin/progression/specials", json={"name": "Doom Rock", "expansion_short": "TSO"}
                )
            ).json()
            opts = (await client.get("/api/rankings/progression/submit-options")).json()
            assert opts["targets"][-1] == {"kind": "special", "special_id": special["id"], "name": "Doom Rock"}
            r = await submit(client, kind="special", zone=None, boss=None, special_id=special["id"])
            assert r.status_code == 200, r.text
            (sub,) = await get_queue(client)
            assert (sub["kind"], sub["zone"], sub["boss"]) == ("special", None, "Doom Rock")
            approved = await client.post(f"/api/admin/progression/submissions/{sub['id']}/approve", json={})
            assert approved.json()["kill"]["special_id"] == special["id"]
            board = (await client.get("/api/rankings/progression")).json()
    (g,) = board["guilds"]
    assert g["kills"][0]["boss"] == "Doom Rock" and g["kills"][0]["encounter_id"] is None
    assert g["zone_clears"] == {}


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------


def _seed_submission(conn: Any, label: str, status: str, submitted_at: int, decided_at: int | None = None) -> int:
    row = conn.execute(
        "INSERT INTO progression_submissions (world, guild_name, zone, boss, killed_at, status,"
        " submitted_by, submitted_at, decided_at) VALUES (%s, %s, 'Big Raid', 'Alpha', %s, %s, 'officer-1', %s, %s)"
        " RETURNING id",
        (WORLD, f"Guild {label}", T0, status, submitted_at, decided_at),
    ).fetchone()
    conn.execute(
        "INSERT INTO progression_submission_images (submission_id, position, content_type, data, byte_size)"
        " VALUES (%s, 0, 'image/webp', %s, 3)",
        (row["id"], b"abc"),
    )
    return row["id"]


def test_retention_is_90_days_for_pending_and_decided(parses_db_path: str) -> None:
    from backend.server.parses.cleanup import run_tombstone_sweeps

    assert rp.SUBMISSION_RETENTION_DAYS == 90
    assert rp.IMAGE_RETENTION_AFTER_DECISION_S == 90 * DAY
    now = T0 + 200 * DAY
    keep = 90 * DAY
    conn = parses_db.store.init_db()
    try:
        ids = {
            # Pending: purged (row and images) once submitted_at + 90 days has passed.
            "pending_just_inside": _seed_submission(conn, "a", "pending", now - keep + 1),
            "pending_just_past": _seed_submission(conn, "b", "pending", now - keep - 1),
            # Decided: the row stays; images go at decided_at + 90 days.
            "approved_just_inside": _seed_submission(conn, "c", "approved", now - 2 * keep, now - keep + 1),
            "approved_at_edge": _seed_submission(conn, "d", "approved", now - 2 * keep, now - keep),
            "rejected_just_past": _seed_submission(conn, "e", "rejected", now - 2 * keep, now - keep - 1),
        }
        conn.commit()
    finally:
        conn.close()

    result = run_tombstone_sweeps(now)
    assert result["progression_submissions_expired"] == 1
    assert result["progression_images_expired"] == 2
    assert result["progression_image_bytes"] == 6  # two 3-byte images left

    conn = parses_db.store.init_db()
    try:
        left = {r["id"] for r in conn.execute("SELECT id FROM progression_submissions").fetchall()}
        images = {r["submission_id"] for r in conn.execute("SELECT submission_id FROM progression_submission_images")}
        purged = conn.execute(
            "SELECT actor, actor_name, action, guild_name, target, zone, submission_id FROM progression_activity"
        ).fetchall()
    finally:
        conn.close()
    assert left == set(ids.values()) - {ids["pending_just_past"]}
    assert images == {ids["pending_just_inside"], ids["approved_just_inside"]}
    assert [dict(r) for r in purged] == [
        {
            "actor": None,
            "actor_name": None,
            "action": "submission_purged",
            "guild_name": "Guild b",
            "target": "Alpha",
            "zone": "Big Raid",
            "submission_id": ids["pending_just_past"],
        }
    ]
    again = run_tombstone_sweeps(now)
    assert (again["progression_submissions_expired"], again["progression_images_expired"]) == (0, 0)


def test_a_reopened_submission_counts_from_its_reopening(parses_db_path: str) -> None:
    now = T0 + 200 * DAY
    conn = parses_db.store.init_db()
    try:
        sid = _seed_submission(conn, "a", "pending", now - 100 * DAY)
        conn.execute("UPDATE progression_submissions SET reopened_at = %s WHERE id = %s", (now - DAY, sid))
        assert rp.purge_stale_submissions_sync(conn, now) == 0
        conn.commit()
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_with_no_retention_images_go_at_the_decision(app, env: Env) -> None:
    with patch.object(rp, "IMAGE_RETENTION_AFTER_DECISION_S", 0):
        async with api_client(app) as client:
            first = (await submit(client)).json()["id"]
            second = (await submit(client, boss="Beta")).json()["id"]
            assert image_rows() == 2
            (await client.post(f"/api/admin/progression/submissions/{first}/approve", json={})).raise_for_status()
            (await client.post(f"/api/admin/progression/submissions/{second}/reject", json={})).raise_for_status()
            assert image_rows() == 0
            (decided,) = await get_queue(client, "approved")
            assert decided["images"] == []


@pytest.mark.asyncio
async def test_kept_images_are_served_until_the_purge(app, env: Env) -> None:
    from backend.server.parses.cleanup import run_tombstone_sweeps

    async with api_client(app) as client:
        sid = (await submit(client)).json()["id"]
        (sub,) = await get_queue(client)
        url = f"/api/admin/progression/submissions/{sid}/images/{sub['images'][0]['id']}"
        await client.post(f"/api/admin/progression/submissions/{sid}/reject", json={})
        (decided,) = await get_queue(client, "rejected")
        assert (await client.get(url)).status_code == 200
        total = (await client.get("/api/admin/progression/submissions?status=rejected")).json()["images_total_bytes"]
        assert total == sub["images"][0]["byte_size"]

        run_tombstone_sweeps(decided["decided_at"] + 90 * DAY - 1)
        assert (await client.get(url)).status_code == 200
        run_tombstone_sweeps(decided["decided_at"] + 90 * DAY)
        assert (await client.get(url)).status_code == 404
        body = (await client.get("/api/admin/progression/submissions?status=rejected")).json()
    assert body["submissions"][0]["images"] == [] and body["images_total_bytes"] == 0


def test_a_noisy_1080p_screenshot_stays_small() -> None:
    """The owner's space budget: a busy game screenshot (UI chrome, text,
    noise) re-encodes to roughly 150-300 KB."""
    import random

    from PIL import ImageDraw, ImageFilter

    rng = random.Random(7)
    base = Image.effect_noise((1920, 1080), 48)
    scene = Image.merge("RGB", [base.filter(ImageFilter.GaussianBlur(r)) for r in (1, 2, 3)])
    draw = ImageDraw.Draw(scene)
    for _ in range(400):
        x, y = rng.randrange(1920), rng.randrange(1080)
        colour = (rng.randrange(256), rng.randrange(256), rng.randrange(256))
        draw.rectangle((x, y, x + rng.randrange(4, 120), y + rng.randrange(4, 40)), outline=colour)
        draw.text((x, y), "Exordium 12,345,678 dps", fill=colour)
    buf = io.BytesIO()
    scene.save(buf, format="PNG")
    out = rp.process_screenshot(buf.getvalue())
    assert Image.open(io.BytesIO(out)).size == (1920, 1080)
    print(f"[noisy 1080p] png={len(buf.getvalue())} webp={len(out)}")
    assert 50_000 < len(out) < 400_000
