from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, Response

load_dotenv()
from pathlib import Path

from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest


class _HashedAssetsStaticFiles(StaticFiles):
    """StaticFiles wrapper that stamps long-lived cache headers on every
    response. ONLY safe for content-addressed file trees (like Vite's
    hashed /assets/*) — the hash in the filename IS the cache key, so
    'immutable' is correct: any content change produces a new filename,
    busting the cache automatically.

    NEVER use this for non-hashed files — root-level index.html, favicon
    etc. need short or no caching so deploys propagate. The serve_spa
    catch-all handles those separately with no-cache headers."""

    async def get_response(self, path: str, scope):  # type: ignore[override]
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware

from backend.server import db as users_db
from backend.server import server_context
from backend.server.api.aa import router as aa_router
from backend.server.api.aa_plans import router as aa_plans_router
from backend.server.api.act_triggers import router as act_triggers_router
from backend.server.api.admin import router as admin_router
from backend.server.api.attendance import router as attendance_router
from backend.server.api.auth import router as auth_router
from backend.server.api.auth_tokens import router as auth_tokens_router
from backend.server.api.census import router as census_router
from backend.server.api.character import prewarm_character_cache
from backend.server.api.character import router as character_router
from backend.server.api.characters import router as characters_router
from backend.server.api.claim import router as claim_router
from backend.server.api.classes import router as classes_router
from backend.server.api.downloads import router as downloads_router
from backend.server.api.export import router as export_router
from backend.server.api.favorites import router as favorites_router
from backend.server.api.guild import router as guild_router
from backend.server.api.guild_officer import router as guild_officer_router
from backend.server.api.guild_recruitment import router as guild_recruitment_router
from backend.server.api.guild_settings import router as guild_settings_router
from backend.server.api.health import router as health_router
from backend.server.api.item import router as item_router
from backend.server.api.item_watch import router as item_watch_router
from backend.server.api.notifications import router as notifications_router
from backend.server.api.parses import router as parses_router
from backend.server.api.progression import router as progression_router
from backend.server.api.raid_planning import router as raid_planning_router
from backend.server.api.raid_progression import router as raid_progression_router
from backend.server.api.raid_schedule import router as raid_schedule_router
from backend.server.api.raid_strategies import router as raid_strategies_router
from backend.server.api.rankings import router as rankings_router
from backend.server.api.recipes import router as recipes_router
from backend.server.api.refresh import router as refresh_router
from backend.server.api.role_requests import router as role_requests_router
from backend.server.api.server import router as server_router
from backend.server.api.stats import prewarm_server_stats
from backend.server.api.stats import router as stats_router
from backend.server.api.supporters import router as supporters_router
from backend.server.api.zones import router as zones_router
from backend.server.api.zones_admin import router as zones_admin_router
from backend.server.cache import aa_cache, character_cache, claim_cache, guild_cache
from backend.server.config import CORS_ORIGINS as _CORS_ORIGINS
from backend.server.config import SESSION_COOKIE_DOMAIN as _SESSION_COOKIE_DOMAIN
from backend.server.config import WORLD as _WORLD
from backend.server.constants import (
    CACHE_SWEEP_INTERVAL_S,
    PARSE_CLEANUP_INTERVAL_S,
    VOICE_OBSERVATION_RETENTION_DAYS,
)
from backend.server.core import census_lifecycle
from backend.server.limiter import limiter
from backend.server.metrics import (
    APP_ERRORS,
    APP_INFO,
    EVENT_LOOP_LAG,
    EVENT_LOOP_LAG_HIST,
    HTTP_REQUEST_DURATION,
    HTTP_REQUESTS,
    _register_db_collector,
    check_metrics_auth,
    mark_loop_ok,
    normalize_http_labels,
    record_user_seen,
    should_track_path,
)
from backend.server.server_context import ServerContextMiddleware

_log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# HTTP metrics middleware
# ---------------------------------------------------------------------------


