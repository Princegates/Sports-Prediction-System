import asyncio
import contextlib
import datetime as dt
import logging
import threading
import time

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from app.timeutil import utcnow
from app import request_context
from app.api import rate_limit
from app.api.deps import require_active_access, require_not_paused
from app.api.routes_access import router as access_router
from app.api.routes_admin import router as admin_router
from app.api.routes_winning_slips import router as winning_slips_router
from app.api.routes_auth import router as auth_router
from app.api.routes_banner import admin_router as banner_admin_router, router as banner_router
from app.api.routes_explain import router as explain_router
from app.api.routes_hubtel_certification import router as hubtel_certification_router
from app.api.routes_betcodes import router as betcodes_router
from app.api.routes_chat import router as chat_router
from app.api.routes_matches import router as matches_router
from app.api.routes_payments import admin_router as payments_admin_router, router as payments_router
from app.api.routes_predictions import router as predictions_router
from app.api.routes_public import router as public_router
from app.api.routes_settings import router as settings_router
from app.api.routes_teams import router as teams_router
from app.config import get_settings
from app import admin_alerts, github_dispatch, scheduler_lease, slip_announcements, telegram_channel
from app.payments import service as payment_service
from app.access_reminders import send_expiry_reminders
from app.data.api_football_ingest import LIVE_WINDOW_BEFORE_KICKOFF, run_live_sync_from_settings
from app.data.providers.api_football import ApiFootballError, QuotaExceeded
from app.data.squad_ingest import run_lineup_check_from_settings
from app.db.migrate import init_db
from app.db.models import Match
from app.db.session import SessionLocal, engine
from app.prediction_service import build_prediction_for_match
from app.random_picks import generate_cadence
from app.risk_picks import CADENCES as RISK_PICK_CADENCES, generate as generate_risk_picks

logger = logging.getLogger(__name__)

# GitHub Actions' every-5-minute cron for sync-live-matches.yml is
# best-effort in name only: in production this project saw it actually fire
# every 1-5 *hours*, not every 5 minutes -- high-frequency schedule
# triggers are heavily throttled on GitHub's infrastructure, which is a
# platform limit, not something the workflow's own retry logic can fix. A
# web process that is already running continuously can just do this
# itself, so live scores no longer depend on GitHub's scheduler at all;
# the workflow stays only as a manual (workflow_dispatch) fallback.
#
# 60s, not 300s: one poll is one API-Football request regardless of how
# many matches are live (see run_live_sync_from_settings), and the
# provider's own budget tracking (app.data.providers.api_football.Quota)
# already backs this off gracefully -- raising QuotaExceeded before a
# request that would overspend, caught just below -- rather than erroring
# out, so there's no real downside to polling as often as the frontend's
# own refresh cadence (Live.tsx's REFRESH_MS) can actually show. A free-tier
# key (100 requests/day) would burn through its whole daily budget in
# under two hours at this cadence -- lower this back down, or lower
# API_FOOTBALL_DAILY_BUDGET/PER_MINUTE to match, if not on a paid plan.
LIVE_SYNC_INTERVAL_SECONDS = 60.0


# A quiet stretch (no tracked match near kickoff) sleeps until shortly
# before the next one instead of waking every five minutes -- each wake is a
# database query, and on a free Postgres that scales to zero, a query every
# five minutes means it never gets to. Capped at an hour so fixtures
# imported in the meantime are noticed.
IDLE_RECHECK_MAX_SECONDS = 3600.0
# A loop's lease is held in two steps: LEASE_TTL covers a run (longer than
# any run takes), and once the run says how long it will sleep the lease is
# extended to exactly that sleep plus LEASE_MARGIN. So if the holder dies,
# another process takes over a couple of minutes after the holder's next run
# was due -- not an idle hour later. A clean shutdown releases it at once
# (see lifespan); this only matters if a process dies.
LEASE_TTL = dt.timedelta(minutes=30)
LEASE_MARGIN = dt.timedelta(minutes=2)
# A process that finds another holding the lease checks back this often, so
# after a deploy the new instance takes over within minutes of the old one
# stopping.
LEASE_RETRY_SECONDS = 300.0


