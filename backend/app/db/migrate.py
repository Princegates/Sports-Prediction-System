"""Tiny idempotent schema patcher for columns added after a table already
exists on disk. ``Base.metadata.create_all`` only creates missing tables --
it never alters an existing one -- so a from-scratch clone still gets the
new columns from the model definitions above, while a database created
before those columns existed needs this to catch up.
"""

from __future__ import annotations

import logging

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from app.timeutil import utcnow

logger = logging.getLogger(__name__)


# Columns added to existing tables after they were first created, as
# (table, column, type). ALTER TABLE ... ADD COLUMN with these types is
# accepted by both SQLite and Postgres, which is all this needs to cover.
_ADDED_COLUMNS: list[tuple[str, str, str]] = [
    ("users", "theme", "VARCHAR(16)"),
    # Lets a code be bound to someone who hasn't registered yet.
    ("access_codes", "assigned_email", "VARCHAR(255)"),
    ("users", "accent_profile", "VARCHAR(32)"),
    # Match statistics, backfilled from football-data.co.uk. Nullable, so
    # adding them to a populated table is safe and instant -- existing rows
    # simply have no stats until the enrichment script runs.
    ("matches", "referee", "VARCHAR(64)"),
    ("matches", "home_shots", "INTEGER"),
    ("matches", "away_shots", "INTEGER"),
    ("matches", "home_shots_on_target", "INTEGER"),
    ("matches", "away_shots_on_target", "INTEGER"),
    ("matches", "home_corners", "INTEGER"),
    ("matches", "away_corners", "INTEGER"),
    ("matches", "home_fouls", "INTEGER"),
    ("matches", "away_fouls", "INTEGER"),
    ("matches", "home_yellows", "INTEGER"),
    ("matches", "away_yellows", "INTEGER"),
    ("matches", "home_reds", "INTEGER"),
    ("matches", "away_reds", "INTEGER"),
    # API-Football's own fixture id -- odds capture matches against this,
    # not team names (the /odds response carries no team names at all).
    ("matches", "api_fixture_id", "INTEGER"),
    # Set only by the real live-board sync, each time it confirms a fixture
    # is still in play -- lets "genuinely live" be answered by recency
    # instead of a status column that can get stuck.
    # TIMESTAMP, not DATETIME -- Postgres has no DATETIME type at all, and a
    # missing type on ALTER TABLE fails the whole schema migration, which
    # takes every data endpoint down with it (see main.py's _try_init_database).
    ("matches", "live_synced_at", "TIMESTAMP"),
    # Structured (match_id, market, selection) refs for a best-picks-style
    # answer, so the UI can offer to price them for real via AI Generation.
    ("chat_messages", "picks", "JSON"),
    # True only when the optional LLM rewriter actually replaced this row's
    # content -- see app/assistant/llm.py.
    ("chat_messages", "rewritten", "BOOLEAN"),
    # True only when the optional LLM answered a message the grounded
    # pipeline couldn't match to anything -- see app/assistant/llm.py's
    # answer_general_question().
    ("chat_messages", "general_chat", "BOOLEAN"),
    # DEFAULT TRUE, unlike every column above -- every Admin Pick that
    # existed before this column did was a bookmaker-priced AI Generation
    # slip, never the new probability-only kind, so a backfilled NULL would
    # misclassify every one of them as unpriced. TRUE/FALSE is a valid
    # boolean-column default in both SQLite (3.23+) and Postgres.
    ("admin_picks", "priced", "BOOLEAN DEFAULT TRUE"),
    # A booking code the admin typed in by hand after generating it on a
    # real bookmaker's site -- see AdminPick's own docstring.
    ("admin_picks", "booking_code", "VARCHAR(64)"),
    ("admin_picks", "booking_code_bookmaker", "VARCHAR(64)"),
    # "system_weekly_<tier>" on a row scripts/generate_weekly_picks.py
    # created; null on everything an admin built by hand.
    ("admin_picks", "source", "VARCHAR(32)"),
    # Per-site booking codes -- see BookingSlip.site_codes.
    ("booking_slips", "site_codes", "JSON"),
    # Collected starting with the under-18 signup gate -- null for every
    # account that registered before it existed, see User.date_of_birth.
    ("users", "date_of_birth", "DATE"),
    # Referral program -- see User.referral_code / referred_by_user_id and
    # _backfill_referral_codes below (the bare ALTER TABLE here can't add
    # the unique index too; that comes after every row has a value).
    ("users", "referral_code", "VARCHAR(16)"),
    ("users", "referred_by_user_id", "INTEGER"),
    # Result tracking -- see app.pick_settlement. DEFAULT 'pending' (unlike
    # most columns above) so every pre-existing row reads the same as a
    # freshly created one rather than NULL, which settlement doesn't treat
    # as a valid state.
    ("admin_picks", "result", "VARCHAR(16) DEFAULT 'pending'"),
    ("admin_picks", "leg_results", "JSON"),
    ("admin_picks", "settled_at", "TIMESTAMP"),
    ("booking_slips", "result", "VARCHAR(16) DEFAULT 'pending'"),
    ("booking_slips", "leg_results", "JSON"),
    ("booking_slips", "settled_at", "TIMESTAMP"),
    ("featured_picks", "probability_at_pick", "FLOAT"),
    ("featured_picks", "result", "VARCHAR(16) DEFAULT 'pending'"),
    ("featured_picks", "settled_at", "TIMESTAMP"),
    # Opt-out for the weekly picks email -- DEFAULT TRUE so every
    # pre-existing account keeps getting it rather than silently going
    # quiet, same reasoning as admin_picks.priced above.
    ("users", "notify_weekly_picks", "BOOLEAN DEFAULT TRUE"),
    # Opt-out for the "come back" reminder (app.reengagement) -- DEFAULT TRUE, like notify_weekly_picks.
    ("users", "notify_reminders", "BOOLEAN DEFAULT TRUE"),
    # Which new winning slip a member has had the pop-up for / has opened (app.winning_slips.new_for).
    ("users", "winning_slip_popup_id", "INTEGER"),
    ("users", "winning_slip_seen_id", "INTEGER"),
    # An admin's explicit choice to include this settled pick in the public
    # track record -- DEFAULT FALSE, unlike notify_weekly_picks above: every
    # pre-existing settled pick starts unfeatured rather than instantly
    # populating the public record with picks no admin ever chose to show.
    # See AdminPick.featured_public / FeaturedPick.featured_public.
    ("admin_picks", "featured_public", "BOOLEAN DEFAULT FALSE"),
    ("featured_picks", "featured_public", "BOOLEAN DEFAULT FALSE"),
    # The one showcase combo shown on the public, unauthenticated Welcome
    # page -- see AdminPick.public_teaser.
    ("admin_picks", "public_teaser", "BOOLEAN DEFAULT FALSE"),
    # Account security and free-access gating -- see the matching User /
    # AccessCode columns. token_version DEFAULT 0 so every session token
    # issued before this column existed (which carries no version) still
    # matches and nobody is signed out by the deploy.
    ("users", "email_verified_at", "TIMESTAMP"),
    ("users", "token_version", "INTEGER DEFAULT 0"),
    ("users", "referral_rewarded_at", "TIMESTAMP"),
    ("users", "paused_until", "TIMESTAMP"),
    ("access_codes", "kind", "VARCHAR(16) DEFAULT 'issued'"),
    # Pre-kickoff commitment to the public track record -- null on every
    # existing row, which keeps picks featured after their result out of it.
    ("featured_picks", "featured_public_at", "TIMESTAMP"),
    ("admin_picks", "featured_public_at", "TIMESTAMP"),
    # Provider id per club -- see Team.api_football_team_id. Its index is
    # created in _index_team_provider_ids (ADD COLUMN can't add one).
    ("teams", "api_football_team_id", "INTEGER"),
    # Per-user override of the global ai_generation_daily_limit setting --
    # see User.daily_ai_generation_limit_override / app.ai_generation_quota.
    ("users", "daily_ai_generation_limit_override", "INTEGER"),
    # One trial per inbox -- see User.email_canonical; filled and indexed in
    # _backfill_email_canonical.
    ("users", "email_canonical", "VARCHAR(255)"),
    # Winning slips any member can share, held for review before they show
    # (see models.WinningSlip).
    ("winning_slips", "pending_review", "BOOLEAN DEFAULT FALSE"),
    ("winning_slips", "submitted_by_member", "BOOLEAN DEFAULT FALSE"),
    # Bought AI Generation extras -- see app.payments.products. DEFAULT 0 so
    # existing accounts start with none rather than NULL.
    ("users", "ai_generation_credits", "INTEGER DEFAULT 0"),
    ("users", "ai_unlimited_until", "TIMESTAMP"),
    # payments shipped before it could sell anything but access.
    ("payments", "product", "VARCHAR(32) DEFAULT 'access'"),
    # Caller address on each audit-log entry.
    ("audit_log", "ip", "VARCHAR(64)"),
]


