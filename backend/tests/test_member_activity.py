"""Admin -> Activity Log shows what members DO with the product, not only account and admin events.
Usage is recorded as it happens, without any free text, and can never break the feature it records."""

from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import activity, app_settings
from app.assistant import llm
from app.db.models import AuditLog, Match, MatchView, Prediction, Team, User
from app.main import app
from app.timeutil import utcnow
from tests.test_admin_hardening import _headers, _make_user
from tests.test_betcode_routes import upcoming_match  # noqa: F401  (a scheduled match with a prediction)

client = TestClient(app)


def _entries(db, action=None):
    q = select(AuditLog).order_by(AuditLog.id)
    if action:
        q = q.where(AuditLog.action == action)
    return list(db.execute(q).scalars())


# --- recording ---------------------------------------------------------------------------------


def test_an_ai_generation_search_is_recorded_with_what_was_asked_and_found(db_session, auth_headers, upcoming_match):
    client.post("/api/betcodes/suggest", json={"min_probability": 0.5, "max_legs": 3, "markets": ["Match Result"]},
                headers=auth_headers)
    (entry,) = _entries(db_session, "ai_generation.search")
    assert entry.actor_email == "test-user@example.com" and entry.actor_user_id is not None
    assert entry.detail["max_legs"] == 3 and entry.detail["markets"] == "Match Result"
    assert entry.detail["legs"] >= 1
    # The games themselves, so an admin can see what the member was given.
    (game,) = entry.detail["games"][:1]
    home, away = upcoming_match.home_team.name, upcoming_match.away_team.name
    assert game["match"] == f"{home} vs {away}" and game["market"] == "Match Result"
    assert game["selection"] and 0 < game["chance"] <= 1 and game["kickoff"] and game["league"]
    assert len(entry.detail["games"]) == entry.detail["legs"]


def test_a_random_slip_and_a_booked_code_record_their_games_too(db_session, auth_headers, upcoming_match):
    client.post("/api/betcodes/suggest-random", json={}, headers=auth_headers)
    (entry,) = _entries(db_session, "ai_generation.random")
    assert len(entry.detail["games"]) == entry.detail["legs"]


def test_at_most_thirty_games_are_kept_per_entry():
    from types import SimpleNamespace

    legs = [SimpleNamespace(home_team=f"H{i}", away_team=f"A{i}", league="L", kickoff=None, market="Match Result",
                            selection="Home Win", model_probability=0.7, decimal_odds=1.4) for i in range(40)]
    out = activity.games(legs)
    assert len(out) == activity.MAX_LOGGED_GAMES == 30
    assert out[0] == {"match": "H0 vs A0", "league": "L", "kickoff": None, "market": "Match Result",
                      "selection": "Home Win", "chance": 0.7, "odds": 1.4}


def test_the_random_slip_the_pick_explainer_and_saved_selections_are_recorded(db_session, auth_headers, upcoming_match):
    client.post("/api/betcodes/suggest-random", json={}, headers=auth_headers)
    client.post("/api/explain", json={"match_id": upcoming_match.id, "market": "Match Result", "selection": "Home Win"},
                headers=auth_headers)
    client.post("/api/betcodes/saved", json={"name": "mine", "picks": [
        {"match_id": upcoming_match.id, "market": "Match Result", "selection": "Home Win"}]}, headers=auth_headers)
    actions = [e.action for e in _entries(db_session)]
    assert {"ai_generation.random", "pick.explained", "selection.saved"} <= set(actions)
    explained = _entries(db_session, "pick.explained")[0].detail
    assert explained["source"] in ("ai", "built-in") and explained["selection"] == "Home Win"


def test_the_slip_assistant_records_what_was_understood_never_what_was_typed(db_session, auth_headers, monkeypatch):
    app_settings.set_values(db_session, {"assistant_llm_enabled": True, "assistant_llm_api_key": "g"})
    monkeypatch.setattr(llm, "ask_json", lambda *a, **k: '{"max_legs": 4, "summary": "four games"}')
    client.post("/api/betcodes/assistant", json={"text": "my secret strategy about arsenal"}, headers=auth_headers)
    (entry,) = _entries(db_session, "slip_assistant.request")
    ms = entry.detail.pop("ms")
    assert isinstance(ms, int) and ms >= 0  # how long the reading took, and by whom
    assert entry.detail == {"understood": True, "intent": "build", "summary": "four games", "provider": "gemini"}
    assert "secret strategy" not in str(entry.detail)


