from __future__ import annotations

import datetime as dt

from sqlalchemy import (
    event,
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from app.request_context import current_client_ip
from app.timeutil import utcnow


class Base(DeclarativeBase):
    pass


class User(Base):
    """A registered account. Logging in only requires ``status`` to not be
    ``suspended`` -- whether the account can use the prediction features is a
    separate question, answered by whether it holds a live ``AccessGrant``
    (below), not by anything on this row. That split is what lets an account
    whose access has lapsed still sign in and redeem a new code, instead of
    being locked out of the API entirely.
    """

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    # The address with Gmail dots and "+tags" folded away (app.email_identity),
    # kept in step with ``email`` by the listener below -- what stops one
    # inbox registering many free trials. Indexed but not unique: accounts
    # made before it existed may share one.
    email_canonical: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True)
    name: Mapped[str] = mapped_column(String(120))
    password_hash: Mapped[str] = mapped_column(String(255))

    # "user" or "superadmin"
    role: Mapped[str] = mapped_column(String(16), default="user")
    # "active" / "suspended"
    status: Mapped[str] = mapped_column(String(16), default="active")

    # Personal display preferences, carried with the account (not just the
    # browser) so they follow the user across devices.
    theme: Mapped[str | None] = mapped_column(String(16), nullable=True)
    accent_profile: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # Collected at registration and checked there (app.access's age gate) --
    # nullable only because an account created before this column existed,
    # or by scripts/create_superadmin.py's operator-run bootstrap, has none.
    # Never re-checked after signup: there is no feature here that needs to
    # know a returning user's *current* age, only that they cleared the bar
    # once when the account was created.
    date_of_birth: Mapped[dt.date | None] = mapped_column(Date, nullable=True)

    # This account's own code for referring others (Profile -> Refer a
    # friend) -- every account gets one, generated at registration and
    # backfilled onto older rows by migrate.py, so "do I have a code to
    # share" is never a question the UI has to handle. Nullable only for
    # the brief window between a row being inserted and
    # app.access.ensure_referral_code filling it in. ``unique=True`` here
    # covers a fresh install (create_all bakes it into the table from the
    # start); an existing database instead gets the column added bare and
    # a matching unique index created by hand once migrate.py has
    # backfilled every row -- ALTER TABLE ADD COLUMN can't add a unique
    # constraint in the same step as adding the column to a populated table.
    referral_code: Mapped[str | None] = mapped_column(String(16), unique=True, nullable=True)
    # Set once, at registration, from whichever account's code was entered
    # (if any) -- never changed afterward, so "who referred this account"
    # stays answerable regardless of what happens to either account later.
    referred_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)

    # Opt-out, not opt-in -- defaults True so an account that never visits
    # this setting still hears about the week's picks, which is the whole
    # point of the feature. scripts/send_weekly_picks_email.py reads this;
    # turning it off here never touches the admin-level
    # weekly_picks_email_enabled switch that gates the feature entirely.
    notify_weekly_picks: Mapped[bool] = mapped_column(Boolean, default=True)
    # Opt-out for the "come back" reminder an admin sends to members who haven't used the site in a while
    # (app.reengagement). On by default, like notify_weekly_picks; switched off on the Profile page.
    notify_reminders: Mapped[bool] = mapped_column(Boolean, default=True)
    # The newest winning slip this member has had the "new winning slip" pop-up for, and the newest one they have
    # opened -- the Dashboard banner stays until they open it (app.winning_slips.new_for).
    winning_slip_popup_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    winning_slip_seen_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Set once, when the emailed confirmation link is used (routes_auth.
    # verify_email). The signup trial and the referee's referral bonus wait
    # for it whenever outbound email is configured, so free access costs a
    # real inbox rather than a made-up address. Null for accounts that
    # predate verification -- nothing re-checks those.
    email_verified_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)

    # Every session token carries the value this had when it was issued,
    # and get_current_user rejects a mismatch -- so bumping it signs the
    # account out everywhere at once (password change or reset, suspension,
    # "sign out other devices"). Session tokens are otherwise stateless and
    # would stay valid for their full lifetime.
    token_version: Mapped[int] = mapped_column(Integer, default=0)

    # When this account's referrer got their bonus -- on this account's
    # first paid code redemption, not at signup (see app.access.
    # reward_referrer_for_first_payment). Null until then, or forever if
    # the referrer was over their monthly cap at that point.
    referral_rewarded_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)

    # Self-set break from the prediction features ("Take a break" on the
    # Profile page). Deliberately can't be lifted early by the account
    # itself -- a pause you can cancel the moment you want back in doesn't
    # do its job. Login still works so the account can see when it ends.
    paused_until: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)

    # Overrides the global ai_generation_daily_limit setting (app_settings)
    # for this account alone -- for a member who pays extra for more AI
    # Generation calls per day. Null means "use the global default"; a
    # superadmin is never limited regardless (see app.ai_generation_quota).
    daily_ai_generation_limit_override: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Bought in packs (app.payments.products): extra AI Generation runs that
    # are spent only once the day's allowance is used up, and never expire.
    ai_generation_credits: Mapped[int] = mapped_column(Integer, default=0)
    # A bought day pass: no daily limit at all until this moment.
    ai_unlimited_until: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class AIGenerationLog(Base):
    """One row per booking-code generation (POST /api/betcodes/picks that
    produced a code) -- the ledger app.ai_generation_quota counts against each
    account's daily cap. Deliberately separate from BookingSlip: a slip is
    also recorded for a failed attempt, and a code that was reserved and then
    given back leaves no row here. (Until the limit moved to booking codes the
    rows were AI Generation runs; the table kept its name.)
    """

    __tablename__ = "ai_generation_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class RateLimitHit(Base):
    """One counted event for a limit that must hold across every worker and
    survive a restart -- see app.api.rate_limit's shared_* functions. Only a
    few limits use it (failed passwords per account, Hubtel status checks);
    the rest stay in memory, where being counted per worker is acceptable."""

    __tablename__ = "rate_limit_hits"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(160), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class AssistantUsage(Base):
    """One row per paid model call the chat assistant is about to make --
    smart mode ("agent") or the optional rewrite/general-chat LLM ("llm").
    The daily caps in app.assistant count these, not chat history: a member
    can delete their own history, and the spend has happened either way.
    Written *before* the call, so a call that times out or errors still
    counts, and so do several sent at once.
    """

    __tablename__ = "assistant_usage"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class MatchView(Base):
    """Records that a user opened a match's AI analysis, for their personal
    'recently viewed' history. Upserted per (user, match) so re-opening a
    match bumps it to the top instead of growing an unbounded log.
    """

    __tablename__ = "match_views"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id"), index=True)
    viewed_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)

    __table_args__ = (UniqueConstraint("user_id", "match_id", name="uq_match_view_user_match"),)


