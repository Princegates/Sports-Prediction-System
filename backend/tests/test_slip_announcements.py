"""Posting a slip emails members -- at most N a day, the rest on later days."""

from __future__ import annotations

import datetime as dt
import random

import pytest

from app import app_settings, mailer, slip_announcements
from app.db.models import AdminPick, Match, SlipAnnouncement, Team, User
from app.timeutil import utcnow
from tests.test_admin_picks import _create, _legs, _make_user, _match_with_odds


@pytest.fixture()
def outbox(monkeypatch):
    sent: list[tuple[str, str, str]] = []
    monkeypatch.setattr(mailer, "is_configured", lambda db=None: True)
    monkeypatch.setattr(
        mailer, "send_email",
        lambda to, subject, body, db=None: (sent.append((to, subject, body)), mailer.SendResult(sent=True))[1],
    )
    monkeypatch.setattr(slip_announcements, "SECONDS_BETWEEN_SENDS", 0.0)
    return sent


@pytest.fixture()
def members(db_session):
    made = [_make_user(db_session, f"member{i}@example.com") for i in range(120)]
    quiet = _make_user(db_session, "quiet@example.com")
    quiet.notify_weekly_picks = False
    gone = _make_user(db_session, "gone@example.com")
    gone.status = "suspended"
    db_session.commit()
    return made


@pytest.fixture()
def admin(db_session):
    return _make_user(db_session, "slip-admin@example.com", role="superadmin")


def _pick(db, label="Saturday Acca", hours_to_kickoff=30, base=None):
    home = Team(name=f"{label} H", league="League One", aliases=[])
    away = Team(name=f"{label} A", league="League One", aliases=[])
    db.add_all([home, away])
    db.commit()
    m = Match(league="League One", season="2526", date=(base or utcnow()) + dt.timedelta(hours=hours_to_kickoff),
              home_team_id=home.id, away_team_id=away.id, status="SCHEDULED")
    db.add(m)
    db.commit()
    pick = AdminPick(legs=[{"match_id": m.id, "market": "Match Result", "selection": "Home Win"}] * 3,
                     label=label, priced=False, expires_at=m.date + dt.timedelta(days=2))
    db.add(pick)
    db.commit()
    return pick


def test_posting_a_slip_emails_50_today_and_the_rest_on_later_days(db_session, outbox, members, admin):
    # One fixed clock for the whole test: the match is built relative to it, not to the real time of day
    # (built from the real time, the "game has started" check below flipped for runs after ~19:00 UTC).
    now = utcnow().replace(hour=9, minute=0, second=0, microsecond=0)
    pick = _pick(db_session, base=now)
    queued = slip_announcements.queue_slip(db_session, pick, admin.id, rng=random.Random(1))
    assert queued == 120  # not the opted-out member, not the suspended one, not the poster

    assert slip_announcements.send_due(db_session, now=now, pause=0) == (50, 0)
    assert slip_announcements.send_due(db_session, now=now + dt.timedelta(hours=3), pause=0) == (0, 0)  # same day
    assert slip_announcements.send_due(db_session, now=now + dt.timedelta(days=1), pause=0) == (50, 0)
    assert slip_announcements.send_due(db_session, now=now + dt.timedelta(days=2) - dt.timedelta(hours=8), pause=0) == (0, 0)

    to = [t for t, _, _ in outbox]
    assert len(to) == 100 and len(set(to)) == 100
    assert "quiet@example.com" not in to and "gone@example.com" not in to and admin.email not in to
    subject, body = outbox[0][1], outbox[0][2]
    assert subject == "New slip posted: Saturday Acca" and "3 games" in body
    assert "Profile -> Email preferences" in body


def test_the_daily_limit_is_a_setting(db_session, outbox, members, admin):
    app_settings.set_values(db_session, {"slip_email_daily_limit": 20})
    slip_announcements.queue_slip(db_session, _pick(db_session), admin.id)
    assert slip_announcements.send_due(db_session, pause=0) == (20, 0)


def test_several_waiting_slips_go_in_one_email(db_session, outbox, members, admin):
    app_settings.set_values(db_session, {"slip_email_daily_limit": 1000})
    slip_announcements.queue_slip(db_session, _pick(db_session, "First"), admin.id)
    slip_announcements.queue_slip(db_session, _pick(db_session, "Second"), admin.id)

    assert slip_announcements.send_due(db_session, pause=0) == (120, 0)
    subject, body = outbox[0][1], outbox[0][2]
    assert subject == "2 new slips posted" and "First" in body and "Second" in body


def test_a_slip_that_has_kicked_off_is_not_announced_late(db_session, outbox, members, admin):
    pick = _pick(db_session, hours_to_kickoff=2)
    slip_announcements.queue_slip(db_session, pick, admin.id)
    later = utcnow() + dt.timedelta(hours=3)
    assert slip_announcements.send_due(db_session, now=later, pause=0) == (0, 0)
    assert db_session.query(SlipAnnouncement).filter(SlipAnnouncement.status == "skipped").count() == 120


def test_switched_off_or_no_email_queues_nothing(db_session, outbox, members, admin, monkeypatch):
    app_settings.set_values(db_session, {"slip_posted_email_enabled": False})
    assert slip_announcements.queue_slip(db_session, _pick(db_session), admin.id) == 0

    app_settings.set_values(db_session, {"slip_posted_email_enabled": True})
    monkeypatch.setattr(mailer, "is_configured", lambda db=None: False)
    assert slip_announcements.queue_slip(db_session, _pick(db_session, "B"), admin.id) == 0


def test_posting_through_the_admin_page_queues_and_sends_the_first_batch(db_session, outbox, admin):
    for i in range(60):
        _make_user(db_session, f"fan{i}@example.com")
    matches = [_match_with_odds(db_session, "Echo"), _match_with_odds(db_session, "Fox")]

    _create(admin, _legs(matches), label="Midweek double")

    assert len(outbox) == 50 and outbox[0][1] == "New slip posted: Midweek double"
    assert db_session.query(SlipAnnouncement).filter(SlipAnnouncement.status == "queued").count() == 10


def test_deleting_a_member_or_a_slip_clears_their_queued_emails(db_session, outbox, members, admin):
    from app.account_deletion import delete_user_account

    pick = _pick(db_session)
    slip_announcements.queue_slip(db_session, pick, admin.id)
    delete_user_account(db_session, admin, members[0])
    db_session.commit()
    assert db_session.query(SlipAnnouncement).filter(SlipAnnouncement.user_id == members[0].id).count() == 0