def _seconds_until_next_kickoff_window(db, lead: dt.timedelta, floor: float) -> float:
    now = utcnow()
    next_kickoff = db.execute(
        select(func.min(Match.date)).where(Match.status == "SCHEDULED", Match.date > now)
    ).scalar_one_or_none()
    if next_kickoff is None:
        return IDLE_RECHECK_MAX_SECONDS
    wait = (next_kickoff - lead - now).total_seconds()
    return min(max(wait, floor), IDLE_RECHECK_MAX_SECONDS)


def _run_live_sync_once() -> float:
    """One poll; returns how long to sleep before the next."""

    db = SessionLocal()
    try:
        report = run_live_sync_from_settings(db)
        if report is not None and report.halftimes_filled:
            logger.info("Live sync: filled in %d half-time score(s) a settled pick was waiting on", report.halftimes_filled)
        if report is None or report.idle:
            return _seconds_until_next_kickoff_window(db, LIVE_WINDOW_BEFORE_KICKOFF, LIVE_SYNC_INTERVAL_SECONDS)
    except (ApiFootballError, QuotaExceeded) as exc:
        logger.warning("Live match sync skipped: %s", exc)
        return LIVE_SYNC_INTERVAL_SECONDS
    finally:
        db.close()

    if report.updated or report.finished or report.stuck_checked:
        logger.info(
            "Live sync: %d fixture(s) seen, %d updated, %d finished (%d stuck-LIVE checked, %d resolved)",
            report.considered, report.updated, report.finished,
            report.stuck_checked, report.stuck_resolved,
        )
    return LIVE_SYNC_INTERVAL_SECONDS


# Official lineups land roughly 60-75 minutes before kickoff, never earlier
# and never revised after -- the daily prediction batch runs hours or days
# before that, so it can only ever know about injuries/suspensions reported
# ahead of time (see app.features.squad_strength), not a last-minute
# tactical rest. Same 5-minute cadence as the live-score poll above: a
# lineup can't change faster than that, so there's nothing to gain from
# checking more often, and this shares that loop's own request budget.
LINEUP_CHECK_INTERVAL_SECONDS = 300.0
LINEUP_CHECK_WINDOW_MINUTES = 90


def _run_lineup_check_once() -> float:
    """One lineup check; returns how long to sleep before the next."""

    db = SessionLocal()
    try:
        run = run_lineup_check_from_settings(db, window_minutes=LINEUP_CHECK_WINDOW_MINUTES)
        if run is None or not run.considered:
            return _seconds_until_next_kickoff_window(
                db, dt.timedelta(minutes=LINEUP_CHECK_WINDOW_MINUTES), LINEUP_CHECK_INTERVAL_SECONDS
            )
        for match_id in run.newly_confirmed:
            match = db.get(Match, match_id)
            if match is None:
                continue
            try:
                # A new Prediction snapshot, not an edit to the existing one
                # -- the same history every other re-generation already
                # produces (see /api/matches/{id}/prediction-history), so a
                # pre-lineup prediction a user already saw stays on the
                # record rather than silently changing under them.
                build_prediction_for_match(db, match)
            except Exception:  # noqa: BLE001 -- one match's failure must not strand the rest, nor get silently retried forever
                # import_lineup already marked this match's lineup as
                # fetched, so a bare `continue` here would mean this match
                # never gets another chance at regeneration once the next
                # poll sees already_had_lineup and skips re-fetching --
                # logged loudly rather than silently dropped for exactly
                # that reason.
                logger.exception("Could not regenerate prediction for match %d after lineup confirmation", match_id)
    except (ApiFootballError, QuotaExceeded) as exc:
        logger.warning("Lineup check skipped: %s", exc)
        return LINEUP_CHECK_INTERVAL_SECONDS
    finally:
        db.close()

    if run.newly_confirmed:
        logger.info(
            "Lineup check: %d match(es) considered, %d prediction(s) regenerated on confirmed lineup",
            run.considered, len(run.newly_confirmed),
        )
    return LINEUP_CHECK_INTERVAL_SECONDS


