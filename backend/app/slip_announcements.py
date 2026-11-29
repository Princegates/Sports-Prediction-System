"""Email members when an admin posts a slip, at most N a day.

Posting a slip queues one SlipAnnouncement row per member who should hear
about it: every active account that hasn't turned picks emails off (Profile
-> Email preferences, the same switch the weekly picks email uses), never the
admin who posted it, in a random order so the same members aren't always
first. A background loop (app.main) then sends at most
``slip_email_daily_limit`` emails a day (default 50; the day turns at
midnight UTC, Ghana time), so a long member list goes out in daily batches
rather than all at once -- most mail plans cap sends per day.

A member with several slips waiting gets one email naming all of them. A
slip that has kicked off or settled before a member's turn comes is skipped
for them: an email about a slip they can no longer use is noise.

Like the weekly email, the message points back to the site and never carries
the legs or the booking code: those are the product, behind the login.

Gates: Settings -> Email -> "Email members when a slip is posted"
(slip_posted_email_enabled), and email being configured. A failed send is
marked failed and counted against the day, never retried in a loop.
"""

from __future__ import annotations

import datetime as dt
import logging
import random
import time
from collections import defaultdict

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import app_settings, mailer
from app.db.models import AdminPick, AuditLog, Match, SlipAnnouncement, User
from app.timeutil import utcnow

logger = logging.getLogger(__name__)

# Resend's default limit is two requests a second; SMTP relays throttle too.
SECONDS_BETWEEN_SENDS = 0.6
# How often the background loop looks for queued emails it may send today.
SEND_INTERVAL_SECONDS = 600.0


def enabled(db: Session) -> bool:
    return bool(app_settings.get_value(db, "slip_posted_email_enabled")) and mailer.is_configured(db)


def queue_slip(db: Session, pick: AdminPick, poster_id: int | None, *, rng: random.Random | None = None) -> int:
    """Queue the announcement of ``pick`` for every member who should get it.
    Returns how many were queued. Commits."""

    if not enabled(db):
        return 0
    rng = rng or random.Random()
    query = select(User.id).where(User.status == "active", User.notify_weekly_picks.is_(True))
    if poster_id is not None:
        query = query.where(User.id != poster_id)
    already = set(db.execute(
        select(SlipAnnouncement.user_id).where(SlipAnnouncement.admin_pick_id == pick.id)
    ).scalars())
    queued = 0
    for user_id in db.execute(query).scalars():
        if user_id in already:
            continue
        db.add(SlipAnnouncement(admin_pick_id=pick.id, user_id=user_id, position=rng.randrange(1_000_000)))
        queued += 1
    db.commit()
    return queued


def _day_start(now: dt.datetime) -> dt.datetime:
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _still_worth_sending(db: Session, pick: AdminPick | None, now: dt.datetime) -> bool:
    if pick is None or pick.result != "pending":
        return False
    match_ids = [leg.get("match_id") for leg in (pick.legs or []) if leg.get("match_id")]
    if not match_ids:
        return False
    first = db.execute(select(func.min(Match.date)).where(Match.id.in_(match_ids))).scalar_one_or_none()
    return first is not None and first > now


def send_due(db: Session, *, now: dt.datetime | None = None, pause: float = SECONDS_BETWEEN_SENDS) -> tuple[int, int]:
    """Send as many queued announcements as today's limit allows: (sent, failed)."""

    if not enabled(db):
        return 0, 0
    now = now or utcnow()
    limit = int(app_settings.get_value(db, "slip_email_daily_limit") or 0)
    used_today = db.execute(
        select(func.count(func.distinct(SlipAnnouncement.user_id))).where(
            SlipAnnouncement.attempted_at >= _day_start(now), SlipAnnouncement.status.in_(("sent", "failed"))
        )
    ).scalar() or 0
    budget = limit - used_today
    if budget <= 0:
        return 0, 0

    queued = list(db.execute(
        select(SlipAnnouncement).where(SlipAnnouncement.status == "queued")
        .order_by(SlipAnnouncement.queued_at, SlipAnnouncement.position)
    ).scalars())
    if not queued:
        return 0, 0

    # Drop what is no longer worth an email before spending the day's budget.
    picks: dict[int, AdminPick | None] = {}
    worth: dict[int, bool] = {}
    for row in queued:
        if row.admin_pick_id not in worth:
            picks[row.admin_pick_id] = db.get(AdminPick, row.admin_pick_id)
            worth[row.admin_pick_id] = _still_worth_sending(db, picks[row.admin_pick_id], now)
    for row in queued:
        if not worth[row.admin_pick_id]:
            row.status = "skipped"
    db.commit()

    by_user: dict[int, list[SlipAnnouncement]] = defaultdict(list)
    for row in queued:
        if row.status == "queued":
            by_user[row.user_id].append(row)  # keeps queue order: first queued user first

    site_url = str(app_settings.get_value(db, "public_site_url") or "") or None
    sent = failed = 0
    for i, (user_id, rows) in enumerate(list(by_user.items())[:budget]):
        user = db.get(User, user_id)
        if user is None or user.status != "active" or not user.notify_weekly_picks:
            for row in rows:
                row.status = "skipped"
            db.commit()
            continue
        if i and pause:
            time.sleep(pause)
        slips = [(picks[r.admin_pick_id].label or "A new slip", len(picks[r.admin_pick_id].legs or [])) for r in rows]
        subject, body = mailer.slip_posted_message(slips, site_url)
        try:
            result = mailer.send_email(user.email, subject, body, db)
        except mailer.EmailNotConfigured:
            break
        for row in rows:
            row.status = "sent" if result.sent else "failed"
            row.attempted_at = now
        db.commit()
        sent, failed = sent + result.sent, failed + (not result.sent)

    if sent or failed:
        db.add(AuditLog(action="admin_pick.announced", detail={"sent": sent, "failed": failed,
                                                                "left_in_queue": max(0, len(by_user) - budget)}))
        db.commit()
        logger.info("Slip announcements: %s sent, %s failed, daily limit %s", sent, failed, limit)
    return sent, failed


def queue_and_send(pick_id: int, poster_id: int | None) -> None:
    """Background task for the posting request: queue, then send today's share
    straight away instead of waiting for the loop's next turn. Opens its own
    session: the request's has closed by now."""

    from app.db.session import SessionLocal

    with SessionLocal() as db:
        try:
            pick = db.get(AdminPick, pick_id)
            if pick is not None and queue_slip(db, pick, poster_id):
                send_due(db)
        except Exception:  # noqa: BLE001 -- a background job must never crash the worker
            logger.exception("Announcing slip %s failed", pick_id)
