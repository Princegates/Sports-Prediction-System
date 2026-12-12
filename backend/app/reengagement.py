"""The "come back" reminder: an email an admin sends, from Admin -> Users, to members who haven't used the site in
a week or more. Nothing sends it on a schedule -- only the admin's button (routes_admin /reminders).

Who gets it (``audience``): an active member account (not an admin) with a confirmed email, not on a self-set
break, that hasn't switched these reminders off (Profile -> Email, User.notify_reminders), whose last sign-in or use
of the product (the Activity Log) is INACTIVE_DAYS or more ago -- an account that has never done anything counts
from when it was made -- and that wasn't sent this reminder in the last MIN_GAP_DAYS. Each send is recorded in the
Activity Log ("reminder.sent", the member as target), which is what the gap is measured from.

The emails go out after the admin's request has been answered (there can be hundreds), one run at a time.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app import activity, app_settings, mailer, scheduler_lease
from app.db.models import AuditLog, User
from app.timeutil import utcnow

logger = logging.getLogger(__name__)

INACTIVE_DAYS = 7
MIN_GAP_DAYS = 14
SENT_ACTION = "reminder.sent"
RUN_LEASE = "reminders_send"
RUN_LEASE_TTL = dt.timedelta(minutes=30)
ACTIVE_ACTIONS = frozenset({"account.login"}) | activity.USAGE_ACTIONS


def audience(db: Session, *, now: dt.datetime | None = None) -> list[User]:
    """The members the reminder would go to right now (see the module docstring)."""

    now = now or utcnow()
    quiet_since = now - dt.timedelta(days=INACTIVE_DAYS)
    last_seen = (
        select(AuditLog.actor_user_id.label("user_id"), func.max(AuditLog.created_at).label("at"))
        .where(AuditLog.action.in_(sorted(ACTIVE_ACTIONS)), AuditLog.actor_user_id.is_not(None))
        .group_by(AuditLog.actor_user_id)
        .subquery()
    )
    recently_reminded = (
        select(AuditLog.target_user_id)
        .where(AuditLog.action == SENT_ACTION, AuditLog.created_at >= now - dt.timedelta(days=MIN_GAP_DAYS),
               AuditLog.target_user_id.is_not(None))
    )
    rows = db.execute(
        select(User)
        .outerjoin(last_seen, last_seen.c.user_id == User.id)
        .where(
            User.status == "active",
            User.role == "user",
            User.email_verified_at.is_not(None),
            User.notify_reminders.is_not(False),
            or_(User.paused_until.is_(None), User.paused_until <= now),
            func.coalesce(last_seen.c.at, User.created_at) <= quiet_since,
            User.id.notin_(recently_reminded),
        )
        .order_by(User.id)
    ).scalars()
    return list(rows)


def _todays_picks(db: Session) -> list[str]:
    from app.api.routes_public import free_picks  # the home page's own free picks

    lines = []
    for pick in free_picks(db):
        if pick.status != "upcoming":
            continue
        f = pick.fixture
        lines.append(f"{f.home_team} vs {f.away_team} -- {pick.label} ({round(pick.probability * 100)}% likely)")
    return lines


@dataclass(frozen=True)
class Preview:
    count: int
    sample: list[str]
    subject: str
    body: str


def preview(db: Session) -> Preview:
    from app.api.routes_public import telegram_channel_url

    people = audience(db)
    config = mailer.resolve_config(db)
    telegram = telegram_channel_url(str(app_settings.get_value(db, "telegram_channel") or "")) or None
    subject, body = mailer.comeback_message(people[0].name if people else "Kofi", _todays_picks(db),
                                            config.site_url or None, telegram)
    return Preview(count=len(people), sample=[u.email for u in people[:10]], subject=subject, body=body)


def start(db: Session) -> bool:
    """Takes the one-run-at-a-time lease; False when a run is already going."""

    return scheduler_lease.acquire(db, RUN_LEASE, RUN_LEASE_TTL, holder="reminders")


def send_all(session_factory, admin_id: int, admin_email: str) -> tuple[int, int]:
    """Emails everyone in the audience, records each send, and releases the run. Returns (sent, failed). Runs after
    the admin's request has been answered, with its own database session."""

    from app.api.routes_public import telegram_channel_url

    db = session_factory()
    sent = failed = 0
    try:
        people = audience(db)
        config = mailer.resolve_config(db)
        telegram = telegram_channel_url(str(app_settings.get_value(db, "telegram_channel") or "")) or None
        picks = _todays_picks(db)
        for user in people:
            subject, body = mailer.comeback_message(user.name, picks, config.site_url or None, telegram)
            result = mailer.send_email(user.email, subject, body, db=db)
            if result.sent:
                sent += 1
                db.add(AuditLog(actor_user_id=admin_id, actor_email=admin_email, action=SENT_ACTION,
                                target_user_id=user.id, detail=None))
                db.commit()
            else:
                failed += 1
                logger.warning("Reminder to user %s not sent: %s", user.id, result.error)
        db.add(AuditLog(actor_user_id=admin_id, actor_email=admin_email, action="admin.reminders_sent",
                        detail={"sent": sent, "failed": failed, "audience": len(people)}))
        db.commit()
        return sent, failed
    except Exception:  # noqa: BLE001 -- runs after the response: log it, never crash the worker
        db.rollback()
        logger.warning("Reminder run failed after %d sent", sent, exc_info=True)
        return sent, failed
    finally:
        try:
            from app.db.models import SchedulerLease
            db.query(SchedulerLease).filter(SchedulerLease.name == RUN_LEASE).delete()
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
        db.close()