def ensure_schema(engine: Engine) -> None:
    """Add columns that model definitions gained after a table already
    existed on disk.

    ``Base.metadata.create_all`` creates missing tables but never alters an
    existing one, so a database created before a column was added needs this
    to catch up. Every column here is nullable, which is what makes applying
    it to a live, populated database safe.

    Each ADD COLUMN runs in its own transaction and a failure on one is
    logged and skipped rather than raised -- this used to run every
    statement in one transaction, so a single bad one (a column type a
    specific Postgres version rejects, a brief connection drop) rolled back
    every other column too, silently leaving a production database on an
    old schema until the next deploy happened to succeed end to end.
    """

    inspector = inspect(engine)
    table_names = set(inspector.get_table_names())

    statements: list[str] = []
    for table, column, column_type in _ADDED_COLUMNS:
        if table not in table_names:
            # A table that doesn't exist yet will be created complete by
            # create_all -- nothing to patch.
            continue
        if column in {col["name"] for col in inspector.get_columns(table)}:
            continue
        statements.append(f"ALTER TABLE {table} ADD COLUMN {column} {column_type}")

    for statement in statements:
        try:
            with engine.begin() as conn:
                conn.execute(text(statement))
        except Exception:
            logger.exception("Schema patch failed, skipping: %s", statement)


