"""A new winning slip: every member gets a pop-up for it once and a Dashboard banner until they open it
(app.winning_slips.new_for), and the admin can email the members who used the site in the last 14 days
(app.winning_slip_notify) -- once per slip, never to anyone who switched picks emails off."""

from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from app import mailer, winning_slip_notify
from app.db.models import AuditLog, WinningSlip
from app.main import app
from app.timeutil import utcnow
from tests.test_admin_hardening import _headers, _make_user
from tests.test_reengagement import _member, _seen

client = TestClient(app)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def _slip(db, *, days_ago=0, published=True, caption="5 odds landed") -> WinningSlip:
    slip = WinningSlip(image=PNG, content_type="image/png", caption=caption, published=published,
                       created_at=utcnow() - dt.timedelta(days=days_ago))
    db.add(slip)
    db.commit()
    return slip


def _new(user):
    res = client.get("/api/winning-slips/new", headers=_headers(user))
    assert res.status_code == 200, res.text
    return res.json()


# --- the pop-up and the banner ------------------------------------------------------------------------------------

def test_a_member_gets_the_pop_up_once_and_the_banner_until_they_open_it(db_session):
    member = _member(db_session, "fan@example.com")
    slip = _slip(db_session)

    first = _new(member)
    assert first["slip"]["id"] == slip.id and first["show_popup"] is True

    # Closed the pop-up with "Later": no more pop-up, but the banner stays.
    assert client.post(f"/api/winning-slips/{slip.id}/popup-shown", headers=_headers(member)).status_code == 200
    later = _new(member)
    assert later["slip"]["id"] == slip.id and later["show_popup"] is False

    # Opened it: nothing more until the next slip.
    assert client.post(f"/api/winning-slips/{slip.id}/seen", headers=_headers(member)).status_code == 200
    assert _new(member) == {"slip": None, "show_popup": False}

    newer = _slip(db_session, caption="12 odds")
    again = _new(member)
    assert again["slip"]["id"] == newer.id and again["show_popup"] is True


def test_every_member_sees_the_new_slip_on_their_own(db_session):
    a, b = _member(db_session, "a@example.com"), _member(db_session, "b@example.com")
    slip = _slip(db_session)
    client.post(f"/api/winning-slips/{slip.id}/seen", headers=_headers(a))
    assert _new(a)["slip"] is None
    assert _new(b)["slip"]["id"] == slip.id and _new(b)["show_popup"] is True


def test_an_old_or_hidden_slip_never_pops_up(db_session):
    member = _member(db_session, "fan@example.com")
    _slip(db_session, days_ago=20)
    hidden = _slip(db_session, published=False)
    assert _new(member) == {"slip": None, "show_popup": False}
    assert client.post(f"/api/winning-slips/{hidden.id}/seen", headers=_headers(member)).status_code == 404


def test_signing_in_is_needed(db_session):
    _slip(db_session)
    assert client.get("/api/winning-slips/new").status_code == 401


# --- the email ----------------------------------------------------------------------------------------------------

@pytest.fixture()
def members(db_session):
    m = {}
    m["active"] = _member(db_session, "active@example.com")
    _seen(db_session, m["active"], 3)
    m["used_slips"] = _member(db_session, "slips@example.com")  # built a slip 10 days ago
    _seen(db_session, m["used_slips"], 10, action="ai_generation.search")
    m["quiet"] = _member(db_session, "quiet@example.com")  # last here 20 days ago
    _seen(db_session, m["quiet"], 20)
    m["never"] = _member(db_session, "never@example.com", days_old=3)  # never did anything
    m["opted_out"] = _member(db_session, "optout@example.com", notify_weekly_picks=False)
    _seen(db_session, m["opted_out"], 1)
    m["unverified"] = _member(db_session, "unverified@example.com", verified=False)
    _seen(db_session, m["unverified"], 1)
    m["suspended"] = _member(db_session, "suspended@example.com", status="suspended")
    _seen(db_session, m["suspended"], 1)
    m["admin"] = _make_user(db_session, "boss@example.com", role="superadmin")
    _seen(db_session, m["admin"], 1)
    return m


def test_only_members_active_in_the_last_14_days_are_emailed(db_session, members):
    slip = _slip(db_session)
    got = {u.email for u in winning_slip_notify.audience(db_session, slip.id)}
    assert got == {"active@example.com", "slips@example.com"}


def test_the_admin_sees_who_it_would_reach_and_the_email_first(db_session, members):
    slip = _slip(db_session, caption="Sunday 7 odds")
    res = client.get(f"/api/admin/winning-slips/{slip.id}/notify-preview", headers=_headers(members["admin"]))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["count"] == 2 and body["active_days"] == 14
    assert "Sunday 7 odds" in body["body"] and "Profile -> Email" in body["body"] and "18+" in body["body"]
    assert client.get(f"/api/admin/winning-slips/{slip.id}/notify-preview",
                      headers=_headers(members["active"])).status_code == 403


def test_pressing_notify_emails_each_member_once_per_slip(db_session, members, monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(mailer, "is_configured", lambda db=None: True)
    monkeypatch.setattr(mailer, "send_email",
                        lambda to, subject, body, db=None: sent.append(to) or mailer.SendResult(sent=True))
    slip = _slip(db_session)

    res = client.post(f"/api/admin/winning-slips/{slip.id}/notify", headers=_headers(members["admin"]))
    assert res.status_code == 200 and res.json() == {"queued": 2}
    assert sorted(sent) == ["active@example.com", "slips@example.com"]
    db_session.expire_all()
    assert db_session.query(AuditLog).filter(AuditLog.action == winning_slip_notify.SENT_ACTION).count() == 2

    # Pressing it again sends nothing; a newer slip can be announced to the same members.
    again = client.post(f"/api/admin/winning-slips/{slip.id}/notify", headers=_headers(members["admin"]))
    assert again.json() == {"queued": 0} and len(sent) == 2
    newer = _slip(db_session, caption="12 odds")
    third = client.post(f"/api/admin/winning-slips/{newer.id}/notify", headers=_headers(members["admin"]))
    assert third.json() == {"queued": 2} and len(sent) == 4


def test_a_hidden_slip_cant_be_announced_and_email_must_be_set_up(db_session, members, monkeypatch):
    monkeypatch.setattr(mailer, "is_configured", lambda db=None: True)
    hidden = _slip(db_session, published=False)
    assert client.post(f"/api/admin/winning-slips/{hidden.id}/notify",
                       headers=_headers(members["admin"])).status_code == 400
    monkeypatch.setattr(mailer, "is_configured", lambda db=None: False)
    live = _slip(db_session)
    assert client.post(f"/api/admin/winning-slips/{live.id}/notify",
                       headers=_headers(members["admin"])).status_code == 400
