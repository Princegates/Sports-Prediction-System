"""The slip assistant understands teams, follow-ups, date ranges and unclear or off-topic messages. The model
only reads the request; these tests are about what the server does with what it returns."""

from __future__ import annotations

import datetime as dt
import json

import pytest
from fastapi.testclient import TestClient

from app import app_settings
from app.assistant import llm, slip_request
from app.db.models import Match, Prediction, Team
from app.main import app
from app.timeutil import utcnow
from tests.test_slip_assistant import _gemini  # noqa: F401

client = TestClient(app)
TODAY = utcnow().date()


def _team(db, name, league="English Premier League", aliases=None):
    t = Team(name=name, league=league, aliases=aliases or [])
    db.add(t)
    db.commit()
    return t


def _game(db, home, away, days=2, league="English Premier League"):
    m = Match(league=league, season="2025-26", date=utcnow() + dt.timedelta(days=days),
              home_team_id=home.id, away_team_id=away.id, status="SCHEDULED")
    db.add(m)
    db.commit()
    db.add(Prediction(
        match_id=m.id, model_version="t", home_win=0.8, draw=0.12, away_win=0.08,
        over_probabilities={"0.5": 0.96, "1.5": 0.8, "2.5": 0.6, "3.5": 0.3, "4.5": 0.1}, btts_yes=0.55, btts_no=0.45,
        correct_score_probabilities={"2-1": 0.1}, most_likely_score="2-1", most_likely_score_probability=0.1,
        global_outcome_market="Match Result", global_outcome_selection="Home Win", global_outcome_probability=0.8,
        confidence="HIGH", data_quality_score=1.0, model_agreement_score=0.9,
        explanation={"positive": [], "negative": []}, model_breakdown={},
    ))
    db.commit()
    return m


@pytest.fixture()
def league(db_session):
    arsenal = _team(db_session, "Arsenal", aliases=["Gunners", "AFC Arsenal"])
    chelsea = _team(db_session, "Chelsea")
    mu = _team(db_session, "Manchester United", aliases=["Man United", "Man Utd"])
    nu = _team(db_session, "Newcastle United")
    city = _team(db_session, "Manchester City", aliases=["Man City"])
    idle = _team(db_session, "Sheffield Wednesday")
    _game(db_session, arsenal, chelsea, days=2)
    _game(db_session, mu, nu, days=3)
    _game(db_session, city, arsenal, days=5)
    return {"arsenal": arsenal, "chelsea": chelsea, "mu": mu, "nu": nu, "city": city, "idle": idle}


def S(db, raw, current=None):
    return slip_request.sanitise(raw, db, TODAY, current)


# --- teams -------------------------------------------------------------------------------------------


def test_teams_are_matched_by_name_alias_and_close_spelling(db_session, league):
    out = S(db_session, {"intent": "build", "teams": ["arsenal", "Man Utd", "chelsae"]})
    assert out.intent == "build" and out.criteria["teams"] == ["Arsenal", "Manchester United", "Chelsea"]


def test_a_distinctive_part_of_a_name_is_enough_when_it_is_only_one_team(db_session, league):
    out = S(db_session, {"teams": ["Newcastle"]})
    assert out.criteria["teams"] == ["Newcastle United"]


def test_a_name_that_could_be_several_teams_gets_a_question_not_a_guess(db_session, league):
    out = S(db_session, {"intent": "build", "teams": ["United"]})
    assert out.intent == "question" and out.criteria == {}
    assert "Manchester United" in out.reply and "Newcastle United" in out.reply


def test_a_team_with_no_game_coming_up_or_unknown_is_said_so_and_not_used(db_session, league):
    out = S(db_session, {"teams": ["Arsenal", "Sheffield Wednesday", "Real Narnia"]})
    assert out.criteria["teams"] == ["Arsenal"]
    notes = " ".join(out.notes)
    assert "Sheffield Wednesday has no games" in notes and "couldn't find a team called Real Narnia" in notes


def test_only_unusable_teams_means_a_question_not_an_empty_search(db_session, league):
    out = S(db_session, {"intent": "build", "teams": ["Real Narnia"]})
    assert out.intent == "question" and "couldn't find upcoming games" in out.reply


# --- date ranges --------------------------------------------------------------------------------------


def test_a_span_of_days_is_kept_and_clamped_to_when_games_exist(db_session, league):
    far = (TODAY + dt.timedelta(days=40)).isoformat()
    out = S(db_session, {"max_legs": 5, "date_from": TODAY.isoformat(), "date_to": far})
    assert out.criteria["date_from"] == TODAY.isoformat()
    assert out.criteria["date_to"] == (TODAY + dt.timedelta(days=14)).isoformat()
    assert any("next 14 days" in n for n in out.notes)