def _enable_row_level_security(engine: Engine) -> None:
    """Locks every table's row-level security on, Postgres only.

    This backend is the only thing that ever talks to the database, and it
    always connects as Supabase's ``postgres`` role (see DEPLOYMENT.md's
    pooler connection string) -- a superuser, which bypasses row security
    unconditionally regardless of whether it's enabled. So this changes
    nothing about what the app itself can do.

    What it does close is Supabase's *separate* auto-generated PostgREST/
    GraphQL API, which this project never uses but which exists on every
    Supabase project regardless and talks to the database as the
    anon/authenticated roles -- roles row security actually applies to.
    Supabase's own security advisor flags every public table with RLS
    disabled for exactly this reason (an access code, a user's password
    hash, or a redeemed grant readable by anyone who finds the anon key),
    and the fix needs no policies: RLS enabled with none defined denies
    those roles outright, which is the correct default for a table with no
    legitimate reason to be reachable from anywhere but this backend.

    SQLite (local dev, tests) has no such concept, so this is a no-op there.
    """

    if engine.dialect.name != "postgresql":
        return

    # Imported here rather than at module scope, same reason as init_db's
    # own Base import: models imports this module's sibling, so a
    # top-level import here would be circular.
    from app.db.models import Base

    inspector = inspect(engine)
    existing = set(inspector.get_table_names())
    with engine.begin() as conn:
        # ENABLE ROW LEVEL SECURITY is logically idempotent (re-running it
        # on a table that already has it set is a harmless no-op), but the
        # statement itself still takes a brief ACCESS EXCLUSIVE lock to
        # grant -- and this whole function runs at import time, before the
        # app can serve a single request, on *every* process start (plus
        # every 30s self-heal retry in /api/health for as long as the
        # database stays unreachable -- see app.main._try_init_database).
        # On a steady-state database where every table already has this
        # set, that's a full sequential sweep of exclusive locks for
        # nothing. pg_tables.rowsecurity (built into Postgres since RLS
        # itself, 9.5+) is a cheap catalog read that skips a table already
        # done -- this is what actually caused a deploy to blow through
        # Render's 5-minute port-scan window against a slow/cold database.
        already_enabled = {
            row[0]
            for row in conn.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = current_schema() AND rowsecurity")
            )
        }
        for table in Base.metadata.tables:
            if table not in existing or table in already_enabled:
                continue
            conn.execute(text(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY'))


def _migrate_pending_users_to_active(engine: Engine) -> None:
    """One-time flip for accounts stuck in the old ``pending`` status.

    The pending/superadmin-approve gate was replaced by the access-code
    system: there is nothing left to approve a pending account *into*, since
    every account -- new or old -- now needs to redeem a code to unlock
    features. Idempotent: once no row is ``pending`` this UPDATE matches
    nothing.
    """

    inspector = inspect(engine)
    if "users" not in inspector.get_table_names():
        return
    with engine.begin() as conn:
        conn.execute(text("UPDATE users SET status = 'active' WHERE status = 'pending'"))


def _make_booking_slips_combined_odds_nullable(engine: Engine) -> None:
    """``combined_odds`` was NOT NULL from when booking_slips was defined for
    a removed booking-code-aggregator flow that always had a price. The
    current direct-to-site flow (routes_betcodes.book_picks) has no price of
    its own to combine -- each site prices its own slip -- so it needs this
    column nullable.

    Postgres can do this in place with a plain ALTER COLUMN; SQLite can't
    without a full table rebuild, so this is a no-op there (every SQLite
    database -- local dev, tests -- is created fresh via create_all from the
    current, already-nullable model definition, so there's nothing to fix).

    Best-effort and deliberately never raises: this is a secondary cleanup,
    never allowed to block ensure_schema's column additions below, which is
    why it only ever runs after them (see init_db) -- an earlier version of
    this function did a DROP+CREATE TABLE *before* ensure_schema and, by
    failing on a production database for reasons that were never fully
    pinned down, silently prevented every column ensure_schema was supposed
    to add, anywhere, for as long as it kept failing.
    """

    if engine.dialect.name != "postgresql":
        return
    try:
        inspector = inspect(engine)
        if "booking_slips" not in inspector.get_table_names():
            return
        columns = {c["name"]: c for c in inspector.get_columns("booking_slips")}
        if columns.get("combined_odds", {}).get("nullable", True):
            return  # already nullable, or column doesn't exist yet (ensure_schema adds it)
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE booking_slips ALTER COLUMN combined_odds DROP NOT NULL"))
    except Exception:
        logger.exception("Could not make booking_slips.combined_odds nullable -- leaving it as-is")


def _backfill_referral_codes(engine: Engine) -> None:
    """Gives every account that predates the referral program its own code,
    then locks in uniqueness with an index -- can't be done in the same
    step as adding the bare column (ensure_schema above), since a freshly
    added column is NULL on every existing row and a unique index over all-
    NULL values would be pointless, not because it would fail (most engines
    treat NULL as distinct from NULL for uniqueness) but because the whole
    point is every account actually having a usable code afterward.

    Idempotent: a row that already has one is left alone, and creating the
    index again once it exists is a no-op (IF NOT EXISTS).
    """

    inspector = inspect(engine)
    if "users" not in inspector.get_table_names():
        return

    # Imported here, not at module scope, for the same reason init_db's own
    # Base import is local: app.access imports app.db.models, which this
    # module's sibling relationship with models.py makes a cycle risk at
    # import time otherwise.
    from app.access import generate_referral_code_string

    with engine.begin() as conn:
        existing_codes = {row[0] for row in conn.execute(text("SELECT referral_code FROM users WHERE referral_code IS NOT NULL"))}
        rows = conn.execute(text("SELECT id FROM users WHERE referral_code IS NULL")).fetchall()
        for (user_id,) in rows:
            for _ in range(5):
                candidate = generate_referral_code_string()
                if candidate not in existing_codes:
                    existing_codes.add(candidate)
                    break
            else:
                continue  # astronomically unlikely; this row waits for the lazy fallback instead
            conn.execute(text("UPDATE users SET referral_code = :code WHERE id = :id"), {"code": candidate, "id": user_id})

        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_referral_code ON users (referral_code)"))


def _backfill_access_code_kinds(engine: Engine) -> None:
    """Classifies codes that predate AccessCode.kind. The column's DEFAULT
    marks every existing row "issued", which is wrong for the self-issued
    trial and referral codes -- and "issued" is what counts as a payment.
    Their notes text is fixed by app.access, so it identifies them exactly.
    Idempotent: only rows still marked "issued" are touched."""

    inspector = inspect(engine)
    if "access_codes" not in inspector.get_table_names():
        return
    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE access_codes SET kind = 'trial' WHERE kind = 'issued' AND notes = 'Automatic first-signup trial'"
        ))
        conn.execute(text(
            "UPDATE access_codes SET kind = 'referral' WHERE kind = 'issued' AND notes LIKE 'Referral bonus%'"
        ))


