from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from pydantic import BaseModel, Field

from backend.server import server_context, spell_audit
from backend.server.api.claim import invalidate_user_claim_cache_all_worlds
from backend.server.api.parses.claimed_uploads import credit_claimed_uploads
from backend.server.api.role_requests import RoleRequestEntry
from backend.server.auth_deps import KNOWN_ROLES
from backend.server.auth_deps import require_admin as _require_admin
from backend.server.constants import ADMIN_PARSE_LIST_MAX_LIMIT, SPELL_AUDIT_DISALLOWED_TIERS
from backend.server.core import session_access
from backend.server.core.audit_log import audit_log
from backend.server.core.executor import run_sync
from backend.server.core.validation import DISCORD_INVITE_RE, printable_label, validate_character_name
from backend.server.db import (
    bump_session_epoch,
    delete_claim,
    delete_claims_for_user,
    get_claim_by_id,
    get_display_names_for_discord_ids,
    get_role_request,
    get_server_by_world_sync,
    get_site_setting,
    grant_role,
    list_all_users,
    list_claims,
    list_role_assignments,
    list_role_requests,
    list_servers_sync,
    review_and_grant_role,
    review_claim,
    review_role_request,
    revoke_role,
    set_default_server_sync,
    set_site_setting,
    set_user_access,
    upsert_server_settings_sync,
)
from backend.server.db.site_settings import DISCORD_INVITE_URL_KEY
from backend.server.parses.db import store as parses_db
from backend.server.server_context import current_world

_log = logging.getLogger(__name__)

router = APIRouter(tags=["admin"])


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class ClaimDetail(BaseModel):
    id: int
    discord_id: str
    discord_name: str | None = None  # NULL when user row missing (LEFT JOIN)
    discord_username: str | None = None
    avatar: str | None = None
    character_name: str
    status: str
    requested_at: int
    reviewed_at: int | None = None
    reviewed_by: str | None = None
    note: str | None = None


class RejectRequest(BaseModel):
    note: str | None = None


class UserItem(BaseModel):
    discord_id: str
    discord_name: str | None = None
    discord_username: str | None = None
    avatar: str | None = None
    first_seen: int
    last_seen: int
    access_status: str
    claim_count: int = 0
    # DB-granted roles (e.g. 'contributor'). Doesn't include 'admin' (env-
    # driven) or 'officer' (dynamic). Joined in via list_role_assignments so
    # this stays a single round-trip to /admin/users.
    roles: list[str] = []


class AdminParseItem(BaseModel):
    id: int
    title: str
    zone: str | None = None
    guild_name: str | None = None
    uploaded_by: str | None = None
    started_at: int
    duration_s: int
    success_level: int
    player_count: int
    hidden: bool
    # Soft-delete provenance for the sanitize view: when it was hidden and
    # by whom (discord id + resolved display name; name is None when the
    # actor never logged into the site or predates hidden_by tracking).
    hidden_at: int | None = None
    hidden_by: str | None = None
    hidden_by_name: str | None = None
    # Soft signals the client attached at upload time. The ACT plugin
    # (v0.1.15+) sends "folder_hint_mismatch"; EQ2Parser sends the
    # log-provenance stamps "log_writer_eq2" or "log_writer_unverified",
    # plus a bare "log_foreign_holder". None when the upload carried none.
    # Returned as stored; which values count as a warning is decided by the
    # admin UI alone (frontend/src/clientWarnings.ts: "log_writer_eq2" is
    # the good case, so the ⚠ chip ignores it).
    client_warnings: list[str] | None = None


class TamperReportItem(BaseModel):
    """One row from the audit channel. Returned by GET /admin/tamper-reports
    so the admin UI can render the working set with reason chip + encounter
    summary + uploader info."""

    id: int
    # The world the report is STORED under. For a routed report that is the
    # active server. For an unrouted one it is whatever the uploader's
    # logger_server left behind: untrusted text, bounded and stripped of
    # non-printable characters at ingest and again on the way out
    # (_unrouted_world_label). Show it as text, never as markup.
    world: str
    # True when ``world`` is not one of the served worlds, so this report
    # belongs to no server's panel and is listed on every panel instead.
    unrouted: bool = False
    act_encid: str
    title: str
    zone: str | None = None
    started_at: int
    ended_at: int
    duration_s: int
    total_damage: int
    encdps: float
    # Reason code from the plugin's X-Lexicon-Tamper-Reason header. Stored
    # verbatim — future plugin versions can emit codes we don't yet
    # recognise and they still surface here as an opaque string.
    reason: str
    reported_at: int
    uploader_logger_name: str
    uploader_discord_id: str
    uploader_discord_name: str
    guild_name: str | None = None
    # NULL when pending review (the working-set state).
    acknowledged_at: int | None = None
    acknowledged_by: str | None = None