class ChatMessage(Base):
    """One turn of a user's conversation with the AI assistant.

    Stored per user so a conversation survives a page reload and a device
    switch. ``intent``, ``sources`` and ``suggestions`` are only set on
    assistant rows: keeping the resolved intent makes it possible to audit
    later which questions the rule-based parser failed to classify (an
    ``unknown`` rate is the signal for which phrasings to teach it next),
    and keeping ``sources`` means the citation links survive a reload rather
    than being regenerated.
    """

    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    # "user" or "assistant"
    role: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(Text)
    intent: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # The match the user had open when they asked, so follow-ups like "why is
    # this favored?" resolve without naming the teams again.
    context_match_id: Mapped[int | None] = mapped_column(ForeignKey("matches.id"), nullable=True)
    sources: Mapped[list | None] = mapped_column(JSON, nullable=True)
    suggestions: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # (match_id, market, selection) references for an answer that listed
    # specific picks (best-picks style) -- lets the UI offer "send these to
    # AI Generation" for real pricing, without re-parsing the prose reply.
    picks: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # True only when the optional LLM rewriter (app/assistant/llm.py)
    # actually replaced this row's content -- always False on a user row,
    # and on an assistant row whenever the rewriter is off, unconfigured,
    # or the call failed and the grounded text was kept instead.
    rewritten: Mapped[bool] = mapped_column(Boolean, default=False)
    # True only when this row's content came from the optional LLM
    # answering a message the grounded pipeline couldn't match to anything
    # (Intent.UNKNOWN), rather than the canned capability-menu fallback --
    # distinct from rewritten, since this text was generated, not rephrased
    # from something this system already knew.
    general_chat: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class AuditLog(Base):
    """Append-only record of privileged actions -- account status and role
    changes, and every step of the access-code lifecycle (issued, redeemed,
    revoked, extended). A status column only ever shows the current state;
    this is what makes the full sequence answerable after the fact.
    """

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    actor_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    action: Mapped[str] = mapped_column(String(48), index=True)
    target_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    detail: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Address of the request that caused the entry (see app.request_context);
    # NULL for work the server did on its own and for rows from before this
    # column existed.
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True, default=current_client_ip)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class AccessCode(Base):
    """A redeemable voucher for time-limited platform access, generated by a
    superadmin after payment is confirmed outside the platform -- there is no
    in-app payment gateway. Kept as its own table (rather than folding into
    AccessGrant) so a multi-use code can produce several grants, and revoking
    or extending one redemption's grant never touches the code it came from.
    """

    __tablename__ = "access_codes"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, index=True)

    # "active" / "revoked" -- exhausted (redemption_count reached the limit)
    # and expired (past code_expires_at) are derived from the other columns
    # rather than stored, so they can't drift out of sync with them.
    status: Mapped[str] = mapped_column(String(16), default="active")

    # How long a grant created from this code lasts once redeemed.
    duration_days: Mapped[int] = mapped_column(Integer)

    # Deadline for redeeming the code itself -- distinct from the grant's own
    # expiry, which only starts counting once someone redeems it.
    code_expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)

    redemption_limit: Mapped[int] = mapped_column(Integer, default=1)
    redemption_count: Mapped[int] = mapped_column(Integer, default=0)

    # Restricts the code to one specific account; null means any account may
    # redeem it.
    #
    # Two columns because the account usually doesn't exist yet. The real
    # sequence is: someone pays, they are sent a code, and only then do they
    # register. Resolving an email to a user id at creation time therefore
    # fails for exactly the case this is for, so the email is authoritative
    # and the id is filled in only when the account happens to exist already.
    assigned_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    assigned_email: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    created_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)

    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # The admin's own record of the external payment (e.g. a mobile money
    # reference) -- stored for their bookkeeping only, never validated or
    # processed by this system.
    notes: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # "issued" (cut by a Super Admin, i.e. paid for), "trial" (the automatic
    # signup trial) or "referral" (a referral bonus). Only an "issued"
    # redemption counts as a payment -- see app.access.
    # reward_referrer_for_first_payment.
    kind: Mapped[str] = mapped_column(String(16), default="issued")