class _SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Adds defensive HTTP security headers to every response."""

    async def dispatch(self, request: Request, call_next):  # type: ignore[override]
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault(
            "Permissions-Policy",
            "geolocation=(), camera=(), microphone=()",
        )
        if _HTTPS_ONLY:
            response.headers.setdefault(
                "Strict-Transport-Security",
                "max-age=31536000; includeSubDomains",
            )
        return response


class _MetricsMiddleware(BaseHTTPMiddleware):
    """Records per-route request count and latency using the matched route
    template (e.g. /api/character/{name}) rather than the raw path, so
    label cardinality stays low. Requests that match no route (bot probes)
    collapse into a single "(unmatched)" path label — a raw-URL label mints
    a permanent series per probe path and exhausts the metrics backend's
    series limit."""

    async def dispatch(self, request: Request, call_next):  # type: ignore[override]
        start = time.perf_counter()
        response = await call_next(request)
        elapsed = time.perf_counter() - start

        path = request.url.path
        # Slow-request tripwire: Cloudflare 524s the origin at 100s, and a
        # request that slow deserves a log line naming itself — dashboards
        # need Grafana, but the Railway log is what gets pasted into a bug
        # report. 10s is far beyond any healthy endpoint here.
        if elapsed > 10:
            _log.warning(
                "[slow-request] %s %s took %.1fs (status %s)", request.method, path, elapsed, response.status_code
            )
        if should_track_path(path):
            route = request.scope.get("route")
            method, label_path = normalize_http_labels(request.method, getattr(route, "path", None))
            HTTP_REQUESTS.labels(
                method=method,
                path=label_path,
                status_code=str(response.status_code),
            ).inc()
            HTTP_REQUEST_DURATION.labels(path=label_path).observe(elapsed)

            # Server-error counter for the Databases dashboard. Only 5xx — 4xx
            # is mostly user error (auth, validation) and would drown out the
            # actual server-side failures we want to alert on. `source` is the
            # matched route template so spikes can be attributed to the
            # offending endpoint without exploding label cardinality.
            if response.status_code >= 500:
                APP_ERRORS.labels(source=label_path).inc()

            # Feed the fixed-cardinality active_users gauge — the user id
            # stays in app memory, never becomes a metric label.
            if request.method == "GET" and response.status_code < 400:
                user = request.session.get("user")
                if user:
                    record_user_seen(str(user.get("id") or user.get("username") or "?"))

        return response


# ---------------------------------------------------------------------------
# Paths / constants
# ---------------------------------------------------------------------------

_FRONTEND_DIST = Path(__file__).resolve().parent.parent.parent / "frontend" / "dist"


# Discord (and other crawlers) read server-rendered OG tags, not the SPA's JS.
# index.html ships the big "hero" embed (og-image.png + summary_large_image).
# For deep links (item/character/etc.) we serve the same HTML with the image
# swapped to the small square logo + a compact `summary` card, so a shared
# link shows a tidy thumbnail instead of the full splash. Cached per index.html
# mtime (rebuilds after a deploy; process-lifetime otherwise).
_SMALL_EMBED_CACHE: dict[float, str] = {}


def _small_embed_html(index_path: Path) -> str | None:
    """Return index.html rewritten for the compact sub-page Discord embed, or
    None if index.html can't be read."""
    try:
        mtime = index_path.stat().st_mtime
    except OSError:
        return None
    cached = _SMALL_EMBED_CACHE.get(mtime)
    if cached is not None:
        return cached
    try:
        html = index_path.read_text(encoding="utf-8")
    except OSError:
        return None
    small = (
        html.replace("og-image.png", "favicon-192.png")  # og:image + twitter:image
        .replace("summary_large_image", "summary")  # compact card
        .replace('content="1536"', 'content="192"')  # og:image:width
        .replace('content="1024"', 'content="192"')  # og:image:height
    )
    _SMALL_EMBED_CACHE.clear()  # only the current mtime's variant is ever needed
    _SMALL_EMBED_CACHE[mtime] = small
    return small


_ICONS_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "items" / "icons"
_AA_ASSETS_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "AAs"
_SPELL_ICONS_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "spells" / "icons"
_CLASS_ICONS_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "classes" / "icons"

_SESSION_SECRET = os.getenv("SESSION_SECRET", "")
if not _SESSION_SECRET:
    raise RuntimeError(
        "SESSION_SECRET environment variable is not set. "
        'Generate one with: python -c "import secrets; print(secrets.token_hex(32))" '
        "and add it to your .env file or Railway environment."
    )