class TamperReportListResponse(BaseModel):
    results: list[TamperReportItem]
    # Unacknowledged reports of the ACTIVE server, regardless of the filter
    # in view. It is what acknowledge-all flips, so it excludes unrouted rows.
    pending_count: int
    # Unacknowledged unrouted reports (the same number on every server's
    # panel), regardless of the filter in view.
    unrouted_pending_count: int = 0


class AcknowledgeResponse(BaseModel):
    acknowledged: bool


class AcknowledgeBatchRequest(BaseModel):
    ids: list[int]


class AcknowledgeBatchResponse(BaseModel):
    acknowledged: int  # how many PENDING rows were flipped (skips already-ack'd)


class PurgeResponse(BaseModel):
    deleted: int  # how many rows were hard-deleted


class ServerItem(BaseModel):
    world: str
    subdomain: str
    display_name: str
    max_level: int
    current_xpac: str | None = None
    launch_dt: str | None = None
    next_xpac: str | None = None
    next_xpac_dt: str | None = None
    # Stamped by the automatic xpac rollover — the rankings era-lock cutoff.
    # Read-only here (the rollover loop owns it).
    current_xpac_started_dt: str | None = None
    is_default: bool = False


class ServerSettingsUpdate(BaseModel):
    max_level: Annotated[int, Field(gt=0)]
    current_xpac: str | None = None
    launch_dt: str | None = None
    # Upcoming-expansion countdown (the home-page banner). Clear both to
    # hide the banner; the frontend also hides it once the date passes.
    next_xpac: str | None = None
    next_xpac_dt: str | None = None
    is_default: bool | None = None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/admin/claims", response_model=list[ClaimDetail])
async def list_all_claims(
    request: Request,
    status: Literal["pending", "approved", "rejected"] | None = None,
) -> list[ClaimDetail]:
    """
    List character claims for the active server, optionally filtered by status.
    Scoped to current_world() so an admin on varsoon.* sees only Varsoon claims.
    Pending claims are sorted oldest-first (queue order).
    """
    _require_admin(request)
    claims = await list_claims(status=status, world=current_world())
    return [ClaimDetail(**c) for c in claims]


@router.post("/admin/claims/{claim_id}/approve", response_model=ClaimDetail)
async def approve_claim(claim_id: int, request: Request, background: BackgroundTasks) -> ClaimDetail:
    """Approve a pending claim.  Supersedes any existing approved claim for the user."""
    admin = _require_admin(request)
    result = await review_claim(claim_id, "approved", admin["id"])
    if not result:
        raise HTTPException(status_code=404, detail="Claim not found")
    invalidate_user_claim_cache_all_worlds(result["discord_id"])
    audit_log(
        "claim_approved",
        actor=admin["id"],
        claim_id=claim_id,
        character=result["character_name"],
        discord_id=result["discord_id"],
    )
    background.add_task(credit_claimed_uploads, result["discord_id"], result["character_name"], result["world"])
    return ClaimDetail(**result)


@router.delete("/admin/claims/{claim_id}", status_code=200)
async def remove_claim(claim_id: int, request: Request) -> dict:
    """Permanently delete a claim record."""
    _require_admin(request)
    claim = await get_claim_by_id(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail="Claim not found")
    await delete_claim(claim_id)
    invalidate_user_claim_cache_all_worlds(claim["discord_id"])
    return {"ok": True}


@router.post("/admin/claims/{claim_id}/reject", response_model=ClaimDetail)
async def reject_claim(
    claim_id: int,
    body: RejectRequest,
    request: Request,
) -> ClaimDetail:
    """Reject a pending claim, optionally with a note explaining why."""
    admin = _require_admin(request)
    result = await review_claim(claim_id, "rejected", admin["id"], note=body.note)
    if not result:
        raise HTTPException(status_code=404, detail="Claim not found")
    invalidate_user_claim_cache_all_worlds(result["discord_id"])
    audit_log(
        "claim_rejected",
        actor=admin["id"],
        claim_id=claim_id,
        character=result["character_name"],
        discord_id=result["discord_id"],
        note=(body.note or "")[:80],
    )
    return ClaimDetail(**result)


@router.delete("/admin/users/{discord_id}/claims", status_code=200)
async def remove_all_user_claims(discord_id: str, request: Request) -> dict:
    """Permanently delete every claim record for a user."""
    admin = _require_admin(request)
    count = await delete_claims_for_user(discord_id)
    invalidate_user_claim_cache_all_worlds(discord_id)
    audit_log(
        "claims_purged_for_user",
        actor=admin["id"],
        discord_id=discord_id,
        count=count,
    )
    return {"ok": True, "deleted": count}