def test_reversed_or_past_dates_are_put_right(db_session, league):
    a, b = (TODAY + dt.timedelta(days=3)).isoformat(), (TODAY + dt.timedelta(days=1)).isoformat()
    out = S(db_session, {"max_legs": 5, "date_from": a, "date_to": b})
    assert (out.criteria["date_from"], out.criteria["date_to"]) == (b, a)
    past = S(db_session, {"max_legs": 5, "date": (TODAY - dt.timedelta(days=3)).isoformat()})
    assert past.criteria["date_from"] == past.criteria["date_to"] == TODAY.isoformat()


# --- intents ----------------------------------------------------------------------------------------


CURRENT = {"max_legs": 8, "min_probability": 0.7, "leagues": ["English Premier League"], "teams": ["Arsenal"],
           "days_ahead": 7, "style": "accumulator"}


def test_a_refinement_changes_only_what_was_said(db_session, league):
    out = S(db_session, {"intent": "refine", "min_probability": 0.85, "summary": "safer"}, CURRENT)
    assert out.intent == "refine"
    assert out.criteria["min_probability"] == 0.85
    assert out.criteria["max_legs"] == 8 and out.criteria["teams"] == ["Arsenal"]   # everything else carried over
    assert out.criteria["style"] == "accumulator" and out.criteria["leagues"] == ["English Premier League"]


def test_picks_to_leave_out_are_checked_and_kept_across_a_follow_up(db_session, league):
    out = S(db_session, {"intent": "build", "avoid": [
        {"market": "total goals 4.5", "selection": "under 4.5"}, {"market": "Match Result", "selection": "Draw"},
        {"market": "Total Corners 10.5"}, {"market": "Not A Market"}, {"market": "Match Result", "selection": "Banana"},
    ]}, None)
    assert out.criteria["avoid"] == [
        {"market": "Total Goals 4.5", "selection": "Under 4.5"}, {"market": "Match Result", "selection": "Draw"},
        {"market": "Total Corners 10.5", "selection": None},
    ]
    assert any("Not A Market" in n for n in out.notes) and any("Banana" in n for n in out.notes)
    # On screen already: a refine that changes nothing about it keeps it; an empty list clears it.
    on_screen = {**CURRENT, "avoid": [{"market": "Match Result", "selection": "Draw"}]}
    assert S(db_session, {"intent": "refine", "min_probability": 0.8}, on_screen).criteria["avoid"] == [
        {"market": "Match Result", "selection": "Draw"}]
    assert "avoid" not in S(db_session, {"intent": "refine", "avoid": []}, on_screen).criteria


def test_adding_games_is_its_own_request_that_keeps_the_slip(db_session, league):
    out = S(db_session, {"intent": "refine", "add_games": 3, "summary": "3 more"}, CURRENT)
    assert out.intent == "refine" and out.add_games == 3
    assert out.criteria["max_legs"] == CURRENT["max_legs"]  # the settings stay as they are
    assert S(db_session, {"intent": "refine", "add_games": 99}, CURRENT).add_games == 30
    assert S(db_session, {"intent": "refine", "add_games": 0}, CURRENT).add_games is None
    # Nothing on screen to add to: a new slip, never an "add".
    assert S(db_session, {"intent": "refine", "add_games": 3}, None).add_games is None


def test_a_refinement_can_clear_a_filter_and_add_games(db_session, league):
    out = S(db_session, {"intent": "refine", "max_legs": 11, "teams": [], "leagues": []}, CURRENT)
    assert out.criteria["max_legs"] == 11 and "teams" not in out.criteria and "leagues" not in out.criteria


def test_a_refinement_can_leave_the_mixed_accumulator_style(db_session, league):
    out = S(db_session, {"intent": "refine", "style": None}, CURRENT)
    assert "style" not in out.criteria and out.criteria["max_legs"] == 8


def test_again_repeats_the_screen_settings_for_a_refresh(db_session, league):
    out = S(db_session, {"intent": "again"}, CURRENT)
    assert out.intent == "again" and out.criteria["teams"] == ["Arsenal"] and out.criteria["max_legs"] == 8


def test_refine_or_again_with_nothing_on_screen_is_not_a_blind_search(db_session, league):
    again = S(db_session, {"intent": "again"})
    assert again.intent == "question" and "no slip yet" in again.reply
    refine = S(db_session, {"intent": "refine", "max_legs": 6})
    assert refine.intent == "build" and refine.criteria == {"max_legs": 6}


def test_off_topic_and_unclear_messages_get_a_reply_and_build_nothing(db_session, league):
    hello = S(db_session, {"intent": "other", "reply": "Hi! Try: 10 likely games from the Premier League."})
    assert hello.intent == "other" and hello.criteria == {} and hello.reply.startswith("Hi!")
    vague = S(db_session, {"intent": "build"})   # said "build" but gave nothing to build from
    assert vague.intent == "question" and vague.criteria == {} and vague.reply