# "Random Daily Picks" means reshuffled daily, but GitHub Actions' scheduled
# refresh-predictions.yml (06:00 UTC) has been landing 6-8 hours late every
# single day in production -- a platform-level scheduling limit, the same
# one LIVE_SYNC_INTERVAL_SECONDS's own comment already describes for a
# 5-minute cron, not a bug in the draw itself. Unlike the live-score/lineup
# loops above, this draw makes no external HTTP call -- only predictions
# already in the database -- which is what makes running it here, decoupled
# from GitHub's scheduler entirely, cheap enough to do at all. The weekly
# cadence stays tied to the weekly retrain (new models, once a week) rather
# than joining this loop.
RANDOM_PICKS_INTERVAL_SECONDS = 6 * 3600.0


def _run_random_daily_picks_once() -> float:
    db = SessionLocal()
    try:
        for line in generate_cadence(db, "daily"):
            logger.info("Random daily picks: %s", line)
        db.commit()
    finally:
        db.close()
    return RANDOM_PICKS_INTERVAL_SECONDS


# The Low / Medium / High risk slips, daily and weekly (app.risk_picks), run
# here for the same reason as the random daily picks above: they need only
# predictions already in the database, and GitHub's scheduler can't be relied
# on for a daily -- let alone a weekly, which went a whole week without
# publishing -- cadence. Hourly because a slip is replaced once its first
# match is about to kick off (a pending pick drops off the AI Picks page the
# moment any one of its matches finishes), so the check has to come around
# well inside a match's length. Each run is a few cheap queries unless a slip
# is actually due.
RISK_PICKS_INTERVAL_SECONDS = 3600.0


def _run_risk_picks_once() -> float:
    db = SessionLocal()
    try:
        for cadence in RISK_PICK_CADENCES:
            for line in generate_risk_picks(db, cadence):
                logger.info("Risk picks (%s): %s", cadence, line)
        db.commit()
    finally:
        db.close()
    return RISK_PICKS_INTERVAL_SECONDS


# Starts the GitHub refresh workflow on time (app.github_dispatch), because
# GitHub's own cron starts hours late. Every five minutes: each pass is one or
# two cheap database reads unless a slot is actually due, and a slot is only
# ever started once.
GITHUB_DISPATCH_INTERVAL_SECONDS = 300.0


def _run_github_dispatch_once() -> float:
    db = SessionLocal()
    try:
        for line in github_dispatch.check_and_dispatch(db):
            logger.info("Automatic refresh: %s", line)
    finally:
        db.close()
    return GITHUB_DISPATCH_INTERVAL_SECONDS


# Settles payments whose Hubtel callback never arrived (app.payments.service.
# sweep_pending). Hubtel expects the merchant to run a status check when no
# callback comes; without this a lost callback left a paid customer without
# access until they or an admin noticed. Every two minutes; each pass is one
# cheap query unless a payment is actually waiting.
PAYMENT_SWEEP_INTERVAL_SECONDS = 120.0


def _run_payment_sweep_once() -> float:
    db = SessionLocal()
    try:
        for line in payment_service.sweep_pending(db):
            logger.info("Payment sweep: %s", line)
        try:
            admin_alerts.send_alerts(db)
        except Exception:  # noqa: BLE001 -- an alert failing must not stop the sweep
            db.rollback()
            logger.warning("Admin alert check failed", exc_info=True)
    finally:
        db.close()
    return PAYMENT_SWEEP_INTERVAL_SECONDS


ACCESS_REMINDER_INTERVAL_SECONDS = 3600.0


def _run_access_reminders_once() -> float:
    db = SessionLocal()
    try:
        sent = send_expiry_reminders(db)
    finally:
        db.close()
    if sent:
        logger.info("Access reminders: %d sent", sent)
    return ACCESS_REMINDER_INTERVAL_SECONDS


def _run_slip_announcements_once() -> float:
    db = SessionLocal()
    try:
        slip_announcements.send_due(db)
    finally:
        db.close()
    return slip_announcements.SEND_INTERVAL_SECONDS


def _run_telegram_channel_once() -> float:
    db = SessionLocal()
    try:
        return telegram_channel.run_safely(db)
    finally:
        db.close()