def _backfill_email_canonical(engine: Engine) -> None:
    """Fills User.email_canonical on accounts that predate it, then indexes
    it. Idempotent: only rows still NULL are touched."""

    inspector = inspect(engine)
    if "users" not in inspector.get_table_names():
        return
    from app.email_identity import canonical_email

    with engine.begin() as conn:
        rows = conn.execute(text("SELECT id, email FROM users WHERE email_canonical IS NULL")).fetchall()
        for user_id, email in rows:
            conn.execute(
                text("UPDATE users SET email_canonical = :c WHERE id = :id"),
                {"c": canonical_email(email or ""), "id": user_id},
            )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_users_email_canonical ON users (email_canonical)"))


def _index_team_provider_ids(engine: Engine) -> None:
    inspector = inspect(engine)
    if "teams" not in inspector.get_table_names():
        return
    with engine.begin() as conn:
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_teams_api_football_team_id ON teams (api_football_team_id)"))


# The one free-text price ever saved in production, typo and all. It was the
# headline of the Pricing page; replaced once by the structured price fields
# (see app_settings.price_display), which can't misspell anything.
_MISTYPED_PRICE_LABEL = "GHC 20/5 days acess"


def _structure_mistyped_price_label(engine: Engine) -> None:
    """One-time data fix: turn that exact label into amount 20, GH₵, 5 days.
    Only when the label is still exactly that and no structured price has
    been set, so any later admin edit is left alone. Idempotent."""

    inspector = inspect(engine)
    if "app_settings" not in inspector.get_table_names():
        return
    with engine.begin() as conn:
        label = conn.execute(text("SELECT value FROM app_settings WHERE key = 'pricing_label'")).scalar()
        already = conn.execute(text("SELECT 1 FROM app_settings WHERE key = 'price_amount'")).first()
        if label != _MISTYPED_PRICE_LABEL or already is not None:
            return
        for key, value in (("price_amount", "20"), ("price_currency", "GH₵"), ("price_days", "5")):
            conn.execute(
                text("INSERT INTO app_settings (key, value, updated_at) VALUES (:k, :v, :t)"),
                # A string rather than a datetime: sqlite3's implicit datetime adapter is
                # deprecated, and Postgres casts the literal to TIMESTAMP itself.
                {"k": key, "v": value, "t": utcnow().isoformat(sep=" ")},
            )
        conn.execute(text("UPDATE app_settings SET value = '' WHERE key = 'pricing_label'"))


