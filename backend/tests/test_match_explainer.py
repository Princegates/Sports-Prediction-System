"""The match explainer turns a pick's own numbers into two plain sentences. The
AI only phrases them, so these tests are about what it is allowed to say, what
is cached, and what is shown when it can't be used."""

from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from app import app_settings, match_explainer
from app.assistant import llm, slip_request
from app.db.models import AssistantUsage, Match, PickExplanation, Prediction, Team, User
from app.main import app
from app.timeutil import utcnow

client = TestClient(app)

GOOD = ("Arsenal are rated 85% to win because of their home advantage and recent scoring. "
        "The model's confidence is high, with 100% data quality.")


def _prediction(match_id: int) -> Prediction:
    return Prediction(
        match_id=match_id, model_version="test", home_win=0.85, draw=0.09, away_win=0.06,
        over_probabilities={"2.5": 0.6}, btts_yes=0.55, btts_no=0.45,
        correct_score_probabilities={"2-1": 0.11}, most_likely_score="2-1", most_likely_score_probability=0.11,
        global_outcome_market="Match Result", global_outcome_selection="Home Win", global_outcome_probability=0.85,
        confidence="HIGH", data_quality_score=1.0, model_agreement_score=0.9,
        explanation={"positive": ["Home advantage (+65 Elo-equivalent)"], "negative": ["Chelsea scoring 1.90 goals/game recently"]},
        model_breakdown={},
    )


@pytest.fixture()
def match(db_session):
    home = Team(name="Arsenal", league="English Premier League", aliases=[])
    away = Team(name="Chelsea", league="English Premier League", aliases=[])
    db_session.add_all([home, away])
    db_session.commit()
    m = Match(league="English Premier League", season="2025-26", date=utcnow() + dt.timedelta(days=1),
              home_team_id=home.id, away_team_id=away.id, status="SCHEDULED")
    db_session.add(m)
    db_session.commit()
    db_session.add(_prediction(m.id))
    db_session.commit()
    return m


@pytest.fixture()
def member(user_no_access):
    return user_no_access


def _gemini(db):
    app_settings.set_values(db, {"assistant_llm_enabled": True, "assistant_llm_api_key": "g-test"})


def _claude(db):
    app_settings.set_values(db, {"assistant_agent_enabled": True, "assistant_agent_api_key": "sk-ant-test"})


def _explain(db, match, user, market="Match Result", selection="Home Win", **kw):
    return match_explainer.explain(db, match.id, market, selection, user_id=user.id, **kw)


# --- the fact sheet ------------------------------------------------------------------------


def test_the_fact_sheet_carries_the_pick_the_model_numbers_and_the_models_factors(db_session, match):
    facts = match_explainer.facts_for(
        db_session, match, db_session.query(Prediction).one(), "Match Result", "Home Win"
    )
    assert facts["pick"] == {"market": "Match Result", "selection": "Home Win", "model_probability_pct": 85.0}
    assert facts["match"]["home_team"] == "Arsenal" and facts["match"]["away_team"] == "Chelsea"
    assert facts["model"]["confidence"] == "HIGH" and facts["model"]["data_quality_pct"] == 100.0
    assert facts["favouring_home"] == ["Home advantage (+65 Elo-equivalent)"]
    assert facts["favouring_away"] == ["Chelsea scoring 1.90 goals/game recently"]


def test_an_outcome_the_match_doesnt_have_is_refused(db_session, match, member):
    with pytest.raises(match_explainer.UnknownPick):
        _explain(db_session, match, member, selection="Nonsense")
    with pytest.raises(match_explainer.UnknownPick):
        match_explainer.explain(db_session, 999999, "Match Result", "Home Win", user_id=member.id)


# --- checking what the AI wrote -------------------------------------------------------------


@pytest.fixture()
def facts(db_session, match):
    return match_explainer.facts_for(db_session, match, db_session.query(Prediction).one(), "Match Result", "Home Win")


def test_a_grounded_text_passes(facts):
    assert match_explainer.problems_with(GOOD, facts) == []
    assert match_explainer.problems_with("Chelsea have scored 1.90 goals a game, which is the main risk.", facts) == []


@pytest.mark.parametrize("text, fragment", [
    ("Arsenal are rated 92% to win at home.", "percentages not in the facts"),
    ("Chelsea score 2.7 goals a game, which is a risk.", "number not in the facts: 2.7"),
    ("This is a safe pick at home.", "promises a result"),
    ("A guaranteed win for Arsenal.", "promises a result"),
    ("You should bet on Arsenal here.", "promises a result"),
    ("The odds look good for Arsenal.", "promises a result"),
    ("word " * 80, "too long"),
    ("", "empty"),
])
def test_an_ungrounded_or_overpromising_text_is_refused(facts, text, fragment):
    assert any(fragment in p for p in match_explainer.problems_with(text, facts))


# --- explain(): AI, cache, fallback ---------------------------------------------------------


def test_without_an_ai_the_built_in_sentence_is_shown_and_it_uses_only_the_facts(db_session, match, member, facts):
    out = _explain(db_session, match, member)
    assert out.source == "built-in"
    assert "85%" in out.text and "Arsenal" in out.text and "Chelsea" in out.text
    assert match_explainer.problems_with(out.text, facts) == []
    assert db_session.query(PickExplanation).count() == 0  # never cached: the AI should still be tried later