def _run_if_lease_held(name: str, run_once, ttl: dt.timedelta) -> float:
    db = SessionLocal()
    try:
        held = scheduler_lease.acquire(db, name, ttl)
    finally:
        db.close()
    if not held:
        return LEASE_RETRY_SECONDS
    delay = run_once()
    db = SessionLocal()
    try:
        scheduler_lease.acquire(db, name, dt.timedelta(seconds=delay) + LEASE_MARGIN)
    except Exception:  # noqa: BLE001 -- the run lease still stands; next run renews
        logger.warning("Could not extend the %s lease", name, exc_info=True)
    finally:
        db.close()
    return delay


async def _scheduled_loop(name: str, run_once, ttl: dt.timedelta, error_delay: float) -> None:
    """Runs ``run_once`` forever, off the event loop (synchronous DB + HTTP
    work must never block requests being served concurrently), only while
    this process holds the loop's lease, sleeping however long each run
    asks for."""

    while True:
        try:
            delay = await asyncio.to_thread(_run_if_lease_held, name, run_once, ttl)
        except Exception:  # noqa: BLE001 -- one bad run must not kill the loop
            logger.exception("Background loop %s hit an unexpected error", name)
            delay = error_delay
        await asyncio.sleep(delay)


_LOOPS = (
    ("live_sync", _run_live_sync_once, LEASE_TTL, LIVE_SYNC_INTERVAL_SECONDS),
    ("lineup_check", _run_lineup_check_once, LEASE_TTL, LINEUP_CHECK_INTERVAL_SECONDS),
    (
        "random_daily_picks",
        _run_random_daily_picks_once,
        LEASE_TTL,
        RANDOM_PICKS_INTERVAL_SECONDS,
    ),
    (
        "risk_picks",
        _run_risk_picks_once,
        LEASE_TTL,
        RISK_PICKS_INTERVAL_SECONDS,
    ),
    ("access_reminders", _run_access_reminders_once, LEASE_TTL, ACCESS_REMINDER_INTERVAL_SECONDS),
    ("slip_announcements", _run_slip_announcements_once, LEASE_TTL, slip_announcements.SEND_INTERVAL_SECONDS),
    ("telegram_channel", _run_telegram_channel_once, LEASE_TTL, telegram_channel.RUN_INTERVAL_SECONDS),
    ("github_dispatch", _run_github_dispatch_once, LEASE_TTL, GITHUB_DISPATCH_INTERVAL_SECONDS),
    ("payment_sweep", _run_payment_sweep_once, LEASE_TTL, PAYMENT_SWEEP_INTERVAL_SECONDS),
)


def _release_leases() -> None:
    db = SessionLocal()
    try:
        scheduler_lease.release_all(db)
    except Exception:  # noqa: BLE001 -- shutting down regardless
        logger.warning("Could not release scheduler leases on shutdown", exc_info=True)
    finally:
        db.close()

# Schema state, reported by /api/health.
_DB_LOCK = threading.Lock()
_DB_STATE: dict = {"ready": False, "error": None, "last_attempt": 0.0}
_RETRY_INTERVAL_SECONDS = 30.0


def _try_init_database(attempts: int = 3, base_delay: float = 2.0) -> bool:
    """Create and migrate the schema, tolerating a database that is asleep.

    This used to be a bare ``init_db(engine)`` at import time, which meant any
    database hiccup killed the process before it served a single request. A
    free-tier Postgres that scales to zero produces exactly those hiccups, and
    a host then reports "Failed service" with the actual reason buried in a
    log you have to go find.

    A web process that cannot reach its database should start anyway, say so
    on ``/api/health``, and recover on its own when the database comes back.
    That is diagnosable from outside. A container that exits is not.
    """

    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            init_db(engine)
        except Exception as exc:  # noqa: BLE001 -- any driver error must not kill the process
            last_error = exc
            if attempt < attempts:
                time.sleep(base_delay * attempt)
            continue

        with _DB_LOCK:
            _DB_STATE.update(ready=True, error=None, last_attempt=time.monotonic())
        logger.info("Database schema ready.")
        return True

    with _DB_LOCK:
        _DB_STATE.update(
            ready=False,
            error=f"{type(last_error).__name__}: {last_error}",
            last_attempt=time.monotonic(),
        )
    logger.error(
        "Database unreachable after %d attempts -- the API is running but every data "
        "endpoint will fail until it recovers. Last error: %s",
        attempts,
        last_error,
    )
    return False