class AccessGrant(Base):
    """The actual permission window an AccessCode redemption creates.

    Separate from AccessCode so a multi-use code produces one grant per
    redeemer, and separate from AccessRedemption so extending or revoking a
    grant later never rewrites the immutable record of how it was obtained.
    """

    __tablename__ = "access_grants"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    access_code_id: Mapped[int] = mapped_column(ForeignKey("access_codes.id"))

    # "active" / "revoked" -- expiry is derived from expires_at rather than
    # stored as a status, so it can't go stale.
    status: Mapped[str] = mapped_column(String(16), default="active")

    activated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime, index=True)

    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)

    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class AccessRedemption(Base):
    """Immutable event: this user redeemed this code, producing that grant.

    AuditLog already records privileged actions generically; this exists
    alongside it as a queryable link table -- one row per redemption,
    joinable straight to both the code and the grant -- rather than a
    free-form log entry that would need parsing to answer "who used this
    code" or "how did this grant come about."
    """

    __tablename__ = "access_redemptions"

    id: Mapped[int] = mapped_column(primary_key=True)
    access_code_id: Mapped[int] = mapped_column(ForeignKey("access_codes.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    grant_id: Mapped[int] = mapped_column(ForeignKey("access_grants.id"))
    redeemed_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class Payment(Base):
    """One attempt to pay for access through an online gateway (Hubtel).

    The row exists before the member ever reaches the gateway, keyed by a
    ``client_reference`` the gateway echoes back -- that reference, never a
    claim in a callback body, is how a later notification is tied to what was
    actually owed. Access is only granted once the gateway itself confirms
    the payment (see app.payments.service), by cutting and redeeming an
    ordinary ``AccessCode`` so everything downstream (grants, the audit
    trail, referral rewards) treats it like any other paid code.

    ``user_id`` is nullable only so a deleted account's payment history
    survives it -- a financial record isn't the person's own to erase.
    """

    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    provider: Mapped[str] = mapped_column(String(16), default="hubtel")
    # What was bought -- "access" or a key from app.payments.products.
    product: Mapped[str] = mapped_column(String(32), default="access")
    # Unguessable and unique; Hubtel caps this at 32 characters.
    client_reference: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    # What was owed and what it buys, frozen at checkout time so a later
    # price change never reinterprets an old payment.
    amount: Mapped[float] = mapped_column(Float)
    access_days: Mapped[int] = mapped_column(Integer)
    # "pending" -> "fulfilling" (claimed by exactly one worker) ->
    # "completed"; or "cancelled" / "failed" (e.g. the amount paid was short).
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    checkout_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    checkout_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The code cut for this payment once it was confirmed.
    access_code_id: Mapped[int | None] = mapped_column(ForeignKey("access_codes.id"), nullable=True)
    # Last verified status payload from the gateway, kept for reconciliation.
    provider_detail: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    last_checked_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)
    completed_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)


class BannerItem(Base):
    """A sponsored slide in the app's news banner -- the slot third parties
    can be sold. Text only, deliberately: the site's content-security policy
    allows images from the site itself and a short list of hosts, so an
    advertiser's own image would simply not load, and text can't carry a
    tracking pixel. Always shown labelled "Sponsored" (see app.banner).

    ``impressions`` and ``clicks`` are counted when a member's browser reports
    the slide shown or clicked -- an indication for the advertiser's report,
    not an audited figure.
    """

    __tablename__ = "banner_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    sponsor: Mapped[str] = mapped_column(String(80))
    headline: Mapped[str] = mapped_column(String(140))
    body: Mapped[str | None] = mapped_column(String(200), nullable=True)
    cta_label: Mapped[str] = mapped_column(String(40), default="Learn more")
    link_url: Mapped[str] = mapped_column(String(500))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Shown only inside this window; either end may be open.
    starts_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    ends_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    # Lower first when several are live at once.
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    impressions: Mapped[int] = mapped_column(Integer, default=0)
    clicks: Mapped[int] = mapped_column(Integer, default=0)
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class MatchTeamNews(Base):
    """Cached injuries and confirmed lineups for one match, from API-Football.

    A page view must not be a provider request: the key's daily budget is
    shared with the fixture import and the live poll, and one popular match
    opened a hundred times would otherwise spend a hundred requests for the
    same answer. So the first view fetches and every view after reads this row
    until it goes stale (see app.team_news for how long that is).

    ``None`` means never fetched; ``[]``/``{}`` is a real "nothing to report"
    answer (no injuries, lineups not published yet). ``calls_made`` on
    ``calls_day`` is this feature's own request count, summed to hold it under
    its share of the daily budget -- see app.team_news.
    """

    __tablename__ = "match_team_news"

    id: Mapped[int] = mapped_column(primary_key=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id", ondelete="CASCADE"), unique=True, index=True)
    injuries: Mapped[list | None] = mapped_column(JSON, nullable=True)
    injuries_fetched_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    lineups: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    lineups_fetched_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    calls_day: Mapped[dt.date | None] = mapped_column(Date, nullable=True, index=True)
    calls_made: Mapped[int] = mapped_column(Integer, default=0)


class Team(Base):
    __tablename__ = "teams"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), index=True)
    league: Mapped[str] = mapped_column(String(64), index=True)
    country: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Free-text alias so we can match names across data sources
    # (football-data.co.uk vs TheSportsDB spell some clubs differently).
    aliases: Mapped[list[str]] = mapped_column(JSON, default=list)
    # API-Football's own id for this club, learned the first time a fixture
    # resolves to this row by name and authoritative from then on (see
    # api_football_ingest.TeamIndex). Matching by name alone is what kept
    # producing duplicated and wrongly merged clubs. Not unique: a promoted
    # or relegated club keeps one row per league, both the same real club.
    api_football_team_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)

    __table_args__ = (UniqueConstraint("name", "league", name="uq_team_name_league"),)