if len(_SESSION_SECRET) < 32:
    raise RuntimeError(
        "SESSION_SECRET is too short (minimum 32 characters). "
        'Generate a secure value with: python -c "import secrets; print(secrets.token_hex(32))"'
    )

# Set HTTPS_ONLY=false only for local HTTP dev; defaults to true (Secure cookie flag)
_HTTPS_ONLY = os.getenv("HTTPS_ONLY", "true").lower() not in ("0", "false", "no")

# Set SHOW_API_DOCS=true to expose /api/docs and /api/openapi.json (off by default)
_SHOW_DOCS = os.getenv("SHOW_API_DOCS", "false").lower() in ("1", "true", "yes")


# ---------------------------------------------------------------------------
# Exception handlers — surface X-Request-ID in error JSON bodies
# ---------------------------------------------------------------------------


async def _http_exception_handler(request: Request, exc: HTTPException) -> Response:
    """HTTPException → JSON body with the request_id surfaced (for API paths)
    or plain text (for everything else — most importantly static assets).

    Why the split: a missing lazy-loaded chunk (``/assets/X-<hash>.js``)
    404s through here, and a JSON body on a module-script fetch makes the
    browser reject it ("disallowed MIME type") and breaks the SPA.
    """
    from backend.server.core.request_context import request_id_var

    rid = request_id_var.get() or "-"
    # Keep whatever headers the raiser attached (Retry-After on a 429,
    # WWW-Authenticate on a 401) — rebuilding the response would drop them.
    headers = {**(exc.headers or {}), "X-Request-ID": rid}
    if request.url.path.startswith("/api/"):
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail, "request_id": rid},
            headers=headers,
        )
    return Response(
        content=f"{exc.status_code} {exc.detail}",
        status_code=exc.status_code,
        media_type="text/plain",
        headers=headers,
    )


async def _rate_limit_handler(request: Request, exc: RateLimitExceeded) -> Response:
    """slowapi's stock 429 response, with OUR logging: one WARNING per
    (client identity, path) per minute carrying the count of rejections
    since. slowapi's own per-request warning is silenced in logging_config —
    a flood is the one time a per-request line is worthless."""
    from backend.server.core.log_coalesce import coalescer
    from backend.server.limiter import upload_rate_key

    identity = upload_rate_key(request)
    log_it, suppressed = coalescer.allow(f"429|{request.url.path}|{identity}", 60)
    if log_it:
        _log.warning(
            "[ratelimit] %s %s exceeded %s for %s%s",
            request.method,
            request.url.path,
            exc.detail,
            identity,
            f" (+{suppressed} rejections in the last minute)" if suppressed else "",
        )
    return _rate_limit_exceeded_handler(request, exc)


async def _validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """RequestValidationError (422) → JSON body with request_id surfaced.

    Logs the failing field(s) at WARNING so 422s are diagnosable from server
    logs — the client only receives the JSON body, and a plugin may not surface
    it. Logs just loc/type/msg (NOT the raw input value, which can be large or
    carry payload data we don't want in logs).
    """
    from backend.server.core.request_context import request_id_var

    rid = request_id_var.get() or "-"
    summary = (
        "; ".join(
            f"{'.'.join(str(p) for p in e.get('loc', ()))}: {e.get('msg', '')} [{e.get('type', '')}]"
            for e in exc.errors()
        )
        or "<no field detail>"
    )
    _log.warning("[validation] 422 %s %s (request_id=%s) — %s", request.method, request.url.path, rid, summary)
    # exc.errors() can embed non-JSON-serialisable objects (pydantic v2 puts
    # the raised ValueError itself into a field_validator error's ctx) —
    # jsonable_encoder stringifies them instead of crashing the 422 response.
    return JSONResponse(
        status_code=422,
        content={"detail": jsonable_encoder(exc.errors()), "request_id": rid},
        headers={"X-Request-ID": rid},
    )


EVENT_LOOP_LAG_INTERVAL_S = 5.0