def test_a_chat_question_records_its_topic_never_its_words(db_session, auth_headers):
    client.post("/api/chat/message", json={"message": "what are the best picks today? my private note"},
                headers=auth_headers)
    (entry,) = _entries(db_session, "chat.asked")
    assert set(entry.detail) == {"topic", "ai_phrased"}
    assert "private note" not in str(entry.detail)


def test_opening_a_match_is_recorded_once_not_on_every_refresh(db_session, auth_headers, upcoming_match):
    for _ in range(3):
        assert client.post(f"/api/auth/history/{upcoming_match.id}", headers=auth_headers).status_code == 204
    (entry,) = _entries(db_session, "match.viewed")
    assert entry.detail["match_id"] == upcoming_match.id and " vs " in entry.detail["match"]

    # Back after more than half an hour: a new look.
    view = db_session.query(MatchView).one()
    view.viewed_at = utcnow() - dt.timedelta(hours=1)
    db_session.commit()
    client.post(f"/api/auth/history/{upcoming_match.id}", headers=auth_headers)
    assert len(_entries(db_session, "match.viewed")) == 2


def test_recording_can_never_break_the_feature_it_records(db_session, auth_headers, upcoming_match, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("log table is on fire")

    monkeypatch.setattr(activity.AuditLog, "__init__", boom)
    response = client.post("/api/betcodes/suggest", json={"min_probability": 0.5}, headers=auth_headers)
    assert response.status_code == 200  # the search still worked


# --- reading it ---------------------------------------------------------------------------------


@pytest.fixture()
def admin(db_session):
    return _make_user(db_session, "admin@example.com", role="superadmin")


def _log(admin, **params):
    return client.get("/api/admin/audit-log", params={"limit": 200, **params}, headers=_headers(admin))


def test_categories_split_usage_from_accounts_payments_and_admin_actions(db_session, admin):
    member = _make_user(db_session, "m@example.com")
    for action in ("account.login", "ai_generation.search", "chat.asked", "payment.completed", "settings.updated",
                   "access_code.created", "booking_code.generated"):
        db_session.add(AuditLog(actor_user_id=member.id, actor_email=member.email, action=action))
    db_session.commit()

    def actions(category):
        return {i["action"] for i in _log(admin, category=category).json()["items"]}

    assert actions("usage") == {"ai_generation.search", "chat.asked", "booking_code.generated"}
    assert actions("accounts") == {"account.login"}
    assert actions("payments") == {"payment.completed", "access_code.created"}
    assert actions("admin") == {"settings.updated"}


def test_an_unknown_category_is_refused_and_only_admins_can_read(db_session, admin, auth_headers):
    assert _log(admin, category="everything").status_code == 422
    assert client.get("/api/admin/audit-log", headers=auth_headers).status_code == 403


def test_one_members_whole_trail_is_one_filter_away(db_session, admin):
    a, b = _make_user(db_session, "a@example.com"), _make_user(db_session, "b@example.com")
    for user, action in ((a, "ai_generation.search"), (a, "account.login"), (b, "ai_generation.search")):
        db_session.add(AuditLog(actor_user_id=user.id, actor_email=user.email, action=action))
    db_session.commit()
    items = _log(admin, user_id=a.id).json()["items"]
    assert {i["action"] for i in items} == {"ai_generation.search", "account.login"}
    assert {i["actor_email"] for i in items} == {"a@example.com"}


# --- deletion --------------------------------------------------------------------------------------


def test_a_deleted_members_usage_goes_with_them_but_other_entries_stay_anonymised(db_session, admin):
    member = _make_user(db_session, "leaving@example.com")
    db_session.add_all([
        AuditLog(actor_user_id=member.id, actor_email=member.email, action="ai_generation.search", detail={"legs": 3}),
        AuditLog(actor_user_id=member.id, actor_email=member.email, action="chat.asked"),
        AuditLog(actor_user_id=member.id, actor_email=member.email, action="account.login"),
    ])
    db_session.commit()
    member_id = member.id

    assert client.delete(f"/api/admin/users/{member_id}", headers=_headers(admin)).status_code == 200
    db_session.expire_all()
    left = {e.action: e for e in _entries(db_session)}
    assert "ai_generation.search" not in left and "chat.asked" not in left  # their usage is gone
    assert left["account.login"].actor_user_id is None and left["account.login"].actor_email is None