def test_nonsense_from_the_model_is_never_trusted(db_session, league):
    out = S(db_session, {"intent": "delete everything", "max_legs": "lots", "markets": "BTTS", "teams": "Arsenal",
                         "reply": "x" * 1000})
    assert out.intent == "question" and len(out.reply) <= 240   # no usable settings -> asked, not searched


# --- the screen settings sent by the browser are checked too -------------------------------------------


def test_the_current_settings_from_the_browser_are_cleaned_before_use(db_session, league):
    out = S(db_session, {"intent": "again"}, {"max_legs": 999, "teams": ["Arsenal", "Nobody FC"], "markets": ["Fake"],
                                              "min_probability": 7, "style": "evil"})
    assert out.criteria == {"max_legs": 30, "min_probability": 0.95, "teams": ["Arsenal"]}


# --- the prompt and the whole path -----------------------------------------------------------------------


def test_the_prompt_teaches_intents_teams_dates_and_other_languages_and_shows_the_screen(db_session, league):
    prompt = slip_request._system_prompt(db_session, TODAY, {"max_legs": 8})
    for needle in ("refine", "again", "question", "other", "teams", "date_from", "French", "Pidgin", "this weekend",
                   "make it safer", '"max_legs": 8', "Both Teams To Score", "English Premier League"):
        assert needle in prompt, needle
    fresh = slip_request._system_prompt(db_session, TODAY, None)
    assert "no slip on screen yet" in fresh


def test_the_route_carries_teams_dates_intent_and_the_screen_settings(db_session, auth_headers, league, monkeypatch):
    _gemini(db_session)
    seen = {}

    def fake(db, system, text, **k):
        seen["system"] = system
        return json.dumps({"intent": "refine", "teams": ["Arsenal"], "max_legs": 4, "summary": "just Arsenal",
                           "date_from": TODAY.isoformat(), "date_to": (TODAY + dt.timedelta(days=6)).isoformat()})

    monkeypatch.setattr(llm, "ask_json", fake)
    body = client.post("/api/betcodes/assistant", headers=auth_headers, json={
        "text": "only arsenal this week", "current": {"max_legs": 8, "leagues": ["English Premier League"]},
    }).json()
    assert body["intent"] == "refine" and body["criteria"]["teams"] == ["Arsenal"]
    assert body["criteria"]["date_to"] == (TODAY + dt.timedelta(days=6)).isoformat()
    assert body["criteria"]["leagues"] == ["English Premier League"]   # carried from the screen
    assert '"max_legs": 8' in seen["system"]


def test_the_route_returns_a_reply_for_a_question_and_builds_nothing(db_session, auth_headers, league, monkeypatch):
    _gemini(db_session)
    monkeypatch.setattr(llm, "ask_json", lambda *a, **k: '{"intent":"question","reply":"Which United?"}')
    body = client.post("/api/betcodes/assistant", headers=auth_headers, json={"text": "united"}).json()
    assert body["intent"] == "question" and body["reply"] == "Which United?"
    assert body["criteria"]["max_legs"] is None and body["criteria"]["teams"] == []


# --- the builder keeps only games with those teams ---------------------------------------------------------


def test_a_slip_for_chosen_teams_only_has_their_games(db_session, auth_headers, league):
    body = client.post("/api/betcodes/suggest", headers=auth_headers, json={
        "min_probability": 0.5, "max_legs": 10, "teams": ["Manchester United"], "days_ahead": 14,
    }).json()
    assert body["legs"] and {leg["home_team"] for leg in body["legs"]} == {"Manchester United"}

    both = client.post("/api/betcodes/suggest", headers=auth_headers, json={
        "min_probability": 0.5, "max_legs": 10, "teams": ["Arsenal"], "days_ahead": 14,
    }).json()
    assert len(both["legs"]) == 2 and all("Arsenal" in (l["home_team"], l["away_team"]) for l in both["legs"])


def test_the_team_filter_also_works_for_random_and_mixed_slips(db_session, auth_headers, league):
    random = client.post("/api/betcodes/suggest-random", headers=auth_headers,
                         json={"teams": ["Chelsea"], "days_ahead": 14, "min_probability": 0.5}).json()
    assert all("Chelsea" in (l["home_team"], l["away_team"]) for l in random["legs"])
    mixed = client.post("/api/betcodes/suggest", headers=auth_headers, json={
        "style": "accumulator", "min_probability": 0.5, "max_legs": 6, "teams": ["Chelsea"], "days_ahead": 14,
    }).json()
    assert all("Chelsea" in (l["home_team"], l["away_team"]) for l in mixed["legs"])