def create_app(session_secret: str | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # ---- startup (sync) ----
        # Assert the single-process assumption baked into:
        #   - backend/server/census_events.py — SSE pub/sub uses an in-process asyncio
        #     queue; cross-worker fan-out would need Redis.
        #   - backend/server/api/rankings.py:_cached_zones_data — LRU is per-process;
        #     invalidate_zones_cache() only clears the LRU on THIS worker.
        #
        # Set WEB_CONCURRENCY=1 (or unset it for uvicorn's default) on the
        # deploy. If you ever need to scale workers, the SSE + LRU layers
        # need a Redis-backed rewrite before that flip is safe.
        from backend.core.logging_config import configure_logging

        configure_logging()
        _workers = int(os.getenv("WEB_CONCURRENCY", "1"))
        _log.info("[startup] WEB_CONCURRENCY=%d (must be 1 for in-process SSE + LRU)", _workers)
        # Set in nixpacks.toml [variables]. Logged because nothing else shows
        # whether the allocator setting reached the process.
        _log.info("[startup] MALLOC_ARENA_MAX=%s", os.getenv("MALLOC_ARENA_MAX", "unset"))
        if _workers != 1:
            raise RuntimeError(
                f"WEB_CONCURRENCY={_workers} is incompatible with the in-process "
                f"SSE pub/sub (backend/server/census_events.py) and _cached_zones_data LRU "
                f"(backend/server/api/rankings.py). Set WEB_CONCURRENCY=1 or rewrite "
                f"both layers to use a cross-process backplane before scaling."
            )
        # Postgres: open the shared pools, then apply any pending migrations
        # — a deploy IS a migration run (ledger + advisory lock make this
        # idempotent and safe against overlapping containers). The sync
        # runner goes through run_sync so startup never blocks the loop.
        from backend import pg, pg_migrate
        from backend.server.core.executor import run_sync

        await pg.open_pools()
        _applied = await run_sync(pg_migrate.run)
        if _applied:
            _log.info("[startup] applied %d migration(s): %s", len(_applied), ", ".join(_applied))
        # Open-signup backlog clear: when OPEN_SIGNUP is on, auto-approve any
        # users already waiting in the pending queue so the policy applies to
        # them too (new logins are auto-approved at upsert time). Idempotent —
        # a no-op once nothing is pending.
        from backend.server.config import OPEN_SIGNUP as _OPEN_SIGNUP

        if _OPEN_SIGNUP:
            _approved = await users_db.approve_all_pending()
            _log.info("[startup] OPEN_SIGNUP on — approved %d pending user(s).", _approved)
        server_context.load_registry()
        # Warm one pooled parses connection before the first /api/parses/ingest
        # (nothing is created here — migrations already ran). Release it at
        # once: holding it would leak a sync-pool slot for the process lifetime.
        from backend.server.parses.db import store as parses_db

        parses_db.init_db().close()
        # Register the DB gauge collector and set static app info.
        _register_db_collector()
        APP_INFO.info({"world": _WORLD, "version": "0.1.0"})

        # ---- async background tasks (tracked so shutdown can cancel) ----
        from backend.server import (
            census_health,
            raid_live,
            recruitment_sweep,
            refresh_queue,
            spell_audit,
            xpac_rollover,
        )
        from backend.server.api.parses.list import prewarm_parses_list
        from backend.server.api.rankings import prewarm_rankings_kills

        async def _leader_singletons() -> None:
            """Loops that must run in exactly ONE process: wait for the
            leader lease (a deploy's overlapping container stands by), then
            run them together; cancelling this task cancels them all."""
            from backend.server.core import leader

            if not await leader.wait_until_leader():
                return
            await asyncio.gather(
                refresh_queue.worker_loop(),
                _parse_cleanup_loop(),
                raid_live.poll_loop(),
                xpac_rollover.poll_loop(),
                recruitment_sweep.sweep_loop(),
                spell_audit.audit_loop(),
            )

        # Per-process: prewarms (this process serves traffic), the in-memory
        # cache sweep, the health probe (is_down() is read here) and the lag
        # sampler. Leader-only: everything that writes or posts.
        tasks: list[asyncio.Task] = [
            asyncio.create_task(prewarm_character_cache(), name="prewarm-character-cache"),
            asyncio.create_task(prewarm_server_stats(), name="prewarm-server-stats"),
            asyncio.create_task(prewarm_rankings_kills(), name="prewarm-rankings-kills"),
            asyncio.create_task(prewarm_parses_list(), name="prewarm-parses-list"),
            asyncio.create_task(_cache_sweep_loop(), name="cache-sweep-loop"),
            asyncio.create_task(census_health.poll_loop(), name="census-health-poll"),
            asyncio.create_task(_event_loop_lag_loop(), name="event-loop-lag"),
            asyncio.create_task(_leader_singletons(), name="leader-singletons"),
        ]

        try:
            yield
        finally:
            # ---- shutdown ----
            for task in tasks:
                task.cancel()
            # Collect cancellation acknowledgements; swallow CancelledError
            # because that's exactly what we asked for.
            await asyncio.gather(*tasks, return_exceptions=True)
            from backend.server.core import leader

            await asyncio.to_thread(leader.release)
            # Close the shared aiohttp session(s) so the process exits
            # without aiohttp's "Unclosed client session" warning.
            await census_lifecycle.aclose_all()
            await pg.close_pools()

    async def _cache_sweep_loop() -> None:
        """Periodically evict max_age-expired entries from all caches.

        CancelledError propagates out of asyncio.sleep — letting it bubble
        gives the lifespan cleanup deterministic shutdown. No try/except
        around the sleep.
        """
        from backend.server.api.parses.list import sweep_parses_list_caches  # noqa: PLC0415 — as lifespan imports it

        while True:
            await asyncio.sleep(CACHE_SWEEP_INTERVAL_S)
            for cache in (character_cache, guild_cache, claim_cache, aa_cache):
                cache.sweep()
            sweep_parses_list_caches()
            mark_loop_ok("cache_sweep")

    async def _parse_cleanup_loop() -> None:
        """Periodically run the parses retention sweep (delete aged trash;
        collapse aged boss mirror-groups to their primary). Runs once shortly
        after startup, then every PARSE_CLEANUP_INTERVAL_S. The sweep is sync
        Postgres work, so it runs in a worker thread to keep the loop responsive;
        CancelledError from asyncio.sleep bubbles for clean shutdown.
        """
        from backend.server.parses import cleanup as parse_cleanup

        while True:
            try:
                result = await asyncio.to_thread(parse_cleanup.run_parse_cleanup)
                if result["trash_deleted"] or result["dup_uploads_deleted"]:
                    _log.info("[retention] parses %s", result)
            except Exception:
                _log.exception("[retention] parse sweep failed")
            try:
                swept = await asyncio.to_thread(parse_cleanup.run_tombstone_sweeps)
                # progression_image_bytes is a size, logged with the counts
                # but not a reason to log on its own.
                if any(v for k, v in swept.items() if k != "progression_image_bytes"):
                    _log.info("[retention] tombstones %s", swept)
            except Exception:
                _log.exception("[retention] tombstone sweep failed")
            try:
                # Voice-attendance rows hold Discord ids of everyone in the
                # raid voice channel; the privacy policy promises 90 days.
                from backend.server.db.attendance import store as attendance_store

                pruned = await attendance_store.prune_voice_observations(
                    older_than_days=VOICE_OBSERVATION_RETENTION_DAYS
                )
                if pruned:
                    _log.info("[retention] voice observations pruned=%d", pruned)
            except Exception:
                _log.exception("[retention] voice-observation sweep failed")
            mark_loop_ok("parse_cleanup")
            await asyncio.sleep(PARSE_CLEANUP_INTERVAL_S)

    async def _event_loop_lag_loop() -> None:
        """Every 5 s schedule a 0-delay callback and record how late it fires:
        the direct signal for a blocked event loop (sync work on the loop
        thread). CancelledError bubbles out of the await for clean shutdown."""
        loop = asyncio.get_running_loop()
        while True:
            fired: asyncio.Future[float] = loop.create_future()
            scheduled = loop.time()
            loop.call_later(0, lambda f=fired: f.done() or f.set_result(loop.time()))
            lag = max(0.0, await fired - scheduled)
            EVENT_LOOP_LAG.set(lag)
            EVENT_LOOP_LAG_HIST.observe(lag)
            mark_loop_ok("event_loop_lag")
            await asyncio.sleep(EVENT_LOOP_LAG_INTERVAL_S)

    app = FastAPI(
        lifespan=lifespan,
        title="EQ2 Lexicon",
        version="0.1.0",
        docs_url="/api/docs" if _SHOW_DOCS else None,
        redoc_url="/api/redoc" if _SHOW_DOCS else None,
        openapi_url="/api/openapi.json" if _SHOW_DOCS else None,
    )

    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_handler)  # type: ignore[arg-type]
    # Surface X-Request-ID in 4xx/5xx JSON so users can quote it back to support.
    # Register for BOTH FastAPI's HTTPException and Starlette's parent
    # HTTPException. Unmatched-route 404s raise the Starlette parent directly;
    # only registering for the FastAPI subclass fails to catch them.
    from starlette.exceptions import HTTPException as StarletteHTTPException

    app.add_exception_handler(HTTPException, _http_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(StarletteHTTPException, _http_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, _validation_exception_handler)  # type: ignore[arg-type]

    # Outermost: security headers on every response
    app.add_middleware(_SecurityHeadersMiddleware)

    # Metrics middleware (added last = outermost after security headers)
    app.add_middleware(_MetricsMiddleware)

    # Sessions must be added before CORS so the cookie is available everywhere.
    # same_site="lax" is required for the Discord OAuth callback to receive the
    # session cookie (strict would block the cookie on the redirect from
    # discord.com → /api/auth/callback, breaking CSRF state validation).
    # Lax still blocks cross-site POST/DELETE (the CSRF vector we care about).
    #
    # SessionAccessMiddleware is added BEFORE SessionMiddleware so it runs
    # inside it (Starlette runs add_middleware calls in reverse): it needs the
    # decoded session to check access_status / the revocation epoch.
    from backend.server.core.session_access import SessionAccessMiddleware

    app.add_middleware(SessionAccessMiddleware)
    app.add_middleware(
        SessionMiddleware,
        secret_key=session_secret or _SESSION_SECRET,
        https_only=_HTTPS_ONLY,
        same_site="lax",
        domain=_SESSION_COOKIE_DOMAIN,
        max_age=14 * 24 * 3600,  # the privacy page promises "up to 14 days"
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=_CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.add_middleware(ServerContextMiddleware)

    # RequestContextMiddleware: mints the request_id, echoes X-Request-ID on
    # responses. Added after Session/ServerContext, so (reverse execution
    # order) it runs OUTSIDE both and the request_id exists before they log.
    # The session is not decoded at this layer — SessionAccessMiddleware
    # stamps user_id once it has validated the session.
    from backend.server.core.request_context_middleware import RequestContextMiddleware

    app.add_middleware(RequestContextMiddleware)

    # Innermost body-touching layer: transparently gunzip request bodies
    # (Content-Encoding: gzip) before FastAPI parsing / the ingest HMAC check
    # read them. Plain requests pass through untouched.
    from backend.server.core.gzip_request import BodySizeLimitMiddleware, GzipRequestMiddleware

    app.add_middleware(GzipRequestMiddleware)

    # Outermost of the body-touching layers (added last → runs first), so it
    # caps the raw incoming body BEFORE gzip inflation or FastAPI parsing can
    # buffer it. Stops the unbounded-plain-POST memory DoS.
    app.add_middleware(BodySizeLimitMiddleware)

    # Very outermost (added last of all): an unhandled exception becomes ONE
    # log line + a JSON 500 here, and is NOT re-raised — so uvicorn never
    # dumps the 250-line ExceptionGroup traceback the BaseHTTPMiddleware
    # stack produces. Full traceback once per (path, exception) per 5 min.
    from backend.server.core.unhandled_errors import UnhandledErrorMiddleware

    app.add_middleware(UnhandledErrorMiddleware)

    # API routers — one entry per router, registered at /api prefix
    _ROUTERS = [
        health_router,
        auth_router,
        auth_tokens_router,
        character_router,
        item_router,
        claim_router,
        admin_router,
        guild_router,
        guild_officer_router,
        guild_recruitment_router,
        guild_settings_router,
        item_watch_router,
        raid_planning_router,
        aa_plans_router,
        raid_schedule_router,
        favorites_router,
        downloads_router,
        export_router,
        progression_router,
        attendance_router,
        characters_router,
        aa_router,
        notifications_router,
        recipes_router,
        refresh_router,
        parses_router,
        rankings_router,
        raid_progression_router,
        classes_router,
        zones_router,
        zones_admin_router,
        raid_strategies_router,
        act_triggers_router,
        role_requests_router,
        census_router,
        server_router,
        stats_router,
        supporters_router,
    ]
    for _r in _ROUTERS:
        app.include_router(_r, prefix="/api")

    # ── /metrics — Prometheus text format ───────────────────────────────────
    # Runs synchronously (FastAPI auto-offloads sync def to a thread pool)
    # so the DB collector's Postgres queries don't block the event loop.
    _metrics_token_env = os.getenv("METRICS_TOKEN", "")

    @app.get("/metrics", include_in_schema=False, tags=["observability"])
    def metrics_endpoint(
        request: Request,
        authorization: str | None = None,
    ) -> Response:
        auth_header = request.headers.get("authorization")
        if not check_metrics_auth(auth_header):
            return Response(
                content="401 Unauthorized — supply Bearer token",
                status_code=401,
                media_type="text/plain",
            )
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    # Static data directories (icons, assets) — data-driven mount table
    _STATIC_MOUNTS: list[tuple[str, Path]] = [
        ("/icons", _ICONS_DIR),
        ("/aa-assets", _AA_ASSETS_DIR),
        ("/spell-icons", _SPELL_ICONS_DIR),
        ("/class-icons", _CLASS_ICONS_DIR),
    ]
    for _mount_path, _dir_path in _STATIC_MOUNTS:
        if _dir_path.exists():
            app.mount(_mount_path, StaticFiles(directory=_dir_path), name=_mount_path.lstrip("/"))

    # Serve the React build in production. If the path doesn't exist, log loud:
    # without the SPA mount + catch-all every non-API URL 404s silently.
    if not _FRONTEND_DIST.exists():
        _log.error(
            "[startup] FRONTEND DIST NOT FOUND at %s — SPA + catch-all routes are NOT mounted, "
            "every non-API URL will 404. This is almost always a path bug after a reorg.",
            _FRONTEND_DIST,
        )
    else:
        app.mount(
            "/assets",
            _HashedAssetsStaticFiles(directory=_FRONTEND_DIST / "assets"),
            name="assets",
        )

        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa(full_path: str) -> Response:
            """Catch-all: serve real files from the build root if they exist
            (favicon.svg, favicon.ico, robots.txt, og-image.png, etc.) and fall
            back to index.html so React Router can handle in-app navigation.

            Cache-Control: no-cache, must-revalidate on everything served here.
            Hashed chunks live under /assets and are handled by the
            _HashedAssetsStaticFiles mount above (cache-forever via the hash).
            Index.html and root-level non-hashed files MUST re-validate so a
            deploy's new chunk hash references are picked up — otherwise the
            browser's cached index.html points at chunks that no longer exist
            and the SPA breaks until hard-refresh."""
            # Don't swallow unmatched /api/* paths — let FastAPI return a real
            # 404 JSON response so typos surface as errors instead of HTML.
            if full_path == "api" or full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="Not Found")
            target: Path = _FRONTEND_DIST / "index.html"
            if full_path:
                candidate = _FRONTEND_DIST / full_path
                # Resolve to defeat path-traversal (../../etc/passwd) and ensure
                # the resolved path stays within _FRONTEND_DIST.
                try:
                    resolved = candidate.resolve()
                    resolved.relative_to(_FRONTEND_DIST.resolve())
                except (ValueError, OSError):
                    resolved = None
                if resolved is not None and resolved.is_file():
                    target = resolved
            # SPA fallback for a deep link (non-root, not a real file): serve the
            # compact-embed HTML so Discord shows the small logo instead of the
            # hero. Root ("") and real static files keep their normal response.
            if target == _FRONTEND_DIST / "index.html" and full_path:
                small = _small_embed_html(target)
                if small is not None:
                    return HTMLResponse(
                        small,
                        headers={"Cache-Control": "no-cache, must-revalidate"},
                    )
            return FileResponse(
                target,
                headers={"Cache-Control": "no-cache, must-revalidate"},
            )

    return app


app = create_app()