def test_the_ai_text_is_used_checked_and_cached_for_everyone(db_session, match, member, monkeypatch):
    _gemini(db_session)
    calls = []
    monkeypatch.setattr(llm, "ask_text", lambda *a, **k: calls.append(1) or GOOD)

    first = _explain(db_session, match, member)
    assert (first.text, first.source) == (GOOD, "ai") and len(calls) == 1
    assert db_session.query(PickExplanation).count() == 1

    other = User(email="other@example.com", name="O", password_hash="x", role="user", status="active")
    db_session.add(other)
    db_session.commit()
    again = _explain(db_session, match, other)
    assert (again.text, again.source) == (GOOD, "ai")
    assert len(calls) == 1  # read from the cache: no second call
    assert db_session.query(AssistantUsage).filter_by(user_id=other.id).count() == 0


def test_an_ai_text_that_invents_a_number_is_not_shown_or_cached(db_session, match, member, monkeypatch):
    _gemini(db_session)
    monkeypatch.setattr(llm, "ask_text", lambda *a, **k: "Arsenal are 97% likely to win this one.")
    why: list[str] = []
    out = _explain(db_session, match, member, errors=why)
    assert out.source == "built-in" and "97%" not in out.text
    assert any("text refused" in w for w in why)
    assert db_session.query(PickExplanation).count() == 0


def test_claude_is_the_fallback_when_gemini_fails(db_session, match, member, monkeypatch):
    _gemini(db_session)
    _claude(db_session)
    monkeypatch.setattr(llm, "ask_text", lambda *a, **k: None)
    monkeypatch.setattr(slip_request, "_ask_claude", lambda *a, **k: GOOD)
    out = _explain(db_session, match, member)
    assert (out.text, out.source) == (GOOD, "ai")
    assert db_session.query(PickExplanation).one().provider == "claude"


def test_a_member_over_the_ai_allowance_gets_the_built_in_text_not_a_call(db_session, match, member, monkeypatch):
    _gemini(db_session)
    app_settings.set_values(db_session, {"assistant_llm_daily_per_user": 1})
    db_session.add(AssistantUsage(user_id=member.id, kind="llm", created_at=utcnow()))
    db_session.commit()
    monkeypatch.setattr(llm, "ask_text", lambda *a, **k: pytest.fail("must not be called"))
    assert _explain(db_session, match, member).source == "built-in"


def test_a_gemini_call_is_counted_before_it_is_made(db_session, match, member, monkeypatch):
    _gemini(db_session)
    seen = {}

    def fake(db, *a, **k):
        seen["rows"] = db.query(AssistantUsage).filter_by(user_id=member.id, kind="llm").count()
        return GOOD

    monkeypatch.setattr(llm, "ask_text", fake)
    _explain(db_session, match, member)
    assert seen["rows"] == 1


def test_a_new_prediction_gets_a_new_reason(db_session, match, member, monkeypatch):
    _gemini(db_session)
    texts = iter([GOOD, GOOD.replace("high", "good")])
    monkeypatch.setattr(llm, "ask_text", lambda *a, **k: next(texts))
    first = _explain(db_session, match, member)
    newer = _prediction(match.id)
    newer.created_at = utcnow() + dt.timedelta(minutes=5)
    db_session.add(newer)
    db_session.commit()
    second = _explain(db_session, match, member)
    assert first.text != second.text and db_session.query(PickExplanation).count() == 2


# --- the route -----------------------------------------------------------------------------


def _post(headers, match, **over):
    body = {"match_id": match.id, "market": "Match Result", "selection": "Home Win", **over}
    return client.post("/api/explain", json=body, headers=headers)


def test_the_route_needs_a_login_and_access(match, headers_no_access):
    assert client.post("/api/explain", json={"match_id": match.id, "market": "m", "selection": "s"}).status_code == 401
    assert _post(headers_no_access, match).status_code == 403


def test_the_route_returns_the_reason_and_its_source(db_session, auth_headers, match, monkeypatch):
    body = _post(auth_headers, match).json()
    assert body["source"] == "built-in" and "85%" in body["text"] and body["admin_note"] is None

    _gemini(db_session)
    monkeypatch.setattr(llm, "ask_text", lambda *a, **k: GOOD)
    assert _post(auth_headers, match).json() == {"text": GOOD, "source": "ai", "admin_note": None}


def test_an_unknown_pick_is_a_404(auth_headers, match):
    assert _post(auth_headers, match, selection="Nonsense").status_code == 404
    assert _post(auth_headers, match, match_id=999999).status_code == 404


def test_only_an_admin_is_told_why_the_ai_wasnt_used(db_session, auth_headers, match, monkeypatch):
    _gemini(db_session)
    monkeypatch.setattr(llm, "ask_text", lambda *a, **k: "Arsenal are 97% to win.")
    assert _post(auth_headers, match).json()["admin_note"] is None

    db_session.query(User).update({"role": "superadmin"})
    db_session.commit()
    note = _post(auth_headers, match).json()["admin_note"]
    assert note and "text refused" in note


def test_the_route_is_rate_limited(auth_headers, match):
    from app.api import routes_explain

    codes = [_post(auth_headers, match).status_code for _ in range(routes_explain.EXPLAINS_PER_MINUTE + 1)]
    assert codes[:-1] == [200] * routes_explain.EXPLAINS_PER_MINUTE and codes[-1] == 429
