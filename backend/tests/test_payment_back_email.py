"""The one-time "online payment is back" email: only when payment really is on, never twice to anyone."""

from __future__ import annotations

import datetime as dt

import pytest

from app import app_settings, mailer, payment_back_email
from app.db.models import AuditLog, Payment, User
from app.timeutil import utcnow
from tests.test_admin_picks import _make_user
from tests.test_payments import configured  # noqa: F401  (Hubtel on, a price, the site URL)


@pytest.fixture()
def outbox(monkeypatch):
    sent: list[tuple[str, str, str]] = []
    monkeypatch.setattr(mailer, "is_configured", lambda db=None: True)
    monkeypatch.setattr(
        mailer, "send_email",
        lambda to, subject, body, db=None: (sent.append((to, subject, body)), mailer.SendResult(sent=True))[1],
    )
    return sent


@pytest.fixture()
def members(db_session):
    made = [_make_user(db_session, f"member{i}@example.com") for i in range(5)]
    gone = _make_user(db_session, "gone@example.com")
    gone.status = "suspended"
    _make_user(db_session, "boss@example.com", role="superadmin")
    db_session.commit()
    return made


def _send(db, **kw):
    kw.setdefault("pause", 0.0)
    return payment_back_email.send(db, **kw)


# --- the safeguards --------------------------------------------------------------------------


def test_it_refuses_when_online_payment_isnt_on(db_session, members, outbox):
    result = _send(db_session, dry_run=False)
    assert result.refused and "isn't enabled" in result.refused
    assert outbox == []


def test_it_refuses_when_email_isnt_configured(db_session, members, configured, monkeypatch):
    monkeypatch.setattr(mailer, "is_configured", lambda db=None: False)
    result = _send(db_session, dry_run=False)
    assert result.refused and "Email" in result.refused


def test_it_refuses_without_a_site_link(db_session, members, configured, outbox):
    app_settings.set_values(db_session, {"public_site_url": ""})
    # Checkout itself needs the site URL, so payment counts as off; either way nothing is sent.
    assert _send(db_session, dry_run=False).refused and outbox == []


def test_a_dry_run_shows_the_message_and_sends_nothing(db_session, members, configured, outbox):
    result = _send(db_session, dry_run=True)
    assert result.refused is None and outbox == []
    assert result.total == 5 and len(result.batch) == 5
    assert "https://example.test/app/access" in result.body and "GH₵20 for 5 days" in result.body
    assert db_session.query(AuditLog).filter_by(action=payment_back_email.ACTION).count() == 0


# --- sending ------------------------------------------------------------------------------------


def test_it_emails_active_members_only_and_never_twice(db_session, members, configured, outbox):
    first = _send(db_session, dry_run=False)
    assert first.sent == 5 and first.failed == 0
    assert {to for to, _, _ in outbox} == {m.email for m in members}   # not the suspended, not the superadmin
    assert all(subject == "Online payment is back on Socca Intelligence" for _, subject, _ in outbox)

    again = _send(db_session, dry_run=False)
    assert again.sent == 0 and again.total == 0
    assert len(outbox) == 5


def test_a_long_list_goes_in_batches_without_repeats(db_session, members, configured, outbox):
    one = _send(db_session, dry_run=False, limit=2)
    assert (one.sent, one.remaining) == (2, 3)
    two = _send(db_session, dry_run=False, limit=10)
    assert two.sent == 3 and two.remaining == 0
    assert len({to for to, _, _ in outbox}) == 5 == len(outbox)


def test_a_failed_send_is_retried_next_time_not_recorded(db_session, members, configured, monkeypatch):
    monkeypatch.setattr(mailer, "is_configured", lambda db=None: True)
    monkeypatch.setattr(mailer, "send_email", lambda *a, **k: mailer.SendResult(sent=False, error="bounced"))
    failed = _send(db_session, dry_run=False)
    assert failed.sent == 0 and failed.failed == 5
    assert db_session.query(AuditLog).filter_by(action=payment_back_email.ACTION).count() == 0
    assert _send(db_session, dry_run=True).total == 5  # all still to send


def test_the_email_is_personal_plain_and_says_nothing_untrue(db_session, members, configured, outbox):
    _send(db_session, dry_run=False, limit=1)
    _, _, body = outbox[0]
    assert body.startswith("Hi ") and "https://example.test/app/access" in body
    assert "weren't charged for that attempt" in body
    assert "claude" not in body.lower()


# --- the audiences --------------------------------------------------------------------------------


def _payment(db, user, *, status, checkout_id=None, days_ago=1):
    db.add(Payment(
        user_id=user.id, product="access", client_reference=f"ref-{user.id}-{status}-{days_ago}-{checkout_id}",
        amount=20, access_days=5, status=status, checkout_id=checkout_id,
        created_at=utcnow() - dt.timedelta(days=days_ago),
    ))
    db.commit()


def test_the_tried_audience_is_only_attempts_that_never_reached_hubtels_page(db_session, members, configured, outbox):
    failed_to_start, reached_page, long_ago, completed, pending = members
    _payment(db_session, failed_to_start, status="failed")                           # Hubtel refused to start it
    _payment(db_session, reached_page, status="failed", checkout_id="CHK1")          # reached the page: may have paid
    _payment(db_session, long_ago, status="failed", days_ago=45)                     # outside the window
    _payment(db_session, completed, status="completed", checkout_id="CHK2")
    _payment(db_session, pending, status="pending", checkout_id="CHK3")

    result = _send(db_session, dry_run=False, audience="tried")
    assert [to for to, _, _ in outbox] == [failed_to_start.email]
    assert result.sent == 1


def test_an_unknown_audience_is_an_error(db_session, members, configured):
    with pytest.raises(ValueError):
        payment_back_email.audience_users(db_session, "everyone")
