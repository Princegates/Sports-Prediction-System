"""The "new winning slip" email an admin sends from Admin -> Winning slips, about one published slip, to the members
who have used the site lately. Nothing sends it on its own -- only the admin's "Notify members" button.

Who gets it (``audience``): an active member account (not an admin) with a confirmed email, not on a self-set break,
that hasn't switched picks emails off (Profile -> Email, User.notify_weekly_picks), whose last sign-in or use of the
product (the Activity Log) is within the last ACTIVE_DAYS, and that hasn't already been emailed about this slip. Each
send is recorded in the Activity Log ("winning_slip.notified", the member as target), which is what stops a second
press from emailing anyone twice.

The emails go out after the admin's request has been answered, one run at a time.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app import app_settings, mailer, scheduler_lease
from app.db.models import AuditLog, SchedulerLease, User, WinningSlip
from app.reengagement import ACTIVE_ACTIONS
from app.timeutil import utcnow

logger = logging.getLogger(__name__)

ACTIVE_DAYS = 14
SENT_ACTION = "winning_slip.notified"
RUN_LEASE = "winning_slip_notify"
RUN_LEASE_TTL = dt.timedelta(minutes=30)


def _already_told(db: Session, slip_id: int) -> set[int]:
    rows = db.execute(
        select(AuditLog.target_user_id, AuditLog.detail).where(AuditLog.action == SENT_ACTION,
                                                               AuditLog.target_user_id.is_not(None))
    ).all()
    return {user_id for user_id, detail in rows if (detail or {}).get("winning_slip_id") == slip_id}


def audience(db: Session, slip_id: int, *, now: dt.datetime | None = None) -> list[User]:
    """The members the email about ``slip_id`` would go to right now (see the module docstring)."""

    now = now or utcnow()
    last_seen = (
        select(AuditLog.actor_user_id.label("user_id"), func.max(AuditLog.created_at).label("at"))
        .where(AuditLog.action.in_(sorted(ACTIVE_ACTIONS)), AuditLog.actor_user_id.is_not(None))
        .group_by(AuditLog.actor_user_id)
        .subquery()
    )
    rows = db.execute(
        select(User)
        .join(last_seen, last_seen.c.user_id == User.id)
        .where(
            User.status == "active",
            User.role == "user",
            User.email_verified_at.is_not(None),
            User.notify_weekly_picks.is_not(False),
            or_(User.paused_until.is_(None), User.paused_until <= now),
            last_seen.c.at >= now - dt.timedelta(days=ACTIVE_DAYS),
        )
        .order_by(User.id)
    ).scalars()
    told = _already_told(db, slip_id)
    return [u for u in rows if u.id not in told]


def _message(db: Session, slip: WinningSlip, name: str | None) -> tuple[str, str]:
    from app.api.routes_public import telegram_channel_url

    config = mailer.resolve_config(db)
    telegram = telegram_channel_url(str(app_settings.get_value(db, "telegram_channel") or "")) or None
    return mailer.winning_slip_message(name, slip.caption or "", slip.won_on, config.site_url or None, telegram)


@dataclass(frozen=True)
class Preview:
    count: int
    sample: list[str]
    subject: str
    body: str


def preview(db: Session, slip: WinningSlip) -> Preview:
    people = audience(db, slip.id)
    subject, body = _message(db, slip, people[0].name if people else "Kofi")
    return Preview(count=len(people), sample=[u.email for u in people[:10]], subject=subject, body=body)


def start(db: Session) -> bool:
    """Takes the one-run-at-a-time lease; False when a run is already going."""

    return scheduler_lease.acquire(db, RUN_LEASE, RUN_LEASE_TTL, holder="winning_slip_notify")


def send_all(session_factory, slip_id: int, admin_id: int, admin_email: str) -> tuple[int, int]:
    """Emails everyone in the audience about ``slip_id``, records each send, and releases the run. Returns
    (sent, failed). Runs after the admin's request has been answered, with its own database session."""

    db = session_factory()
    sent = failed = 0
    try:
        slip = db.get(WinningSlip, slip_id)
        if slip is None or not slip.published:
            return 0, 0
        people = audience(db, slip_id)
        for user in people:
            subject, body = _message(db, slip, user.name)
            result = mailer.send_email(user.email, subject, body, db=db)
            if result.sent:
                sent += 1
                db.add(AuditLog(actor_user_id=admin_id, actor_email=admin_email, action=SENT_ACTION,
                                target_user_id=user.id, detail={"winning_slip_id": slip_id}))
                db.commit()
            else:
                failed += 1
                logger.warning("Winning slip email to user %s not sent: %s", user.id, result.error)
        db.add(AuditLog(actor_user_id=admin_id, actor_email=admin_email, action="admin.winning_slip_notified",
                        detail={"winning_slip_id": slip_id, "sent": sent, "failed": failed, "audience": len(people)}))
        db.commit()
        return sent, failed
    except Exception:  # noqa: BLE001 -- runs after the response: log it, never crash the worker
        db.rollback()
        logger.warning("Winning slip email run failed after %d sent", sent, exc_info=True)
        return sent, failed
    finally:
        try:
            db.query(SchedulerLease).filter(SchedulerLease.name == RUN_LEASE).delete()
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
        db.close()