@router.get("/admin/users", response_model=list[UserItem])
async def list_users(request: Request) -> list[UserItem]:
    """List all users with access status, claim counts, and DB-granted roles.
    Admin only."""
    _require_admin(request)
    rows = await list_all_users()
    role_map = await list_role_assignments()
    return [UserItem(**r, roles=role_map.get(r["discord_id"], [])) for r in rows]


# ---------------------------------------------------------------------------
# Role management
# ---------------------------------------------------------------------------


@router.post("/admin/users/{discord_id}/roles/{role}", status_code=200)
async def grant_user_role(discord_id: str, role: str, request: Request) -> dict:
    """Grant a role to a user. Rejects unknown role names (typo guard).
    Idempotent — re-granting an existing role returns ok=True, granted=False."""
    admin = _require_admin(request)
    if role not in KNOWN_ROLES:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown role {role!r}. Known roles: {sorted(KNOWN_ROLES)}",
        )
    inserted = await grant_role(discord_id, role, admin["id"])
    if inserted:
        audit_log(
            "role_granted",
            actor=admin["id"],
            role=role,
            discord_id=discord_id,
        )
    # Bust the public /api/supporters cache so the new badge appears
    # without waiting for a process restart. Only fires for the
    # supporter role since the cache only tracks that one — keeps
    # contributor grants from doing useless work.
    if role == "supporter":
        from backend.server.api.supporters import invalidate as _invalidate_supporters

        _invalidate_supporters()
    return {"ok": True, "granted": inserted}


@router.delete("/admin/users/{discord_id}/roles/{role}", status_code=200)
async def revoke_user_role(discord_id: str, role: str, request: Request) -> dict:
    """Revoke a role from a user. 404 when the user didn't have the role."""
    admin = _require_admin(request)
    if role not in KNOWN_ROLES:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown role {role!r}. Known roles: {sorted(KNOWN_ROLES)}",
        )
    removed = await revoke_role(discord_id, role)
    if not removed:
        raise HTTPException(status_code=404, detail="User does not have this role")
    audit_log(
        "role_revoked",
        actor=admin["id"],
        role=role,
        discord_id=discord_id,
    )
    if role == "supporter":
        from backend.server.api.supporters import invalidate as _invalidate_supporters

        _invalidate_supporters()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Role-request review queue
# ---------------------------------------------------------------------------
#
# The user-facing submit/withdraw endpoints live in backend/server/api/role_requests.py;
# admin.py owns the admin queue + approve/reject actions.


class ReviewRoleRequest(BaseModel):
    """Body for reject (and optionally approve) — admin's response note."""

    note: str | None = None


@router.get("/admin/role-requests", response_model=list[RoleRequestEntry])
async def list_pending_role_requests(
    request: Request,
    status: Literal["pending", "approved", "rejected", "withdrawn"] | None = "pending",
) -> list[RoleRequestEntry]:
    """List role requests, defaulting to the pending queue. Pending sorts
    oldest-first (FIFO); resolved sort newest-first for audit browsing."""
    _require_admin(request)
    rows = await list_role_requests(status=status)
    return [RoleRequestEntry(**r) for r in rows]