settings = get_settings()

if settings.secret_key_is_default:
    # Session tokens are HMAC-signed with this value. Anyone who knows it can
    # mint a token for any user id, including a superadmin -- and the default
    # is published in this repository. A real database means a real
    # deployment, so refuse outright there rather than serve forgeable
    # sessions; a failed boot keeps the host on its last good release.
    # Local SQLite (dev, tests, docker-compose) only gets the warning.
    if not settings.normalized_database_url.startswith("sqlite"):
        raise RuntimeError(
            "SECRET_KEY is the published development default. Refusing to start against a real database: "
            "anyone who has read this repository could forge a session for any account. Set SECRET_KEY "
            "and redeploy."
        )
    logger.warning(
        "SECRET_KEY is the published development default -- session tokens can be forged by anyone "
        "who has read this repository. Set SECRET_KEY in .env before exposing this API to a network."
    )

_try_init_database()


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    tasks = [asyncio.create_task(_scheduled_loop(*loop)) for loop in _LOOPS]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        # Lets a replacement instance take over the loops right away instead
        # of waiting out LEASE_TTL.
        await asyncio.to_thread(_release_leases)


app = FastAPI(
    title="AI Football Prediction & Analytics System",
    description=(
        "Ensemble (Elo + Poisson + Gradient Boosting) football prediction API with a "
        "Global Most-Likely Outcome engine. All predictions include confidence, "
        "data-quality and model-agreement scores -- probabilities are never presented "
        "as guarantees."
    ),
    version="0.2.0",
    lifespan=lifespan,
    # Off in production -- see Settings.api_docs_enabled.
    docs_url="/docs" if settings.docs_enabled else None,
    redoc_url="/redoc" if settings.docs_enabled else None,
    openapi_url="/openapi.json" if settings.docs_enabled else None,
)

# Registered before CORSMiddleware so it ends up the *innermost* layer --
# Starlette builds its middleware stack in reverse registration order, and a
# short-circuited response (the 429 below) only picks up headers from layers
# outside it. CORS needs to wrap this, not the other way round, or a
# throttled browser request would show as a CORS failure instead of the
# actual 429 + Retry-After.
@app.middleware("http")
async def _remember_client_ip(request: Request, call_next):
    """Makes the caller's address available to the audit log for this request."""

    request_context.set_client_ip(rate_limit.client_ip(request))
    return await call_next(request)


@app.middleware("http")
async def _global_rate_limit(request: Request, call_next):
    """Blanket per-IP throttle -- see Settings.global_rate_limit_requests.

    Separate from the credential-specific limits in app/api/rate_limit.py's
    own callers (login, register, chat, ...), which remain keyed on identity
    first. This one exists because nothing previously stopped a single
    client from hammering any endpoint at all, not just those.
    """

    if request.url.path != "/api/health":
        try:
            rate_limit.enforce(
                request, "global", settings.global_rate_limit_requests, settings.global_rate_limit_window_seconds
            )
        except HTTPException as exc:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)
    return await call_next(request)


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_methods=["*"],
    allow_headers=["*"],
)


PUBLIC_CACHE_CONTROL = "public, max-age=300, stale-while-revalidate=600"


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    """Headers a browser honors on every response, API or not.

    No Content-Security-Policy here -- CSP is about what a *page* is allowed
    to load, and the one HTML this service ever serves to a browser directly
    is /docs (Swagger UI), which loads its own JS/CSS from a CDN; a strict
    default-src would break it for no real benefit, since the actual
    frontend is a separate static site that sets its own CSP (see
    frontend/public/_headers). X-Frame-Options and nosniff carry no such
    tradeoff -- they're free, and they still protect /docs and this API's
    own JSON error pages from being framed or MIME-sniffed into something
    they're not.
    """

    response = await call_next(request)
    # Public landing-page data is the same for every visitor and changes on
    # the scale of minutes; letting browsers (and any CDN in front) reuse it
    # spares a free-tier backend a burst of identical requests per visitor.
    if (
        request.method == "GET"
        and request.url.path.startswith("/api/public/")
        and response.status_code == 200
        and "cache-control" not in response.headers
    ):
        response.headers["Cache-Control"] = PUBLIC_CACHE_CONTROL
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    # A proxy terminates TLS in front of this process, so every request a
    # browser actually makes is HTTPS even though uvicorn itself sees HTTP --
    # safe to tell the browser to enforce that for a year regardless.
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