_BOOKING_LIMIT_MARKER = "booking_code_limit_v1"


def _reset_limit_for_booking_codes(engine: Engine) -> None:
    """One-time switch of the daily limit from AI Generation runs to booking
    codes: the stored limit (whatever it was for runs) is removed so the new
    default of 10 applies, and today's usage rows -- which counted runs, not
    codes -- are cleared so nobody starts the new rule already out. Runs once,
    guarded by a marker row in app_settings (not a setting, so it is never
    listed as one), so an admin who later changes the limit isn't reset again
    on the next deploy. Writes no limit of its own, so a fresh database ends
    up with no saved settings but the marker. Idempotent."""

    inspector = inspect(engine)
    tables = inspector.get_table_names()
    if "app_settings" not in tables:
        return
    with engine.begin() as conn:
        if conn.execute(text("SELECT 1 FROM app_settings WHERE key = :k"), {"k": _BOOKING_LIMIT_MARKER}).first():
            return
        conn.execute(text("DELETE FROM app_settings WHERE key = 'ai_generation_daily_limit'"))
        conn.execute(
            text("INSERT INTO app_settings (key, value, updated_at) VALUES (:k, '1', :t)"),
            {"k": _BOOKING_LIMIT_MARKER, "t": utcnow().isoformat(sep=" ")},
        )
        if "ai_generation_log" in tables:
            conn.execute(text("DELETE FROM ai_generation_log"))


def init_db(engine: Engine) -> None:
    """Bring a database up to date: create missing tables, add columns that
    existing tables are missing, and run one-time data migrations.

    These must always run together, and keeping them separate meant six
    scripts called ``create_all`` alone and would crash against any database
    created before the newest column -- including, in one case, the
    production database a nightly job runs against. One call is harder to
    get half right.
    """

    # Imported here rather than at module scope: models imports this module's
    # sibling, and a top-level import would be circular.
    from app.db.models import Base

    Base.metadata.create_all(bind=engine)
    # ensure_schema is the one step every other endpoint depends on being
    # current (it adds every column a model gained after its table already
    # existed) -- it must run unconditionally, before anything that could
    # itself fail, so a secondary cleanup below can never block it again.
    ensure_schema(engine)
    _make_booking_slips_combined_odds_nullable(engine)
    _migrate_pending_users_to_active(engine)
    _backfill_referral_codes(engine)
    _backfill_access_code_kinds(engine)
    _backfill_email_canonical(engine)
    _reset_limit_for_booking_codes(engine)
    _index_team_provider_ids(engine)
    _structure_mistyped_price_label(engine)
    _enable_row_level_security(engine)