class Match(Base):
    __tablename__ = "matches"

    id: Mapped[int] = mapped_column(primary_key=True)
    league: Mapped[str] = mapped_column(String(64), index=True)
    season: Mapped[str] = mapped_column(String(16))
    date: Mapped[dt.datetime] = mapped_column(DateTime, index=True)

    home_team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"), index=True)
    away_team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"), index=True)

    home_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    away_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Not every provider/season captures these even for a finished match
    # (see the ingest providers' own docstrings) -- NULL means "not
    # recorded", never "0-0 at the break". app.prediction_models.poisson_
    # model.ht_goal_fraction skips rows missing either one rather than
    # treating them as a scoreless first half.
    ht_home_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ht_away_score: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # SCHEDULED, LIVE, FINISHED
    status: Mapped[str] = mapped_column(String(16), default="SCHEDULED")
    source: Mapped[str] = mapped_column(String(32), default="football-data.co.uk")

    # Set only by the real API-Football live-board sync, each time it
    # confirms this fixture is still in play -- never by the Live tab's
    # simulated-event sandbox. This is what lets "is this match genuinely
    # live right now" be answered by recency rather than the status column
    # alone: see live_engine.is_genuinely_live for why status can get stuck.
    live_synced_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)

    # API-Football's own fixture id. Null for anything sourced from
    # openfootball/football-data.co.uk. This is what odds capture matches
    # against -- API-Football's /odds response carries no team names at
    # all, only this id, so a (home, away, kickoff) lookup can never find
    # a row there regardless of how correct the team/kickoff data is.
    api_fixture_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)

    # --- In-match statistics -------------------------------------------
    # Nullable throughout: openfootball supplies fixtures and scores but no
    # match stats, so most rows start without these and are enriched later
    # from football-data.co.uk. Every consumer must treat absence as normal
    # rather than as an error.
    #
    # These matter because a scoreline is a small, noisy sample of a match.
    # Shot counts describe how it was actually played, and predict future
    # results better than past goals do -- a side that consistently
    # out-shoots opponents while losing is usually about to stop losing.
    referee: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)

    home_shots: Mapped[int | None] = mapped_column(Integer, nullable=True)
    away_shots: Mapped[int | None] = mapped_column(Integer, nullable=True)
    home_shots_on_target: Mapped[int | None] = mapped_column(Integer, nullable=True)
    away_shots_on_target: Mapped[int | None] = mapped_column(Integer, nullable=True)
    home_corners: Mapped[int | None] = mapped_column(Integer, nullable=True)
    away_corners: Mapped[int | None] = mapped_column(Integer, nullable=True)
    home_fouls: Mapped[int | None] = mapped_column(Integer, nullable=True)
    away_fouls: Mapped[int | None] = mapped_column(Integer, nullable=True)
    home_yellows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    away_yellows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    home_reds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    away_reds: Mapped[int | None] = mapped_column(Integer, nullable=True)

    @property
    def has_match_stats(self) -> bool:
        return self.home_shots is not None

    home_team: Mapped[Team] = relationship(foreign_keys=[home_team_id])
    away_team: Mapped[Team] = relationship(foreign_keys=[away_team_id])

    @property
    def is_finished(self) -> bool:
        # Not "scores are present" alone: the live-sync job
        # (api_football_ingest's still-in-play branch -> live_engine.
        # record_live_event) writes the current running score on every poll
        # of a match that is still on, specifically so the Live tab has
        # something to show -- status stays "LIVE" throughout, so requiring
        # status == "FINISHED" too is what stops an in-progress scoreline
        # from being read as a final one (and a pick settled off it).
        #
        # Not status alone either: every path that writes a real final score
        # sets status to "FINISHED" in the same transaction (see
        # app/data/ingest.py, api_football_ingest.py's FT branch,
        # source_cleanup.fold_fixture) -- but if status ever flips a beat
        # before the scores land, both still being required means this stays
        # False for that instant rather than grading against a null score.
        # routes_predictions.guda_picks has its own belt-and-braces check for
        # exactly that gap.
        return self.status == "FINISHED" and self.home_score is not None and self.away_score is not None


class Player(Base):
    """A squad member, identified by API-Football's own player id -- the one
    stable key available for this, since this project resolves *teams* by
    fuzzy name matching (TeamIndex) rather than storing a provider id for
    them. ``team_id`` is this player's most recently seen club; a transfer
    just moves it, same as a real-world squad list, since nothing here needs
    to reconstruct which club a player was at on some past date."""

    __tablename__ = "players"

    id: Mapped[int] = mapped_column(primary_key=True)
    api_player_id: Mapped[int] = mapped_column(Integer, unique=True, index=True)
    name: Mapped[str] = mapped_column(String(128), index=True)
    team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id"), nullable=True, index=True)

    team: Mapped[Team | None] = relationship(foreign_keys=[team_id])


class PlayerAbsence(Base):
    """A reported injury or suspension, from API-Football's ``/injuries``
    endpoint -- one row per (player, team, fixture) the provider lists as a
    missing fixture, not a running "is this player currently fit" flag.
    ``match_id`` is null when the provider's row names a fixture this project
    holds no row for (a league it doesn't track, a fixture not yet imported);
    kept anyway so a report fetched slightly ahead of the fixture import
    isn't silently dropped, just unusable until the match exists.

    This table is overwritten wholesale per (league, season) fetch -- see
    app.data.squad_ingest.import_injuries -- rather than diffed, since a
    player who recovers simply stops appearing in the provider's list and
    there is no "resolved" event to react to instead."""

    __tablename__ = "player_absences"

    id: Mapped[int] = mapped_column(primary_key=True)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.id"), index=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"), index=True)
    match_id: Mapped[int | None] = mapped_column(ForeignKey("matches.id"), nullable=True, index=True)
    # Provider's own free-text reason ("Knee Injury", "Suspended", ...) --
    # shown verbatim in the explanation rather than classified, since the
    # model only needs "this player is out", not why.
    reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    fetched_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)

    player: Mapped[Player] = relationship(foreign_keys=[player_id])
    team: Mapped[Team] = relationship(foreign_keys=[team_id])


