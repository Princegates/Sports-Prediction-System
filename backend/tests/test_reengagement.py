"""The "come back" reminder (app.reengagement): sent only when the admin presses send, only to members quiet for a
week or more, at most once a fortnight each, never to anyone who switched it off, is on a break, or hasn't
confirmed their email."""

from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from app import mailer, reengagement
from app.db.models import AuditLog, User
from app.main import app
from app.timeutil import utcnow
from tests.test_admin_hardening import _headers, _make_user

client = TestClient(app)


def _member(db, email, *, days_old=30, verified=True, **fields) -> User:
    user = _make_user(db, email)
    user.created_at = utcnow() - dt.timedelta(days=days_old)
    user.email_verified_at = utcnow() - dt.timedelta(days=days_old) if verified else None
    for key, value in fields.items():
        setattr(user, key, value)
    db.commit()
    return user


def _seen(db, user, days_ago, action="account.login"):
    db.add(AuditLog(actor_user_id=user.id, actor_email=user.email, action=action,
                    created_at=utcnow() - dt.timedelta(days=days_ago)))
    db.commit()


def _reminded(db, user, days_ago):
    db.add(AuditLog(actor_user_id=None, action=reengagement.SENT_ACTION, target_user_id=user.id,
                    created_at=utcnow() - dt.timedelta(days=days_ago)))
    db.commit()


@pytest.fixture()
def members(db_session):
    m = {}
    m["quiet"] = _member(db_session, "quiet@example.com")
    _seen(db_session, m["quiet"], 9)
    m["recent"] = _member(db_session, "recent@example.com")
    _seen(db_session, m["recent"], 2)
    m["used_slips"] = _member(db_session, "slips@example.com")  # signed in long ago, but built a slip yesterday
    _seen(db_session, m["used_slips"], 20)
    _seen(db_session, m["used_slips"], 1, action="ai_generation.search")
    m["never"] = _member(db_session, "never@example.com", days_old=10)  # never did anything, 10 days old
    m["new"] = _member(db_session, "new@example.com", days_old=3)
    m["unverified"] = _member(db_session, "unverified@example.com", verified=False)
    m["opted_out"] = _member(db_session, "optout@example.com", notify_reminders=False)
    m["on_break"] = _member(db_session, "break@example.com", paused_until=utcnow() + dt.timedelta(days=5))
    m["suspended"] = _member(db_session, "suspended@example.com", status="suspended")
    m["admin"] = _make_user(db_session, "boss@example.com", role="superadmin")
    m["reminded_lately"] = _member(db_session, "lately@example.com")
    _reminded(db_session, m["reminded_lately"], 5)
    m["reminded_long_ago"] = _member(db_session, "longago@example.com")
    _reminded(db_session, m["reminded_long_ago"], 20)
    return m


def test_only_members_quiet_for_a_week_who_can_be_emailed_are_reminded(db_session, members):
    got = {u.email for u in reengagement.audience(db_session)}
    assert got == {"quiet@example.com", "never@example.com", "longago@example.com"}


def test_the_admin_sees_who_it_would_reach_and_the_email_first(db_session, members, monkeypatch):
    monkeypatch.setattr(reengagement, "_todays_picks", lambda db: ["Arsenal FC vs AFC Bournemouth -- Arsenal to win (78% likely)"])
    res = client.get("/api/admin/reminders/preview", headers=_headers(members["admin"]))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["count"] == 3 and body["inactive_days"] == 7 and body["gap_days"] == 14
    assert "Arsenal to win" in body["body"] and "Profile -> Email" in body["body"] and "18+" in body["body"]
    member = client.get("/api/admin/reminders/preview", headers=_headers(members["quiet"]))
    assert member.status_code == 403


def test_pressing_send_emails_them_once_and_records_it(db_session, members, monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(mailer, "is_configured", lambda db=None: True)
    monkeypatch.setattr(mailer, "send_email",
                        lambda to, subject, body, db=None: sent.append(to) or mailer.SendResult(sent=True))
    monkeypatch.setattr(reengagement, "_todays_picks", lambda db: [])

    res = client.post("/api/admin/reminders/send", headers=_headers(members["admin"]))
    assert res.status_code == 200 and res.json() == {"queued": 3}
    assert sorted(sent) == ["longago@example.com", "never@example.com", "quiet@example.com"]
    db_session.expire_all()
    logged = db_session.query(AuditLog).filter(AuditLog.action == reengagement.SENT_ACTION,
                                               AuditLog.created_at >= utcnow() - dt.timedelta(minutes=5)).count()
    assert logged == 3

    # Pressing it again straight away sends nothing: each was just reminded.
    again = client.post("/api/admin/reminders/send", headers=_headers(members["admin"]))
    assert again.json() == {"queued": 0} and len(sent) == 3


def test_nothing_is_sent_without_email_set_up(db_session, members, monkeypatch):
    monkeypatch.setattr(mailer, "is_configured", lambda db=None: False)
    res = client.post("/api/admin/reminders/send", headers=_headers(members["admin"]))
    assert res.status_code == 400


def test_a_member_can_switch_the_reminders_off(db_session, members):
    res = client.patch("/api/auth/preferences", json={"notify_reminders": False}, headers=_headers(members["quiet"]))
    assert res.status_code == 200 and res.json()["notify_reminders"] is False
    assert "quiet@example.com" not in {u.email for u in reengagement.audience(db_session)}
