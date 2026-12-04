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


def test_an_ordinary_slip_must_use_a_different_kind_of_bet_on_each_game():
    legs = [_leg(1, "Total Goals 1.5", "Over 1.5"), _leg(2, "Total Goals 4.5", "Under 4.5"), _leg(3)]
    assert any("used 2 times" in p for p in check_slip({}, _pick(legs)))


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
