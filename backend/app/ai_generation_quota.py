"""Per-user daily cap on booking-code generations (routes_betcodes.book_picks).

Building a slip -- AI Generation, Random, the slip assistant, the Refresh
button -- is unlimited. What is limited is generating a booking code: each
POST /api/betcodes/picks that produces a code uses one (from AI Generation or
the Markets page), however many betting sites it asks, and one that produces
none is given back (``release``). Codes for a featured AI Pick, booked exactly
as featured, use none.

(The names here, the ``ai_generation_daily_limit`` setting key and the
``ai_generation_*`` columns date from when AI Generation runs were what was
limited. They stayed so no column had to be renamed; everything a member or
admin reads says "booking codes". The switch itself is one-time data fix
``migrate._reset_limit_for_booking_codes``.)

Admin-configurable globally (app_settings.ai_generation_daily_limit), with
an optional per-user override (User.daily_ai_generation_limit_override) for
a member who pays for more. A superadmin is never limited, same bypass
idiom as app.access's extend_grant/revoke_current_grant.

On top of the daily allowance a member can buy extras (app.payments):
credits, spent one per code only once the day's allowance is used up, and a
24-hour pass that lifts the limit entirely.

The allowance is per calendar day: it starts again in full at midnight,
counted in UTC -- which is also Ghana's time (GMT all year, no daylight
saving), so it renews at midnight for members there. Codes used before
midnight no longer count after it.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.timeutil import utcnow
from app import app_settings
from app.db.models import AIGenerationLog, User


def daily_limit(db: Session, user: User) -> int | None:
    """The cap that applies to ``user`` right now. ``None`` means
    unlimited (superadmins only -- an override is always a real number,
    including 0)."""

    if user.role == "superadmin":
        return None
    if user.daily_ai_generation_limit_override is not None:
        return user.daily_ai_generation_limit_override
    return int(app_settings.get_value(db, "ai_generation_daily_limit") or 0)


def day_start(now: dt.datetime | None = None) -> dt.datetime:
    """Midnight at the start of ``now``'s day (UTC, naive like every stored
    time) -- when the allowance last renewed."""

    now = now or utcnow()
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def next_renewal(now: dt.datetime | None = None) -> dt.datetime:
    """The coming midnight, when the allowance next renews in full."""

    return day_start(now) + dt.timedelta(days=1)


def used_today(db: Session, user_id: int, now: dt.datetime | None = None) -> int:
    return db.execute(
        select(func.count(AIGenerationLog.id)).where(
            AIGenerationLog.user_id == user_id,
            AIGenerationLog.created_at >= day_start(now),
        )
    ).scalar_one()


def is_unlimited_now(user: User, now: dt.datetime | None = None) -> bool:
    """A bought day pass is running (a superadmin is unlimited regardless --
    see ``daily_limit``)."""

    return user.ai_unlimited_until is not None and user.ai_unlimited_until > (now or utcnow())


def quota_remaining(db: Session, user: User, now: dt.datetime | None = None) -> int | None:
    """Runs left from the daily allowance alone (credits are separate).
    ``None`` means unlimited. Never negative."""

    limit = daily_limit(db, user)
    if limit is None or is_unlimited_now(user, now):
        return None
    return max(limit - used_today(db, user.id, now), 0)


def next_free_at(db: Session, user: User, now: dt.datetime | None = None) -> dt.datetime | None:
    """When the daily allowance next gives a run back: the coming midnight,
    when it renews in full. ``None`` while runs remain (or there is no limit
    to run out of)."""

    now = now or utcnow()
    limit = daily_limit(db, user)
    if limit is None or is_unlimited_now(user, now):
        return None
    if used_today(db, user.id, now) < limit:
        return None
    return next_renewal(now)


def has_quota_left(db: Session, user: User, now: dt.datetime | None = None) -> bool:
    remaining = quota_remaining(db, user, now)
    return remaining is None or remaining > 0 or (user.ai_generation_credits or 0) > 0


def record_generation(db: Session, user: User, now: dt.datetime | None = None) -> None:
    """Counts one run. Past the daily allowance it spends a bought credit
    instead; during a bought day pass it counts nothing (those runs must not
    eat into the allowance once the pass ends)."""

    if is_unlimited_now(user, now) and user.role != "superadmin":
        return
    remaining = quota_remaining(db, user, now)
    if remaining is not None and remaining <= 0:
        db.execute(
            update(User)
            .where(User.id == user.id, User.ai_generation_credits > 0)
            .values(ai_generation_credits=User.ai_generation_credits - 1)
        )
        db.expire(user)
        # The run is paid for by the credit, so it isn't also logged against
        # the allowance.
        db.commit()
        return
    db.add(AIGenerationLog(user_id=user.id, created_at=now or utcnow()))
    db.commit()


# What ``reserve`` took, so ``release`` can give exactly that back.
FREE = "free"      # superadmin or a running day pass: nothing to give back
CREDIT = "credit"  # one bought credit


def reserve(db: Session, user: User, now: dt.datetime | None = None) -> str | int | None:
    """Takes one run *before* the engine is called, or returns ``None`` when
    there is none left. Returns what was taken (a log row id, ``CREDIT`` or
    ``FREE``) for ``release``.

    Taking first and checking after is what makes this safe against several
    requests at once: the run is written and committed, then counted in the
    order the rows were written, so of two requests racing for the last run
    exactly one sees itself within the allowance -- the other gives its row
    back and falls through to a credit, which is itself an atomic decrement
    that only one of them can win."""

    now = now or utcnow()
    if is_unlimited_now(user, now) and user.role != "superadmin":
        return FREE
    limit = daily_limit(db, user)
    row = AIGenerationLog(user_id=user.id, created_at=now)
    db.add(row)
    db.commit()
    if limit is None:
        return row.id
    position = db.execute(
        select(func.count(AIGenerationLog.id)).where(
            AIGenerationLog.user_id == user.id,
            AIGenerationLog.created_at >= day_start(now),
            AIGenerationLog.id <= row.id,
        )
    ).scalar_one()
    if position <= limit:
        return row.id

    # Past the daily allowance: this run is paid for by a credit instead, and
    # isn't logged against the allowance.
    db.delete(row)
    spent = db.execute(
        update(User)
        .where(User.id == user.id, User.ai_generation_credits > 0)
        .values(ai_generation_credits=User.ai_generation_credits - 1)
    )
    db.commit()
    db.expire(user)
    return CREDIT if spent.rowcount == 1 else None


def release(db: Session, user: User, taken: str | int | None) -> None:
    """Gives back what ``reserve`` took, for a run that failed before it
    produced anything."""

    if taken is None or taken == FREE:
        return
    if taken == CREDIT:
        db.execute(
            update(User)
            .where(User.id == user.id)
            .values(ai_generation_credits=func.coalesce(User.ai_generation_credits, 0) + 1)
        )
    else:
        row = db.get(AIGenerationLog, taken)
        if row is not None:
            db.delete(row)
    db.commit()
    db.expire(user)