@router.post("/admin/role-requests/{request_id}/approve", response_model=RoleRequestEntry)
async def approve_role_request(
    request_id: int,
    body: ReviewRoleRequest,
    request: Request,
) -> RoleRequestEntry:
    """Approve a pending request: marks it approved AND inserts the
    corresponding user_roles row in one logical step.

    Idempotency: if the user already happens to hold the role (e.g. admin
    granted it directly between submit + approve), the request still flips
    to approved — grant_role is INSERT OR IGNORE so the role row just stays
    put."""
    admin = _require_admin(request)
    existing = await get_role_request(request_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Request not found")
    if existing["status"] != "pending":
        raise HTTPException(status_code=409, detail=f"Request already {existing['status']}")

    # Single atomic transaction: mark approved + insert user_roles row.
    # A process crash between the two writes can't leave a phantom-approved
    # row whose grant never landed.
    reviewed = await review_and_grant_role(request_id, "approved", admin["id"], body.note)
    if reviewed is None:
        # Lost to a concurrent admin (race). Surface as 409 rather than 200.
        raise HTTPException(status_code=409, detail="Request was reviewed by someone else")
    audit_log(
        "role_request_approved",
        actor=admin["id"],
        request_id=request_id,
        role=reviewed["role"],
        discord_id=reviewed["discord_id"],
    )
    return RoleRequestEntry(**reviewed)


@router.post("/admin/role-requests/{request_id}/reject", response_model=RoleRequestEntry)
async def reject_role_request(
    request_id: int,
    body: ReviewRoleRequest,
    request: Request,
) -> RoleRequestEntry:
    """Reject a pending request with an optional explanation note."""
    admin = _require_admin(request)
    existing = await get_role_request(request_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Request not found")
    if existing["status"] != "pending":
        raise HTTPException(status_code=409, detail=f"Request already {existing['status']}")
    reviewed = await review_role_request(request_id, "rejected", admin["id"], body.note)
    if reviewed is None:
        raise HTTPException(status_code=409, detail="Request was reviewed by someone else")
    audit_log(
        "role_request_rejected",
        actor=admin["id"],
        request_id=request_id,
        role=reviewed["role"],
        discord_id=reviewed["discord_id"],
        note=(body.note or "")[:80],
    )
    return RoleRequestEntry(**reviewed)


@router.get("/admin/parses", response_model=list[AdminParseItem])
async def list_parses_admin(
    request: Request,
    search: str | None = None,
    limit: int = 200,
    before: int | None = None,
    before_id: int | None = None,
    hidden: bool = False,
    status: Literal["all", "visible", "hidden"] = "all",
    id: int | None = None,
    title: str | None = Query(None, max_length=200),
    zone: str | None = Query(None, max_length=200),
    guild: str | None = Query(None, max_length=200),
    uploader: str | None = Query(None, max_length=200),
    since: int | None = None,
    until: int | None = None,
    min_players: int | None = Query(None, ge=0),
    result: int | None = Query(None, ge=0, le=3),
) -> list[AdminParseItem]:
    """All parse encounters (including hidden/soft-deleted) for the sanitize
    view, scoped to the active server, newest first. Admin only. ``before``
    is the pagination cursor (only rows strictly older than that unix
    timestamp) — the frontend's "Load older" passes the last row's
    started_at back to page through the full history, with ``before_id``
    (the row's id) so uploads sharing that start second are not skipped. ``status`` narrows to
    visible or hidden (soft-deleted, the bulk-restore workflow) rows;
    ``hidden=true`` is the older spelling of ``status=hidden``.

    One filter per table column, ANDed (see
    ``ParsesStore.list_encounters_for_admin``): ``id``, ``title``, ``zone``,
    ``guild``, ``uploader``, ``since``/``until`` (unix seconds),
    ``min_players``, ``result`` (success_level).

    Hard-purge uses the existing DELETE /api/parses/{id}?purge=1 and
    /api/parses/batch?ids=...&purge=1; restore uses POST
    /api/parses/batch/unhide?ids=..."""
    _require_admin(request)
    limit = max(1, min(limit, ADMIN_PARSE_LIST_MAX_LIMIT))
    world = current_world()
    hidden_only = hidden or status == "hidden"

    def _query() -> list[dict]:
        conn = parses_db.init_db()
        try:
            return parses_db.list_encounters_for_admin(
                conn,
                search=search,
                limit=limit,
                world=world,
                before=before,
                before_id=before_id,
                hidden_only=hidden_only,
                visible_only=status == "visible" and not hidden_only,
                encounter_id=id,
                title=title,
                zone=zone,
                guild=guild,
                uploader=uploader,
                since=since,
                until=until,
                min_players=min_players,
                result=result,
            )
        finally:
            conn.close()

    rows = await run_sync(_query)
    hider_ids = sorted({r["hidden_by"] for r in rows if r.get("hidden_by")})
    hider_names = await get_display_names_for_discord_ids(hider_ids) if hider_ids else {}
    return [
        AdminParseItem(
            id=r["id"],
            title=r["title"],
            zone=r["zone"],
            guild_name=r["guild_name"],
            uploaded_by=r["uploaded_by"],
            started_at=r["started_at"],
            duration_s=r["duration_s"],
            success_level=r["success_level"],
            player_count=r["player_count"],
            hidden=bool(r["hidden_at"]),
            hidden_at=r["hidden_at"],
            hidden_by=r.get("hidden_by"),
            hidden_by_name=hider_names.get(r["hidden_by"]) if r.get("hidden_by") else None,
            client_warnings=_decode_client_warnings(r.get("client_warnings")),
        )
        for r in rows
    ]


def _decode_client_warnings(raw: str | None) -> list[str] | None:
    """Decode the JSON-encoded ``encounters.client_warnings`` column for
    response shaping. Returns None for NULL / empty / unparseable values
    so the frontend can use a single ``warnings?.length`` check to decide
    whether to render the chip.

    Storage-side sanitisation (see ``_insert_encounter_rows_sync``) keeps
    the values to a known list-of-strings shape, so decode failures here
    really do mean "the column is corrupt" — fail closed by returning
    None rather than surfacing garbage to the admin UI.
    """
    if not raw:
        return None
    import json

    try:
        decoded = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(decoded, list):
        return None
    result = [str(x) for x in decoded if isinstance(x, str) and x]
    return result or None


# ---------------------------------------------------------------------------
# Tamper-report audit panel
# ---------------------------------------------------------------------------

# The tamper-report route cleans and bounds the world it stores
# (tamper_report._world_for_report), but rows written before it did hold
# logger_server as sent, up to the model's old 64-character bound.
_LEGACY_STORED_WORLD_MAX = 64


def _unrouted_world_label(stored: str | None) -> str:
    """The stored world of an unrouted report, as the panel shows it:
    untrusted upload text, so non-printable characters are removed and the
    length is capped here as well, whatever the row holds."""
    return printable_label(stored, _LEGACY_STORED_WORLD_MAX) or "unknown"


@router.get("/admin/tamper-reports", response_model=TamperReportListResponse)
async def list_tamper_reports_admin(
    request: Request,
    status: Literal["pending", "ack", "all"] = "pending",
    reason: str | None = None,
    limit: int = 200,
) -> TamperReportListResponse:
    """Tamper reports for the active server, pending-only by default;
    ``reason`` filters to one code. ``pending_count`` is ALWAYS the active
    server's total unacknowledged count, regardless of the filter in view.

    The listing also carries the UNROUTED reports, each marked
    ``unrouted=True`` and sorted after the server's own: reports whose stored
    world is not a served world (``server_context.served_worlds``). The
    tamper-report route does not gate ``logger_server``, so a report can be
    stored under a missing, malformed or unserved server name; scoping this
    listing to ``current_world()`` alone left those visible on no panel.
    They show on every server's panel and are counted separately in
    ``unrouted_pending_count``. Acknowledging one by id or in a batch works
    as for any report; acknowledge-all and purge stay scoped to the active
    server and do not touch them (they age out with the retention sweep).
    """
    _require_admin(request)
    limit = max(1, min(limit, ADMIN_PARSE_LIST_MAX_LIMIT))
    world = current_world()
    served = server_context.served_worlds()

    def _query() -> tuple[list[dict], int, int]:
        conn = parses_db.init_db()
        try:
            rows = parses_db.list_tamper_reports_for_panel(
                conn,
                world=world,
                served_worlds=served,
                reason=reason,
                status=status,
                limit=limit,
            )
            pending = parses_db.count_pending_tamper_reports(conn, world=world)
            unrouted_pending = parses_db.count_pending_unrouted_tamper_reports(conn, served)
            return rows, pending, unrouted_pending
        finally:
            conn.close()

    rows, pending_count, unrouted_pending_count = await run_sync(_query)
    return TamperReportListResponse(
        results=[
            TamperReportItem(
                id=r["id"],
                world=_unrouted_world_label(r["world"]) if r["unrouted"] else r["world"],
                unrouted=bool(r["unrouted"]),
                act_encid=r["act_encid"],
                title=r["title"],
                zone=r["zone"],
                started_at=r["started_at"],
                ended_at=r["ended_at"],
                duration_s=r["duration_s"],
                total_damage=r["total_damage"],
                encdps=r["encdps"],
                reason=r["reason"],
                reported_at=r["reported_at"],
                uploader_logger_name=r["uploader_logger_name"] or "",
                uploader_discord_id=r["uploader_discord_id"] or "",
                uploader_discord_name=r["uploader_discord_name"] or "",
                guild_name=r["guild_name"],
                acknowledged_at=r["acknowledged_at"],
                acknowledged_by=r["acknowledged_by"],
            )
            for r in rows
        ],
        pending_count=pending_count,
        unrouted_pending_count=unrouted_pending_count,
    )


@router.post(
    "/admin/tamper-reports/{report_id}/acknowledge",
    response_model=AcknowledgeResponse,
)
async def acknowledge_tamper_report(
    report_id: int,
    request: Request,
) -> AcknowledgeResponse:
    """Mark a tamper report as reviewed. One-way — no unacknowledge.
    Returns ``acknowledged=True`` if a pending row was flipped, False if
    the report didn't exist OR was already acknowledged.

    Acknowledge stamps the admin's Discord id, mirroring how role-grant
    audit rows record the actor.
    """
    user = _require_admin(request)
    actor_id = str(user.get("id") or "")
    now_unix = int(datetime.now().timestamp())

    def _ack() -> bool:
        conn = parses_db.init_db()
        try:
            return parses_db.acknowledge_tamper_report(
                conn,
                report_id,
                acknowledged_at=now_unix,
                acknowledged_by=actor_id,
            )
        finally:
            conn.close()

    flipped = await run_sync(_ack)
    if flipped:
        audit_log(
            "tamper_report.acknowledge",
            actor=actor_id,
            report_id=report_id,
        )
    return AcknowledgeResponse(acknowledged=flipped)


@router.post(
    "/admin/tamper-reports/acknowledge-batch",
    response_model=AcknowledgeBatchResponse,
)
async def acknowledge_tamper_reports_batch(
    request: Request,
    body: AcknowledgeBatchRequest,
) -> AcknowledgeBatchResponse:
    """Bulk-acknowledge tamper reports in one action. Same one-way
    semantics as the single endpoint: only pending rows flip; already
    acknowledged or unknown ids are skipped silently. Returns the
    flipped count so the panel can report what actually changed.
    """
    user = _require_admin(request)
    actor_id = str(user.get("id") or "")
    ids = list(dict.fromkeys(body.ids))[:500]  # dedupe, cap fan-out
    if not ids:
        raise HTTPException(status_code=400, detail="ids must not be empty")
    now_unix = int(datetime.now().timestamp())

    def _ack_batch() -> int:
        conn = parses_db.init_db()
        try:
            return parses_db.acknowledge_tamper_reports(
                conn,
                ids,
                acknowledged_at=now_unix,
                acknowledged_by=actor_id,
            )
        finally:
            conn.close()

    flipped = await run_sync(_ack_batch)
    if flipped:
        audit_log(
            "tamper_report.acknowledge_batch",
            actor=actor_id,
            count=flipped,
            ids=",".join(str(i) for i in ids[:20]) + (" …" if len(ids) > 20 else ""),
        )
    return AcknowledgeBatchResponse(acknowledged=flipped)


@router.post(
    "/admin/tamper-reports/acknowledge-all",
    response_model=AcknowledgeBatchResponse,
)
async def acknowledge_all_tamper_reports(request: Request) -> AcknowledgeBatchResponse:
    """Acknowledge EVERY pending tamper report for the active server in one
    statement. The escape hatch for spam floods — a hammering uploader can
    create tens of thousands of reports that the 500-id batch endpoint can't
    clear in a sane number of round-trips. One-way, like the other ack paths;
    scoped to ``current_world()``."""
    user = _require_admin(request)
    actor_id = str(user.get("id") or "")
    world = current_world()
    now_unix = int(datetime.now().timestamp())

    def _ack_all() -> int:
        conn = parses_db.init_db()
        try:
            return parses_db.acknowledge_all_pending_tamper_reports(
                conn,
                world,
                acknowledged_at=now_unix,
                acknowledged_by=actor_id,
            )
        finally:
            conn.close()

    flipped = await run_sync(_ack_all)
    if flipped:
        audit_log(
            "tamper_report.acknowledge_all",
            actor=actor_id,
            world=world,
            count=flipped,
        )
    return AcknowledgeBatchResponse(acknowledged=flipped)


@router.post(
    "/admin/tamper-reports/purge-acknowledged",
    response_model=PurgeResponse,
)
async def purge_acknowledged_tamper_reports(request: Request) -> PurgeResponse:
    """Hard-delete already-acknowledged tamper reports for the active server
    to reclaim space after a spam flood. Pending (unreviewed) rows are never
    touched — acknowledge them first if you want them gone. Scoped to
    ``current_world()``."""
    user = _require_admin(request)
    actor_id = str(user.get("id") or "")
    world = current_world()

    def _purge() -> int:
        conn = parses_db.init_db()
        try:
            return parses_db.delete_acknowledged_tamper_reports(conn, world)
        finally:
            conn.close()

    deleted = await run_sync(_purge)
    if deleted:
        audit_log(
            "tamper_report.purge_acknowledged",
            actor=actor_id,
            world=world,
            count=deleted,
        )
    return PurgeResponse(deleted=deleted)


# ---------------------------------------------------------------------------
# Server settings editor
# ---------------------------------------------------------------------------


@router.get("/admin/servers", response_model=list[ServerItem])
async def list_servers_admin(request: Request) -> list[ServerItem]:
    """List all registered servers with their current settings. Admin only."""
    _require_admin(request)
    rows = list_servers_sync()
    return [ServerItem(**r) for r in rows]


@router.put("/admin/servers/{world}", response_model=ServerItem)
async def update_server_settings(
    world: str,
    body: ServerSettingsUpdate,
    request: Request,
) -> ServerItem:
    """Update per-server settings (max_level, current_xpac, launch_dt).

    Returns 404 when ``world`` is not in the registry.
    Validates that ``max_level`` is a positive integer (handled by Pydantic).
    If ``launch_dt`` is provided, it is accepted as-is (ISO-8601 string);
    pass ``null`` to clear it.

    After writing, reloads the in-memory server registry so the change takes
    effect immediately without a restart."""
    admin = _require_admin(request)

    # 404 when the world is not known
    known_worlds = {r["world"] for r in list_servers_sync()}
    if world not in known_worlds:
        raise HTTPException(status_code=404, detail=f"Server {world!r} not found")

    # Validate the datetime fields if provided
    for field_name, value in (("launch_dt", body.launch_dt), ("next_xpac_dt", body.next_xpac_dt)):
        if value is not None:
            try:
                datetime.fromisoformat(value.rstrip("Z"))
            except ValueError as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"{field_name} is not a valid ISO-8601 date/datetime: {value!r}",
                ) from exc

    upsert_server_settings_sync(
        world,
        max_level=body.max_level,
        current_xpac=body.current_xpac,
        launch_dt=body.launch_dt,
        next_xpac=body.next_xpac,
        next_xpac_dt=body.next_xpac_dt,
    )
    # If the caller is explicitly setting this server as the default, flip it.
    # We never unset a default via is_default=False/None — you can only SET one.
    if body.is_default is True:
        set_default_server_sync(world)
    audit_log(
        "server_settings_updated",
        actor=admin["id"],
        world=world,
        max_level=body.max_level,
        xpac=body.current_xpac,
        launch_dt=body.launch_dt,
        next_xpac=body.next_xpac,
        next_xpac_dt=body.next_xpac_dt,
        is_default=body.is_default,
    )
    # Refresh the in-memory registry immediately so new requests see the change.
    server_context.load_registry()

    updated = get_server_by_world_sync(world)
    if updated is None:
        raise HTTPException(status_code=500, detail="Server row disappeared after upsert")
    return ServerItem(**updated)


@router.get("/admin/expansions")
async def list_expansions_admin(request: Request) -> list[dict]:
    """Return distinct expansions (newest first) for populating the admin xpac dropdown.

    Sourced from the zones catalogue.  Returns [] (200) when the zones catalogue is unavailable — never 500.
    """
    _require_admin(request)
    from backend.eq2db.zones import catalogue as zones_db

    return await run_sync(zones_db.list_expansions)


@router.post("/admin/users/{discord_id}/kick", status_code=200)
async def kick_user(discord_id: str, request: Request) -> dict:
    """
    Deny a user's access and permanently delete all their claims.
    Use this to fully remove a user's presence from the system.
    Admin cannot kick themselves.
    """
    admin = _require_admin(request)
    if discord_id == admin["id"]:
        raise HTTPException(status_code=400, detail="You cannot kick yourself")
    if not await set_user_access(discord_id, "denied"):
        raise HTTPException(status_code=404, detail="User not found")
    count = await delete_claims_for_user(discord_id)
    await bump_session_epoch(discord_id)
    session_access.invalidate(discord_id)
    invalidate_user_claim_cache_all_worlds(discord_id)
    audit_log(
        "user_kicked",
        actor=admin["id"],
        discord_id=discord_id,
        claims_deleted=count,
    )
    return {"ok": True, "claims_deleted": count}


@router.delete("/admin/users/{discord_id}", status_code=200)
async def erase_user(discord_id: str, request: Request) -> dict:
    """Right-to-erasure, admin-initiated (the privacy policy names this as
    the route for requests that arrive by email). Unlike kick, this removes
    the users row and everything keyed to it and strips the Discord identity
    from their uploads; see backend/server/db/erasure.py for exactly what is
    deleted vs tombstoned. Admin cannot erase themselves here — use the
    self-service route like everyone else."""
    from backend.server import metrics
    from backend.server.api import supporters
    from backend.server.db.erasure import erase_user_sync

    admin = _require_admin(request)
    if discord_id == admin["id"]:
        raise HTTPException(status_code=400, detail="Use the account page to delete your own account")
    result = await run_sync(erase_user_sync, discord_id)
    if not result.found:
        raise HTTPException(status_code=404, detail="User not found")
    session_access.invalidate(discord_id)
    invalidate_user_claim_cache_all_worlds(discord_id)
    supporters.invalidate()
    metrics.forget_user(discord_id)
    audit_log(
        "user_erased",
        actor=admin["id"],
        discord_id=discord_id,
        parses_anonymised=result.parses_anonymised,
        voice_observations_deleted=result.voice_observations_deleted,
        tamper_reports_deleted=result.tamper_reports_deleted,
    )
    return {"ok": True, **result.as_dict()}


# ---------------------------------------------------------------------------
# Site-wide settings (not per-server) — the community Discord invite
# ---------------------------------------------------------------------------

# Only a real Discord invite — shared validator (also used by guild
# recruitment profiles); aliased to keep this module's call sites unchanged.
_DISCORD_INVITE_RE = DISCORD_INVITE_RE


class SiteSettingsUpdate(BaseModel):
    discord_invite_url: str | None = None  # None / "" clears the link


class SiteSettingsResponse(BaseModel):
    discord_invite_url: str | None = None


@router.get("/admin/site-settings", response_model=SiteSettingsResponse)
async def get_site_settings(request: Request) -> SiteSettingsResponse:
    _require_admin(request)
    return SiteSettingsResponse(discord_invite_url=await get_site_setting(DISCORD_INVITE_URL_KEY))


@router.put("/admin/site-settings", response_model=SiteSettingsResponse)
async def update_site_settings(body: SiteSettingsUpdate, request: Request) -> SiteSettingsResponse:
    """Set (or clear) the "Join our Discord community" invite shown in the
    footer and on the Support page on every subdomain. Make it a permanent
    invite in Discord (Server Settings → Invites → Expire after: Never, Max
    uses: No limit) — the site shows whatever is saved and does not validate
    it against Discord."""
    admin = _require_admin(request)
    url = (body.discord_invite_url or "").strip() or None
    if url is not None and not _DISCORD_INVITE_RE.match(url):
        raise HTTPException(
            status_code=400,
            detail="discord_invite_url must be an https://discord.gg/<code> or https://discord.com/invite/<code> link",
        )
    await set_site_setting(DISCORD_INVITE_URL_KEY, url, updated_by=admin["id"])
    audit_log("site_settings_updated", actor=admin["id"], key=DISCORD_INVITE_URL_KEY, value=url or "")
    return SiteSettingsResponse(discord_invite_url=await get_site_setting(DISCORD_INVITE_URL_KEY))


# ---------------------------------------------------------------------------
# Spell audit — flagged characters (backend/server/spell_audit.py)
# ---------------------------------------------------------------------------


class FlaggedCharacterItem(BaseModel):
    world: str
    name: str
    reason: str
    details: Any = None  # the offending spells, or a note
    flagged_at: int
    flagged_by: str
    cleared_at: int | None = None
    cleared_by: str | None = None


class FlaggedCharacterListResponse(BaseModel):
    results: list[FlaggedCharacterItem]
    since: int  # the enforcement cutoff (unix seconds)
    tiers: list[str]


class FlagCharacterInput(BaseModel):
    name: str = Field(min_length=1, max_length=32)
    note: str | None = Field(default=None, max_length=300)


class FlagActionResponse(BaseModel):
    ok: bool = True
    new: bool = False
    barred: int = 0
    reports: int = 0
    restored: int = 0


def _flag_item(r: dict) -> FlaggedCharacterItem:
    details = None
    if r.get("details"):
        try:
            details = json.loads(r["details"])
        except ValueError:
            details = r["details"]
    return FlaggedCharacterItem(
        world=r["world"],
        name=r["name"],
        reason=r["reason"],
        details=details,
        flagged_at=r["flagged_at"],
        flagged_by=r["flagged_by"],
        cleared_at=r.get("cleared_at"),
        cleared_by=r.get("cleared_by"),
    )


@router.get("/admin/flagged-characters", response_model=FlaggedCharacterListResponse)
async def list_flagged_characters_admin(
    request: Request, include_cleared: bool = False
) -> FlaggedCharacterListResponse:
    _require_admin(request)
    world = current_world()

    def _query() -> list[dict]:
        conn = parses_db.init_db()
        try:
            return parses_db.list_flagged_characters(conn, world, include_cleared=include_cleared)
        finally:
            conn.close()

    rows = await run_sync(_query)
    return FlaggedCharacterListResponse(
        results=[_flag_item(r) for r in rows],
        since=spell_audit.since_ts(),
        tiers=list(SPELL_AUDIT_DISALLOWED_TIERS),
    )


@router.post("/admin/flagged-characters", response_model=FlagActionResponse)
async def flag_character_admin(request: Request, body: FlagCharacterInput) -> FlagActionResponse:
    """Manual flag: bars the character's parses from the rankings (and reports them) since
    the cutoff, exactly like an audit hit."""
    admin = _require_admin(request)
    name = body.name.strip()
    if validate_character_name(name) is None:
        raise HTTPException(status_code=400, detail="name must be a plain character name (letters, 1-15)")
    result = await spell_audit.flag_character(
        current_world(),
        name,
        reason=spell_audit.REASON_MANUAL,
        details={"note": (body.note or "").strip() or None, "by": admin["id"]},
        by=admin["id"],
    )
    return FlagActionResponse(new=result["new"], barred=result["barred"], reports=result["reports"])


@router.delete("/admin/flagged-characters/{name}", response_model=FlagActionResponse)
async def clear_flagged_character_admin(request: Request, name: str) -> FlagActionResponse:
    """Clear a flag; parses barred only by it rank again (unless another
    flagged character is in them)."""
    admin = _require_admin(request)
    if validate_character_name(name.strip()) is None:
        raise HTTPException(status_code=400, detail="name must be a plain character name (letters, 1-15)")
    result = await spell_audit.clear_character(current_world(), name.strip(), by=admin["id"])
    if not result["cleared"]:
        raise HTTPException(status_code=404, detail="No active flag for that character")
    return FlagActionResponse(restored=result["restored"])


@router.post("/admin/spell-audit/run")
async def run_spell_audit_admin(request: Request, force_rescan: bool = False) -> dict:
    """Start a sweep now (background). ``force_rescan`` ignores the daily
    per-character throttle."""
    admin = _require_admin(request)
    audit_log("spell_audit_run_requested", actor=admin["id"], force_rescan=force_rescan)
    asyncio.create_task(spell_audit.run_spell_audit(force_rescan=force_rescan))
    return {"started": True}