class MatchLineup(Base):
    """One player's appearance in a match's lineup, starter or substitute.

    Stored for finished matches too, not only upcoming ones -- this table
    *is* the "who normally starts for this team" history
    (app.features.squad_strength reads it), and it only becomes useful once
    enough of it has accumulated. There was nothing to backfill it from when
    this was built, so it starts empty and fills in as real matches get
    ingested going forward."""

    __tablename__ = "match_lineups"

    id: Mapped[int] = mapped_column(primary_key=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id"), index=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"), index=True)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.id"), index=True)
    is_starter: Mapped[bool] = mapped_column(Boolean, default=True)
    fetched_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)

    match: Mapped[Match] = relationship(foreign_keys=[match_id])
    team: Mapped[Team] = relationship(foreign_keys=[team_id])
    player: Mapped[Player] = relationship(foreign_keys=[player_id])

    __table_args__ = (UniqueConstraint("match_id", "player_id", name="uq_match_lineup_player"),)


class EloHistory(Base):
    """Point-in-time Elo snapshot, recorded after each match a team plays.

    Keeping the full history (rather than only "current" rating) is what
    lets the backtester compute a prediction using only information that was
    actually available before kickoff -- i.e. no data leakage.
    """

    __tablename__ = "elo_history"

    id: Mapped[int] = mapped_column(primary_key=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"), index=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id"), index=True)
    date: Mapped[dt.datetime] = mapped_column(DateTime, index=True)
    rating_before: Mapped[float] = mapped_column(Float)
    rating_after: Mapped[float] = mapped_column(Float)