# /api/auth/* (register/login/status) and /api/public/* (landing-page figures)
# are intentionally open. /api/access/* needs only a logged-in account (an
# expired user must still be able to redeem a new code). Teams, matches and
# chat -- full match detail, live tracking, team history -- require a live
# access grant. predictions_router is mounted with only the login
# requirement: most of its routes add `require_active_access` themselves
# (see routes_predictions.py), but /free-picks deliberately doesn't, so a
# logged-in account with no code yet still gets a genuine, if small, taste
# of the model instead of a wall of 403s.
app.include_router(auth_router)
app.include_router(public_router)
app.include_router(admin_router)
app.include_router(winning_slips_router)
app.include_router(banner_router)
app.include_router(explain_router)
app.include_router(hubtel_certification_router)
app.include_router(banner_admin_router)
app.include_router(settings_router)
app.include_router(access_router)
app.include_router(payments_router)
app.include_router(payments_admin_router)
app.include_router(chat_router, dependencies=[Depends(require_active_access)])
app.include_router(teams_router, dependencies=[Depends(require_active_access)])
app.include_router(matches_router, dependencies=[Depends(require_active_access)])
app.include_router(betcodes_router)
app.include_router(predictions_router, dependencies=[Depends(require_not_paused)])


@app.exception_handler(SQLAlchemyError)
def database_unavailable(request: Request, exc: SQLAlchemyError) -> JSONResponse:
    """Turn a database outage into an honest 503 instead of a bare 500.

    Two reasons, and the second is the one that costs hours.

    An unhandled exception is caught above the CORS middleware, so the 500 it
    produces carries no ``Access-Control-Allow-Origin`` header. The browser
    then reports a *CORS* failure -- and you go and check your origins, and
    your origins are fine, because the database was the problem all along.
    Returning a response from here instead sends it back out through the CORS
    middleware, so the error the browser shows is the error that happened.

    And 503 is simply true where 500 is not: the service is fine, its
    dependency is not, and the difference tells you where to look.
    """

    logger.error("Database error serving %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(
        status_code=503,
        content={
            "detail": "The database is unavailable. This is usually a sleeping or "
                      "over-quota database rather than a fault in the API -- check "
                      "/api/health, which reports the connection state.",
        },
    )


@app.get("/")
def root() -> dict:
    """A signpost at the base URL.

    Without this, anyone opening the service's root -- which is exactly what
    you do after a deploy, to check it worked -- gets FastAPI's bare
    ``{"detail":"Not Found"}``. That reads as a broken deployment when the
    API is in fact running perfectly, just with no route mounted at ``/``.
    Pointing at the docs and the health check costs nothing and answers the
    question the visitor actually had.
    """

    return {
        "service": "AI Football Prediction & Analytics System",
        "status": "ok",
        "version": app.version,
        "docs": "/docs" if settings.docs_enabled else None,
        "health": "/api/health",
        "public_data": ["/api/public/stats", "/api/public/accuracy", "/api/public/fixtures"],
        "note": (
            "Predictions, teams and matches require a logged-in account with a live access "
            "code redemption. This is the API only -- the web app is deployed separately."
        ),
    }


@app.get("/api/health")
def health() -> dict:
    """Liveness, plus whether the database is actually reachable.

    ``status`` answers "is this process up", which is what a host's health
    check needs -- reporting unhealthy because the database is asleep would
    have the host kill a process that is about to recover. ``database``
    answers the separate question of whether it can serve data, which is the
    one you want when the site looks empty.

    The error text stays in the logs. A connection error can carry the
    database host, and this endpoint is public.
    """

    with _DB_LOCK:
        ready = _DB_STATE["ready"]
        stale = time.monotonic() - _DB_STATE["last_attempt"] > _RETRY_INTERVAL_SECONDS

    if not ready and stale:
        # Self-heal: once the database wakes, the schema gets created without
        # anyone having to redeploy.
        ready = _try_init_database(attempts=1)

    return {"status": "ok", "database": "ready" if ready else "unavailable"}
