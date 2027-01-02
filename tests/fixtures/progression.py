"""Shared fixtures and helpers for the progression board tests
(tests/server/test_raid_progression_*.py).

- env (import ``progression_env_fixture`` into the test module; it is
  not in conftest, which must not import the app modules early): officer routes see an officer of Exordium on Varsoon,
  curator routes the env admin; the raid lists, the expansion filters and
  the rankings kills dataset are stubbed (``Env.kills``).

Guild and person names here are invented."""

from __future__ import annotations

import io
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from backend.server.api import raid_progression as rp
from backend.server.parses import db as parses_db
from tests.fixtures.users import make_fake_admin, make_fake_user

WORLD = "Varsoon"
T0 = 1_760_000_000  # 2025-10-09: in the past, so kills pass the date check
HOUR = 3600
DAY = 86400

ADMIN = make_fake_admin(id="admin-1")
OFFICER = make_fake_user(id="officer-1", username="wrenna")

FILTERS = {
    "scopes": [],
    "raid_expansions": [{"short": "TSO", "name": "The Shadow Odyssey"}, {"short": "RoK", "name": "Rise of Kunark"}],
    "default_expansion": "TSO",
}
#: (expansion, zone, wave); both TSO zones are launch content, so the launch
#: clear bonus needs every TSO boss.
ZONE_LIST = (("RoK", "Old Raid", "launch"), ("TSO", "Big Raid", "launch"), ("TSO", "Small Raid", "launch"))
BOSS_LIST = (
    ("RoK", "Old Raid", "Epsilon"),
    ("TSO", "Big Raid", "Alpha"),
    ("TSO", "Big Raid", "Beta"),
    ("TSO", "Small Raid", "Gamma"),
)


#: The zones catalogue as the board's special filter sees it: canonical
#: names (lowercase key) and each zone's expansion. "Open Plains" is the
#: TSO overland zone the seeded special parses are fought in.
ZONE_XPACS = {"Old Raid": "RoK", "Big Raid": "TSO", "Small Raid": "TSO", "Open Plains": "TSO", "Far Fields": "RoK"}


@contextmanager
def stub_zones(
    *,
    expansions: list[dict] | None = None,
    curated: dict[str, str] | None = None,
    era_lock: tuple[str, int] | None = None,
) -> Iterator[None]:
    """Stub the zones lookups the board reads: the expansion selector
    (default: FILTERS' TSO then RoK), the curated rosters a special may be
    shadowed by (``curated``: {mob name: encounter name}, all in Big Raid),
    the server's era lock, and the zone maps (ZONE_XPACS)."""
    xpacs = FILTERS["raid_expansions"] if expansions is None else expansions
    index = {mob.lower(): [("Big Raid", enc)] for mob, enc in (curated or {}).items()}
    rp._curated_encounter_keys.cache_clear()
    try:
        with (
            patch("backend.server.api.raid_progression._raid_expansions", return_value=tuple(xpacs)),
            patch("backend.server.api.rankings._cached_zones_data", return_value=(index, [], [], set())),
            patch("backend.server.api.rankings._era_lock_for", return_value=era_lock),
            patch(
                "backend.server.api.rankings._zone_canonical_map",
                return_value={z.lower(): z for z in ZONE_XPACS},
            ),
            patch(
                "backend.server.api.rankings._zone_expansion_map",
                return_value={z.lower(): x for z, x in ZONE_XPACS.items()},
            ),
        ):
            yield
    finally:
        rp._curated_encounter_keys.cache_clear()


def rank_kill(title: str, guild: str, t: int, *, zone: str = "Big Raid", eid: int = 0) -> dict:
    return {"id": eid or t, "title": title, "zone": zone, "guild_name": guild, "started_at": t, "scope": "raid"}


def png(width: int, height: int) -> bytes:
    """A gradient PNG: compresses well as PNG, but is not a flat colour."""
    gx = Image.linear_gradient("L").resize((width, height))
    gy = gx.transpose(Image.Transpose.ROTATE_90).resize((width, height))
    img = Image.merge("RGB", (gx, gy, Image.new("L", (width, height), 90)))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


SMALL_PNG = png(64, 48)


@dataclass
class Env:
    kills: list[dict] = field(default_factory=list)
    #: {world: {guild key: name}} the officer may submit for.
    officer_of: dict[str, dict[str, str]] = field(default_factory=lambda: {WORLD: {"exordium": "Exordium"}})


@pytest.fixture(name="env")
def progression_env_fixture(app, users_schema: str, parses_db_path: str) -> Iterator[Env]:
    """Officer routes see the officer (an officer of Exordium on Varsoon),
    curator routes the env admin; the raid lists and kills dataset are
    stubbed."""
    state = Env()

    async def _officer_guilds(discord_id: str, world: str) -> dict[str, str]:
        return dict(state.officer_of.get(world, {})) if discord_id == OFFICER["id"] else {}

    async def _kills(world: str) -> list[dict]:  # noqa: ARG001
        return list(state.kills)

    rp._board_cache.clear()
    with (
        patch("backend.server.api.raid_progression._require_user", lambda request=None: OFFICER),  # noqa: ARG005
        patch("backend.server.auth_deps.require_user_session", lambda request=None: ADMIN),  # noqa: ARG005
        patch("backend.server.auth_deps.ADMIN_IDS", frozenset({ADMIN["id"]})),
        patch("backend.server.api.raid_progression._officer_guilds", _officer_guilds),
        patch("backend.server.api.rankings._build_filters", return_value=FILTERS),
        patch("backend.server.api.rankings._kills_swr", _kills),
        patch("backend.server.api.raid_progression._raid_bosses_by_expansion", return_value=BOSS_LIST),
        patch("backend.server.api.raid_progression._raid_zones_by_expansion", return_value=ZONE_LIST),
        stub_zones(),
    ):
        yield state
    rp._board_cache.clear()


def api_client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def submit(
    client: AsyncClient,
    *,
    images: list[bytes] | None = None,
    headers: dict | None = None,
    **fields: Any,
) -> Any:
    data = {"guild_name": "Exordium", "kind": "boss", "zone": "Big Raid", "boss": "Alpha", "killed_at": T0}
    data.update(fields)
    files = [("images", (f"shot{i}.png", raw, "image/png")) for i, raw in enumerate(images or [SMALL_PNG])]
    return await client.post(
        "/api/rankings/progression/submissions",
        data={k: str(v) for k, v in data.items() if v is not None},
        files=files,
        headers=headers,
    )


async def get_queue(client: AsyncClient, status: str = "pending") -> list[dict]:
    r = await client.get(f"/api/admin/progression/submissions?status={status}")
    assert r.status_code == 200, r.text
    return r.json()["submissions"]


def image_rows() -> int:
    conn = parses_db.store.init_db()
    try:
        return conn.execute("SELECT count(*) AS n FROM progression_submission_images").fetchone()["n"]
    finally:
        conn.close()


def manual_kills(*, removed: bool = False) -> list[dict]:
    """The live manual kills (or, with ``removed``, every row)."""
    where = "" if removed else " WHERE deleted_at IS NULL"
    conn = parses_db.store.init_db()
    try:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT zone, boss, special_id, guild_name, killed_at, note, deleted_at"
                f" FROM progression_manual_kills{where} ORDER BY id"
            ).fetchall()
        ]
    finally:
        conn.close()