class Prediction(Base):
    __tablename__ = "predictions"

    id: Mapped[int] = mapped_column(primary_key=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    model_version: Mapped[str] = mapped_column(String(32))

    home_win: Mapped[float] = mapped_column(Float)
    draw: Mapped[float] = mapped_column(Float)
    away_win: Mapped[float] = mapped_column(Float)

    # goal line -> probability, e.g. {"0.5": 0.94, "1.5": 0.78, ...}
    over_probabilities: Mapped[dict] = mapped_column(JSON)
    btts_yes: Mapped[float] = mapped_column(Float)
    btts_no: Mapped[float] = mapped_column(Float)

    # "2-1" -> probability, top N scores only
    correct_score_probabilities: Mapped[dict] = mapped_column(JSON)
    most_likely_score: Mapped[str] = mapped_column(String(16))
    most_likely_score_probability: Mapped[float] = mapped_column(Float)

    global_outcome_market: Mapped[str] = mapped_column(String(64))
    global_outcome_selection: Mapped[str] = mapped_column(String(64))
    global_outcome_probability: Mapped[float] = mapped_column(Float)

    confidence: Mapped[str] = mapped_column(String(16))
    data_quality_score: Mapped[float] = mapped_column(Float)
    model_agreement_score: Mapped[float] = mapped_column(Float)

    explanation: Mapped[dict] = mapped_column(JSON)
    model_breakdown: Mapped[dict] = mapped_column(JSON)


class PickExplanation(Base):
    """The AI's two-sentence reason for one pick, kept so it is written once
    and read by everyone who opens it (app.match_explainer). Keyed by the
    prediction it explains: a fresh prediction is a new row, so a reason is
    never shown beside numbers it wasn't written for. Only AI-written texts are
    stored -- the built-in fallback is cheap to rebuild and shouldn't stop the
    AI being tried again."""

    __tablename__ = "pick_explanations"
    __table_args__ = (UniqueConstraint("prediction_id", "market", "selection", name="uq_pick_explanation"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id"), index=True)
    prediction_id: Mapped[int] = mapped_column(ForeignKey("predictions.id"), index=True)
    market: Mapped[str] = mapped_column(String(96))
    selection: Mapped[str] = mapped_column(String(96))
    text: Mapped[str] = mapped_column(Text)
    provider: Mapped[str] = mapped_column(String(16), default="gemini")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class LivePrediction(Base):
    __tablename__ = "live_predictions"

    id: Mapped[int] = mapped_column(primary_key=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    minute: Mapped[int] = mapped_column(Integer)
    score_home: Mapped[int] = mapped_column(Integer)
    score_away: Mapped[int] = mapped_column(Integer)

    home_win: Mapped[float] = mapped_column(Float)
    draw: Mapped[float] = mapped_column(Float)
    away_win: Mapped[float] = mapped_column(Float)
    over_probabilities: Mapped[dict] = mapped_column(JSON)
    btts_yes: Mapped[float] = mapped_column(Float)

    global_outcome_market: Mapped[str] = mapped_column(String(64))
    global_outcome_selection: Mapped[str] = mapped_column(String(64))
    global_outcome_probability: Mapped[float] = mapped_column(Float)

    trigger_event: Mapped[str] = mapped_column(String(32))


class PublicFreePickSet(Base):
    """The three free picks currently on the public pages (see
    routes_public.free_picks). Chosen once and kept fixed -- through kickoff
    and full time, so visitors see them play out and win or lose -- until
    every match in the set is over; only then is a fresh set chosen.

    ``picks`` is [{kind, match_id, market, selection, label, probability,
    kickoff}], the probability frozen at the moment of choosing like an
    AdminPick's, so a later model refresh can't rewrite a published call.
    """

    __tablename__ = "public_free_pick_sets"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)
    picks: Mapped[list] = mapped_column(JSON)


class TelegramPost(Base):
    """A message the Telegram channel bot has sent (app.telegram_channel): one per (kind, free-pick set), so each
    set is announced once and its results posted once, whichever process runs the loop and however often."""

    __tablename__ = "telegram_posts"
    __table_args__ = (UniqueConstraint("kind", "ref_id", name="uq_telegram_posts_kind_ref"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # "free_picks" | "results"
    kind: Mapped[str] = mapped_column(String(32))
    # The PublicFreePickSet the message is about.
    ref_id: Mapped[int] = mapped_column(Integer, index=True)
    message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sent_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class WinningSlip(Base):
    """A screenshot of a won SportyBet slip, shown on the public home page,
    the member Dashboard and AI Picks (routes_public.winning_slips). Posted
    by an admin (live straight away) or shared by any member, in which case
    it waits in ``pending_review`` until an admin approves it. The image lives in the database itself -- a few hundred
    KB each after the browser shrinks it (lib/imageResize.ts) -- so it
    survives redeploys on hosts with no persistent disk. Never edited in
    place, which is what lets its URL be cached forever."""

    __tablename__ = "winning_slips"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Deferred: listing slips (the landing page, the admin queue) must not
    # pull a few hundred KB per row; only the image endpoint loads it.
    image: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    content_type: Mapped[str] = mapped_column(String(32))
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    caption: Mapped[str] = mapped_column(String(200), default="")
    won_on: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    published: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    pending_review: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    submitted_by_member: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class FeaturedPick(Base):
    """An admin-curated highlight on the "Guda Picks" dashboard section.

    Deliberately a reference (match + market + selection), never a copied
    probability -- the whole point is that this stays a real, current model
    output an admin chose to promote, not a frozen number or a freely
    authored claim. While ``result`` is "pending", the probability shown to
    users is always recomputed from the match's latest Prediction at read
    time (see outcomes.registry.find_outcome); ``probability_at_pick`` is a
    one-time snapshot taken when the pick was created/promoted, used only
    once it's settled (the live Prediction/outcome can no longer be trusted
    to still describe a finished match the same way).

    Once the match finishes, app.pick_settlement.settle_featured_pick grades
    the single (market, selection) against the real final score
    (app.outcomes.grading) and freezes ``result``/``settled_at`` -- from
    that point the pick is shown from this frozen state instead of being
    re-resolved live (which would otherwise make it vanish the moment the
    match finishes), so a visitor can see what was picked and what actually
    happened. Eligible for the same public track record as AdminPick once an
    admin features it there (``featured_public``, below); see
    routes_public.admin_pick_track_record.
    """

    __tablename__ = "featured_picks"

    id: Mapped[int] = mapped_column(primary_key=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id"), index=True)
    market: Mapped[str] = mapped_column(String(64))
    selection: Mapped[str] = mapped_column(String(64))
    probability_at_pick: Mapped[float | None] = mapped_column(Float, nullable=True)
    # pending | won | lost | unresolved -- see app.pick_settlement.
    result: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    settled_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    note: Mapped[str | None] = mapped_column(String(280), nullable=True)
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)
    # Self-cleaning rather than relying on an admin to remember to remove it
    # -- a couple of days past kickoff, whatever it was celebrating is over.
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime, index=True)
    # An admin's commitment to show this pick in the public track record
    # (routes_public.admin_pick_track_record), win or lose. Only settable
    # while the pick is pending and before its match kicks off, and locked
    # from kickoff on (see app.track_record) -- featuring after the result
    # was known turned the public "hit rate" into a list of winners chosen
    # in hindsight.
    featured_public: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    # When it was committed. Only rows with this set count publicly, which
    # is what keeps picks featured under the old after-the-result rule out.
    featured_public_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)


class AdminPick(Base):
    """An admin-curated MULTI-LEG combo -- a whole AI Generation slip
    promoted onto every Dashboard's "Admin Picks" section, distinct from
    FeaturedPick's single (match, market, selection) "Guda Pick".

    Same grounding rule as FeaturedPick, applied per leg: ``legs`` is a list
    of ``{match_id, market, selection}`` references (plus, since each leg is
    first resolved at creation time anyway, a frozen
    ``probability_at_pick``/``decimal_odds_at_pick`` snapshot used only once
    the pick is settled -- see below). While ``result`` is "pending", the
    combined probability (and, when ``priced``, the combined odds and risk
    tier) shown to users are always recomputed live from each leg's current
    Prediction and -- when ``priced`` -- its MatchOdds (see
    app.betcode.selection.price_legs / resolve_legs_unpriced) -- if even one
    leg stops resolving (outcome no longer valid, price pulled), the whole
    combo drops out rather than showing a stale or partial slip that no
    longer matches what was actually promoted.

    Once every leg's match has finished, app.pick_settlement.settle_admin_pick
    grades each leg against the real final score (app.outcomes.grading) and
    freezes ``result``/``leg_results``/``settled_at`` -- from that point the
    pick is shown from this frozen state instead of being re-resolved live
    (which would otherwise make it vanish the moment its match finishes,
    long before ``expires_at``), so a visitor can see what was picked and
    what actually happened. Eligible for the platform's public track record
    once an admin features it there (``featured_public``, below); see
    routes_public.admin_pick_track_record.
    """

    __tablename__ = "admin_picks"

    id: Mapped[int] = mapped_column(primary_key=True)
    legs: Mapped[list] = mapped_column(JSON)
    # pending | won | lost | unresolved -- see app.pick_settlement.
    result: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    # Parallel to ``legs`` once settled (same order, one of "won"/"lost"/
    # "unresolved"); null while result is still "pending".
    leg_results: Mapped[list | None] = mapped_column(JSON, nullable=True)
    settled_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    # False for a slip an operator chose to show by model probability alone,
    # with no bookmaker quote required per leg (see resolve_legs_unpriced) --
    # the path Markets' "My picks" panel uses, since most browsed outcomes
    # never get a captured price. True (the original, still-default shape)
    # means every leg is re-priced live from MatchOdds, same as an AI
    # Generation slip.
    priced: Mapped[bool] = mapped_column(Boolean, default=True)
    label: Mapped[str | None] = mapped_column(String(120), nullable=True)
    note: Mapped[str | None] = mapped_column(String(280), nullable=True)
    # A booking code the admin generated by hand on a real bookmaker's site --
    # unlike BookingSlip.booking_code (the removed aggregator flow), this
    # platform never generates, validates, or looks one up. It is only ever
    # whatever string the admin typed after building the identical slip
    # themselves on that bookmaker. Shown only to viewers with active
    # premium access (see routes_predictions.py's admin_picks()) -- that
    # gate is the entire commercial point of adding it.
    booking_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    booking_code_bookmaker: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    # Null for everything an admin built by hand through this table's normal
    # CRUD endpoints (create_by_user_id identifies those instead). Set to
    # "system_weekly_<tier>" ("low"/"medium"/"high") only by
    # scripts/generate_weekly_picks.py, which upserts by this value so each
    # tier stays a single row -- one week's low-risk slip replaces last
    # week's rather than piling up a new row every run.
    source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)
    # Self-cleaning, same as FeaturedPick -- 2 days past the LATEST leg's
    # kickoff, since a combo spans several matches rather than just one.
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime, index=True)
    # Same pre-kickoff commitment as FeaturedPick.featured_public /
    # featured_public_at -- see there. "Kickoff" here is the earliest leg's.
    featured_public: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    featured_public_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    # True for the one showcase combo shown on the public, unauthenticated
    # Welcome page (routes_public's public_teaser_pick) -- unlike every
    # other pick here, its match/market/selection are shown to everyone,
    # a deliberate marketing exception to this platform's usual "selections
    # stay behind the login" rule. At most one row has this set at a time
    # (routes_admin.promote_pick_to_public_teaser deletes any existing one
    # before creating the next -- the only way to set this; there is no
    # random-draw path); always built from upcoming, unsettled
    # matches, so its legs are always re-priced live, never settled -- a
    # teaser showing a result isn't the point. Excluded from both the
    # Dashboard's Admin Picks listing and the admin's own "currently
    # featured" management list, which are both for a different audience.
    public_teaser: Mapped[bool] = mapped_column(Boolean, default=False, index=True)


class ModelMetric(Base):
    """Backtest / production monitoring results (spec sections 41, 43)."""

    __tablename__ = "model_metrics"

    id: Mapped[int] = mapped_column(primary_key=True)
    model_version: Mapped[str] = mapped_column(String(32), index=True)
    computed_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    split: Mapped[str] = mapped_column(String(16))  # train / validation / test / forward
    league: Mapped[str] = mapped_column(String(64))
    metric_name: Mapped[str] = mapped_column(String(32))
    metric_value: Mapped[float] = mapped_column(Float)


class AppSetting(Base):
    """A superadmin-editable override for one configuration value.

    Configuration lives in the environment, which is right for anything that
    must be set before the process starts -- the database URL, the secret key.
    It is wrong for anything an operator wants to change while running, because
    every change becomes a redeploy. Turning on email that way is a five-minute
    round trip to discover you typed the SMTP host wrong.

    So: environment is the default, a row here is an override, and the store in
    app/app_settings.py resolves the two. Values are stored as text and coerced
    on read against a declared type, so a hand-edited row can't smuggle a
    string into a float.
    """

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    updated_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)


