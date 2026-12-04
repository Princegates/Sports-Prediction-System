"""The scoring run's second half: building the slip that the assistant's settings produce and checking it keeps
to them (app.assistant.slip_eval.check_slip)."""

from __future__ import annotations

import datetime as dt

from app.assistant.slip_eval import check_slip
from app.betcode import slip_builder
from app.betcode.selection import ConfidencePick, Leg
from app.timeutil import utcnow
from tests.test_avoid import _quote_everything, _varied

KICKOFF = utcnow() + dt.timedelta(days=2)


def _leg(match_id, market="Match Result", selection="Home Win", p=0.8, odds=1.5, league="English Premier League",
         home="H", away="A"):
    return Leg(match_id=match_id, league=league, home_team=f"{home}{match_id}", away_team=f"{away}{match_id}",
               kickoff=KICKOFF, market=market, selection=selection, model_probability=p, decimal_odds=odds)


def _pick(legs, warnings=(), odds=None):
    return ConfidencePick(legs=list(legs), combined_probability=0.5, candidates_considered=10,
                          warnings=list(warnings), combined_odds=odds)


def test_a_slip_that_keeps_to_the_settings_has_no_problems():
    legs = [_leg(1), _leg(2, "Both Teams To Score", "No"), _leg(3, "Double Chance", "Home/Draw")]
    assert check_slip({"max_legs": 3, "min_probability": 0.75}, _pick(legs)) == []


def test_each_way_of_breaking_a_request_is_named():
    legs = [_leg(1, p=0.6), _leg(1, "Total Goals 4.5", "Under 4.5"), _leg(3, league="Spanish La Liga")]
    problems = check_slip({"max_legs": 2, "min_probability": 0.75, "leagues": ["English Premier League"],
                           "avoid": [{"market": "Total Goals 4.5", "selection": "Under 4.5"}]}, _pick(legs))
    text = " | ".join(problems)
    for expected in ("more than the 2", "below the 75%", "same match", "leagues not asked for", "left out"):
        assert expected in text, (expected, text)


def test_a_price_slip_is_checked_against_its_band_and_only_a_stated_miss_passes():
    legs = [_leg(i, odds=1.5) for i in range(1, 4)]
    silent = check_slip({"target_odds": 20}, _pick(legs, odds=3.375))
    assert any("no warning" in p for p in silent)
    assert check_slip({"target_odds": 20}, _pick(legs, warnings=["short of 20"], odds=3.375)) == []


def test_an_ordinary_slip_spreads_any_repeated_kind_of_bet_evenly():
    legs = [_leg(1, "Total Goals 1.5", "Over 1.5"), _leg(2, "Total Goals 4.5", "Under 4.5"),
            _leg(3, "Total Goals 2.5", "Over 2.5"), _leg(4)]
    assert any("uneven repeats" in p for p in check_slip({}, _pick(legs)))       # goals 3 times, result once
    even = [_leg(1, "Total Goals 1.5", "Over 1.5"), _leg(2, "Total Goals 4.5", "Under 4.5"), _leg(3), _leg(4)]
    assert check_slip({}, _pick(even)) == []                                      # two of each: fine


def test_an_empty_slip_is_not_judged_here():
    assert check_slip({"max_legs": 5}, _pick([])) == []


def test_slips_built_through_the_shared_builder_keep_to_their_settings(db_session):
    _quote_everything(db_session, _varied(db_session, n=40))
    for settings in (
        {"max_legs": 6, "min_probability": 0.6},
        {"target_odds": 6, "min_probability": 0.6},
        {"target_odds": 15, "max_legs": 12, "min_probability": 0.7},
        {"max_legs": 5, "min_probability": 0.6, "avoid": [{"market": "Match Result", "selection": None}]},
    ):
        pick = slip_builder.build(db_session, {**settings, "leagues": ["English Premier League"]})
        assert pick.legs, settings
        assert check_slip({**settings, "leagues": ["English Premier League"]}, pick) == [], settings


def test_a_short_ordinary_slip_offers_what_would_reach_the_count(db_session, auth_headers):
    from fastapi.testclient import TestClient
    from app.main import app

    _varied(db_session, n=40)
    settings = {"max_legs": 20, "min_probability": 0.9, "leagues": ["English Premier League"]}
    short = slip_builder.build(db_session, settings)
    assert len(short.legs) < 20 and short.alternatives
    floor_offer = next(a for a in short.alternatives if "min_probability" in a["changes"])
    lowered = slip_builder.build(db_session, {**settings, **floor_offer["changes"]})
    assert len(lowered.legs) > len(short.legs)          # the offer really gives more games
    assert f"({len(lowered.legs)} games)" in floor_offer["label"]
    assert floor_offer["changes"]["min_probability"] < 0.9
    # Through the API too, on an ordinary (unpriced) slip.
    out = TestClient(app).post("/api/betcodes/suggest", json=settings, headers=auth_headers).json()
    assert out["alternatives"] and "combined_odds" not in out
    # A slip that already has the count offers nothing.
    assert slip_builder.build(db_session, {**settings, "max_legs": 2, "min_probability": 0.5}).alternatives == []
