"""A one-time email telling members online payment is working again.

Sent by hand (scripts/send_payment_back_email.py, or its GitHub Action), never on
a schedule, and only once a checkout can really be started. The safeguards:

* it refuses to send unless online payment is actually on (Hubtel configured and a
  price set) and email is configured -- the message would otherwise be untrue;
* a dry run reports who would be emailed and shows the message, sending nothing;
* each email is recorded in the audit log, so running it again never emails anyone
  twice, and a batch limit plus a pause between sends keeps within the mail
  provider's rate limits (a long list is simply sent over several runs);
* a failed send is not recorded, so the next run retries that person.

Two audiences: every active member ("all"), or only those whose attempt to pay failed
before reaching Hubtel's payment page in the last 30 days ("tried") -- the ones for
whom "nothing was charged, try again" is certainly true.
"""

from __future__ import annotations

import datetime as dt
import logging
import time
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import app_settings, mailer
from app.db.models import AuditLog, Payment, User
from app.payments import service as payments
from app.timeutil import utcnow

logger = logging.getLogger(__name__)

ACTION = "email.payment_back"
AUDIENCES = ("all", "tried")
DEFAULT_LIMIT = 100
SECONDS_BETWEEN_SENDS = 0.6   # Resend's default is two requests a second
TRIED_WINDOW = dt.timedelta(days=30)


@dataclass
class Result:
    refused: str | None = None            # why nothing was sent, when it is a refusal
    audience: str = "all"
    total: int = 0                        # everyone the audience covers who hasn't been emailed yet
    batch: list[str] = field(default_factory=list)   # addresses in this run's batch
    sent: int = 0
    failed: int = 0
    subject: str = ""
    body: str = ""

    @property
    def remaining(self) -> int:
        return max(self.total - self.sent, 0)


def message(site_url: str, whatsapp: str | None = None, price_label: str | None = None, name: str | None = None) -> tuple[str, str]:
    """Subject and plain-text body."""

    greeting = f"Hi {name.split()[0]}," if name and name.strip() else "Hi,"
    price = f"Access is {price_label}.\n\n" if price_label else ""
    contact = (
        f"If anything goes wrong, message us on WhatsApp ({mailer.format_whatsapp(whatsapp)}) and we'll sort it out.\n\n"
        if whatsapp else "If anything goes wrong, reply to this email and we'll sort it out.\n\n"
    )
    body = (
        f"{greeting}\n\n"
        "Online payment is working again. You can pay with mobile money or card from the Access page, "
        "and your access starts as soon as the payment is confirmed.\n\n"
        f"{price}"
        "If you saw an error when you tried to pay, you weren't charged for that attempt -- please try again.\n\n"
        f"Pay here: {site_url.rstrip('/')}/app/access\n\n"
        f"{contact}"
        "Socca Intelligence\n"
    )
    return "Online payment is back on Socca Intelligence", body


def already_emailed(db: Session) -> set[int]:
    return {
        uid for uid in db.execute(select(AuditLog.target_user_id).where(AuditLog.action == ACTION)).scalars()
        if uid is not None
    }


def audience_users(db: Session, which: str, now: dt.datetime | None = None) -> list[User]:
    """Active members in ``which`` who haven't had this email yet, oldest account first."""

    if which not in AUDIENCES:
        raise ValueError(f"audience must be one of {AUDIENCES}")
    now = now or utcnow()
    query = select(User).where(User.status == "active", User.role != "superadmin")
    if which == "tried":
        # An attempt that failed before Hubtel gave a payment page (no checkout id): certainly not charged.
        tried = select(Payment.user_id).where(
            Payment.status == "failed", Payment.checkout_id.is_(None), Payment.created_at >= now - TRIED_WINDOW,
            Payment.user_id.is_not(None),
        )
        query = query.where(User.id.in_(tried))
    done = already_emailed(db)
    return [u for u in db.execute(query.order_by(User.id)).scalars() if u.id not in done]


def send(
    db: Session, *, audience: str = "all", limit: int = DEFAULT_LIMIT, dry_run: bool = True,
    pause: float = SECONDS_BETWEEN_SENDS, now: dt.datetime | None = None,
) -> Result:
    result = Result(audience=audience)
    if not payments.options(db)["enabled"]:
        result.refused = "Online payment isn't enabled (Settings -> Payments / Access price) -- nothing to announce."
        return result
    if not mailer.is_configured(db):
        result.refused = "Email isn't configured (Settings -> Email)."
        return result
    site_url = str(app_settings.get_value(db, "public_site_url") or "")
    if not site_url:
        result.refused = "Settings -> Access has no public site URL, so there is no link to put in the email."
        return result

    whatsapp = str(app_settings.get_value(db, "contact_whatsapp") or "") or None
    price_label = app_settings.price_display(app_settings.all_values(db))[0] or None
    result.subject, result.body = message(site_url, whatsapp, price_label)

    users = audience_users(db, audience, now)
    result.total = len(users)
    batch = users[: max(0, limit)]
    result.batch = [u.email for u in batch]
    if dry_run:
        return result

    for i, user in enumerate(batch):
        subject, body = message(site_url, whatsapp, price_label, user.name)
        outcome = mailer.send_email(user.email, subject, body, db)
        if outcome.sent:
            result.sent += 1
            db.add(AuditLog(
                actor_user_id=None, actor_email=None, action=ACTION, target_user_id=user.id,
                detail={"audience": audience},
            ))
            db.commit()  # recorded now, so an interrupted run never repeats this person
        else:
            result.failed += 1
            logger.warning("payment-back email to %s failed: %s", user.email, outcome.error)
        if pause and i < len(batch) - 1:
            time.sleep(pause)
    return result