class MatchOdds(Base):
    """Bookmaker prices for one match, as they stood when captured.

    Stored rather than fetched on demand for two reasons. Odds move, so a
    comparison against today's price tells you nothing about a call made last
    Tuesday -- the honest test is model-versus-price-at-the-time. And the API
    budget is a hundred requests a day, which does not survive re-fetching on
    every page view.

    ``decimal_odds`` is kept raw, exactly as the bookmaker published it. The
    margin is removed at read time by app/odds.py rather than on the way in:
    storing a derived number means storing a decision, and a better way to
    strip the overround later could not be applied to history.
    """

    __tablename__ = "match_odds"

    id: Mapped[int] = mapped_column(primary_key=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id"), index=True)
    captured_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)

    bookmaker: Mapped[str] = mapped_column(String(64))
    market: Mapped[str] = mapped_column(String(64))
    selection: Mapped[str] = mapped_column(String(32))
    decimal_odds: Mapped[float] = mapped_column(Float)

    # Which provider fixture this came from, so a re-fetch can be matched to
    # what is already stored instead of duplicating it.
    source_fixture_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)

    __table_args__ = (
        UniqueConstraint(
            "match_id", "bookmaker", "market", "selection", "captured_at",
            name="uq_match_odds_snapshot",
        ),
    )



