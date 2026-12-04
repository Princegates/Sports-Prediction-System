"""The super admin's slip-assistant report: reading, satisfaction signals, and results by slip length."""

from __future__ import annotations

import datetime as dt

from fastapi.testclient import TestClient

from app import slip_report
from app.db.models import AuditLog, BookingSlip, User
from app.main import app
from app.timeutil import utcnow

NOW = utcnow()


def _member(db, email):
    u = User(email=email, name=email, password_hash="x", role="user", status="active")
    db.add(u)
    db.commit()
    return u


def _ask(db, user, minutes_ago, intent, provider="claude", ms=900, understood=True):
    db.add(AuditLog(actor_user_id=user.id, actor_email=user.email, action="slip_assistant.request",
                    created_at=NOW - dt.timedelta(minutes=minutes_ago),
                    detail={"understood": understood, "intent": intent if understood else None,
                            "provider": provider if understood else None, "ms": ms if understood else None}))


def _code(db, user, minutes_ago, legs=3, result="pending", probability=0.4):
    at = NOW - dt.timedelta(minutes=minutes_ago)
    db.add(BookingSlip(user_id=user.id, bookmaker="sportybet", criteria={}, legs=[{}] * legs,
                       combined_probability=probability, result=result, created_at=at,
                       settled_at=at if result != "pending" else None, expires_at=at + dt.timedelta(days=1),
                       provider="sportybet"))


def test_the_report_reads_satisfaction_from_what_members_do(db_session):
    a, b = _member(db_session, "a@x.com"), _member(db_session, "b@x.com")
    # a: builds, changes it 3 minutes later ("make it safer"), then makes a code -> changed AND coded.
    _ask(db_session, a, 60, "build")
    _ask(db_session, a, 57, "refine", provider="cache", ms=0)
    _code(db_session, a, 50)
    # b: builds and is happy -- no change, no code; then one request that wasn't understood.
    _ask(db_session, b, 40, "build", provider="gemini", ms=1500)
    _ask(db_session, b, 20, None, understood=False)
    db_session.commit()

    out = slip_report.report(db_session, days=7, now=NOW)
    assert out["requests"] == 4 and out["understood_pct"] == 75.0
    assert out["providers"] == {"claude": 1, "cache": 1, "gemini": 1}
    assert out["median_ms"] == {"claude": 900, "gemini": 1500}  # the cache isn't a provider's speed
    assert out["slips_built"] == 3                               # two builds and a refine
    assert out["changed_right_after_pct"] == round(100 / 3, 1)   # a's build was changed straight away
    assert out["code_made_after_pct"] == round(200 / 3, 1)       # a's build and refine both led to the code


def test_results_by_length_set_how_often_slips_won_against_what_was_predicted(db_session):
    m = _member(db_session, "m@x.com")
    for i, result in enumerate(["won", "lost", "lost", "lost"]):
        _code(db_session, m, 100 + i, legs=8, result=result, probability=0.3)
    _code(db_session, m, 200, legs=2, result="won", probability=0.7)
    db_session.commit()
    rows = {r["games"]: r for r in slip_report.report(db_session, days=7, now=NOW)["results_by_length"]}
    assert rows["7-10"] == {"games": "7-10", "slips": 4, "won_pct": 25.0, "predicted_pct": 30.0}
    assert rows["1-3"]["won_pct"] == 100.0


def test_only_the_super_admin_can_see_it(db_session, auth_headers):
    response = TestClient(app).get("/api/admin/slip-assistant/report", headers=auth_headers)
    assert response.status_code == 403