class SlipAnnouncement(Base):
    """One member's queued "a new slip was posted" email (app.slip_announcements).

    Queued when an admin posts a slip and sent by a background loop at most
    ``slip_email_daily_limit`` a day, so a big member list goes out in daily
    batches rather than all at once. ``status``: queued | sent | failed |
    skipped (the slip kicked off or settled before its turn came).
    ``position`` is a random draw at queue time, so the same members aren't
    always first in line.
    """

    __tablename__ = "slip_announcements"

    id: Mapped[int] = mapped_column(primary_key=True)
    admin_pick_id: Mapped[int] = mapped_column(ForeignKey("admin_picks.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    queued_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    position: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    attempted_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True, index=True)

    __table_args__ = (UniqueConstraint("admin_pick_id", "user_id", name="uq_slip_announcement_pick_user"),)

class SavedSelection(Base):
    """A set of picks a member keeps to turn into a booking code later.

    Only the picks are stored -- (match, market, selection) -- never
    probabilities: a saved selection is re-checked against each match's
    current prediction when it is used (POST /api/betcodes/resolve), so it
    always shows today's numbers and drops any game that has started.
    """

    __tablename__ = "saved_selections"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(80))
    picks: Mapped[list] = mapped_column(JSON)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class SharedSelection(Base):
    """A snapshot of picks a member shared by link, so someone else can open
    them, edit them and make their own booking code.

    Like SavedSelection it holds only the picks -- (match, market, selection) --
    and the recipient's copy is re-checked against today's predictions when it
    is opened. It is a copy taken at share time: the sender changing or
    deleting their own slip afterwards does not change it. The link is the
    random ``token``; it stops working at ``expires_at``.
    """

    __tablename__ = "shared_selections"

    id: Mapped[int] = mapped_column(primary_key=True)
    token: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    owner_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(80))
    picks: Mapped[list] = mapped_column(JSON)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime, index=True)


class BookingSlip(Base):
    """A multi-match selection assembled toward a target combined price, and
    whatever a booking-code aggregator returned for it.

    Three states live in one row rather than three tables, because unlike
    ``AccessCode`` this has no lifecycle worth splitting apart: a slip is
    built once, sent once, and its provider outcome is either present or
    it isn't. ``legs`` is a frozen snapshot -- each entry carries the
    probability and price as they stood at generation time, not a live join
    back to ``predictions``/``match_odds``, because both change daily and a
    slip has to keep meaning what it meant when it was shown to whoever
    might act on it.

    ``booking_code`` is only ever a string the aggregator actually returned.
    Nothing in this codebase invents one: a code that looks real but was not
    issued by a bookmaker fails silently when someone tries to use it, which
    is worse than the honest "no aggregator configured" this shows instead.

    Every code a member generates (routes_betcodes.book_picks) is recorded
    here against their account -- this is their own results history, not
    just the admin's. ``result``/``leg_results``/``settled_at`` work exactly
    as on AdminPick (see app.pick_settlement): once every leg's match has
    finished, each selection is graded against the real score and the slip's
    result is frozen rather than ever recomputed, so "my codes" always shows
    what actually happened to what was actually picked.
    """

    __tablename__ = "booking_slips"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)

    bookmaker: Mapped[str] = mapped_column(String(64))

    # What was asked for, kept for the slip's own history view -- "generate
    # this again" starts from here rather than nothing.
    criteria: Mapped[dict] = mapped_column(JSON)

    # [{match_id, league, home_team, away_team, kickoff, market, selection,
    #   model_probability, decimal_odds}, ...] -- see build note above.
    legs: Mapped[list] = mapped_column(JSON)
    # Null for a slip booked through the current direct-to-site flow
    # (routes_betcodes.book_picks), which has no price of its own to combine
    # -- each site prices its own slip when it's opened. Only ever set for a
    # slip from the removed booking-code-aggregator flow this table
    # predates.
    combined_odds: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Product of each leg's own model probability. Matches are independent
    # events and every leg is a different match (selection.py enforces one
    # leg per match), so multiplying them is valid -- not an approximation
    # the way combining markets on the *same* match would be.
    combined_probability: Mapped[float] = mapped_column(Float)
    # pending | won | lost | unresolved -- see app.pick_settlement.
    result: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    leg_results: Mapped[list | None] = mapped_column(JSON, nullable=True)
    settled_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)

    # A slip is worthless once its earliest match kicks off.
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime, index=True)

    provider: Mapped[str] = mapped_column(String(32))
    # selected | code_ready | provider_unavailable | provider_error
    status: Mapped[str] = mapped_column(String(24), default="selected")
    booking_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    deep_link: Mapped[str | None] = mapped_column(String(512), nullable=True)
    provider_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    # One entry per betting site a code was asked for -- see
    # app.betcode.sites.SiteCode.as_json. Null on slips from before sites
    # were connected directly, which used the single-aggregator fields above.
    site_codes: Mapped[list | None] = mapped_column(JSON, nullable=True)

    user: Mapped["User"] = relationship()


class SchedulerLease(Base):
    """Which process currently runs a background loop (app.main), so a
    deploy that briefly runs the old and new instance side by side -- or
    any future second instance -- doesn't run each loop twice: two daily
    draws, double the API-Football requests. See app.scheduler_lease.

    A row instead of a Postgres advisory lock because the connection may go
    through a transaction-mode pooler (see db/session.py), which hands each
    transaction a different server connection -- a session-level lock taken
    on one would be meaningless on the next.
    """

    __tablename__ = "scheduler_leases"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    holder: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime)


@event.listens_for(User, "before_insert")
@event.listens_for(User, "before_update")
def _sync_email_canonical(_mapper, _connection, user: User) -> None:
    from app.email_identity import canonical_email

    user.email_canonical = canonical_email(user.email) if user.email else None
