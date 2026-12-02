"""Picks the teams justify. A line nearly every match clears (Over 0.5, Under 4.5) scores high whoever is
playing, so ranking by raw probability favoured them. The "team edge" is how far a match's calibrated
probability sits above that line's usual rate across the coming fixtures: what team strength, form and goals
scored add to it."""

from __future__ import annotations

import datetime as dt

import pytest

from app.betcode import selection
from app.betcode.selection import (
    MIN_REFERENCE_MATCHES, MIN_TEAM_EDGE, select_legs_accumulator, select_legs_by_confidence, select_random_legs,
    team_edge, typical_rates,
)
from app.db.models import Match, Prediction, Team
from app.timeutil import utcnow

BASE = utcnow()
# The goal lines every match shares: Over 0.5 is 96% and Under 4.5 is 91% whoever plays.
LINES = {"0.5": 0.96, "1.5": 0.78, "2.5": 0.55, "3.5": 0.28, "4.5": 0.09}


def _add_match(db, i, home=0.5, over15=0.78, days=2.0):
    home_team = Team(name=f"Home{i}", league="English Premier League", aliases=[])
    away_team = Team(name=f"Away{i}", league="English Premier League", aliases=[])
    db.add_all([home_team, away_team])
    db.commit()
    m = Match(league="English Premier League", season="2025-26", date=BASE + dt.timedelta(days=days, minutes=i),
              home_team_id=home_team.id, away_team_id=away_team.id, status="SCHEDULED")
    db.add(m)
    db.commit()
    draw = (1 - home) * 0.55
    db.add(Prediction(
        match_id=m.id, model_version="test", home_win=home, draw=draw, away_win=1 - home - draw,
        over_probabilities={**LINES, "1.5": over15}, btts_yes=0.55, btts_no=0.45,
        correct_score_probabilities={"2-1": 0.11}, most_likely_score="2-1", most_likely_score_probability=0.11,
        global_outcome_market="Match Result", global_outcome_selection="Home Win", global_outcome_probability=home,
        confidence="HIGH", data_quality_score=1.0, model_agreement_score=0.9,
        explanation={"positive": [], "negative": []}, model_breakdown={},
    ))
    db.commit()
    return m


@pytest.fixture()
def fixtures(db_session):
    """16 scheduled matches: a spread of home strength from 0.30 to 0.90."""
    return [_add_match(db_session, i, home=0.30 + 0.04 * i) for i in range(16)]


# --- the usual rate and the edge ----------------------------------------------------------------


def test_the_usual_rate_is_the_average_over_the_coming_fixtures(db_session, fixtures):
    rates = typical_rates(db_session)
    assert rates[("Match Result", "Home Win")] == pytest.approx(sum(0.30 + 0.04 * i for i in range(16)) / 16)
    assert rates[("Total Goals 0.5", "Over 0.5")] == pytest.approx(0.96)
    assert rates[("Total Goals 4.5", "Under 4.5")] == pytest.approx(0.91)


def test_a_thin_schedule_gives_no_usual_rate_so_nothing_changes(db_session):
    for i in range(MIN_REFERENCE_MATCHES - 1):
        _add_match(db_session, i)
    assert typical_rates(db_session) == {}


def test_team_edge_is_the_gap_above_the_usual_rate_and_zero_when_unknown():
    rates = {("Match Result", "Home Win"): 0.45}
    assert team_edge(rates, "Match Result", "Home Win", 0.78) == pytest.approx(0.33)
    assert team_edge(rates, "Match Result", "Home Win", 0.40) == pytest.approx(-0.05)
    assert team_edge(rates, "Total Goals 1.5", "Over 1.5", 0.9) == 0.0


# --- what the default search now picks -------------------------------------------------------------


def test_lines_nearly_every_match_clears_are_no_longer_picked_by_default(db_session, fixtures):
    pick = select_legs_by_confidence(db_session, min_probability=0.6, max_legs=15, whole_catalog=True)
    assert pick.legs, "the strong home sides should still produce legs"
    rates = typical_rates(db_session)
    assert not {leg.market for leg in pick.legs} & {"Total Goals 0.5", "Total Goals 4.5"}
    for leg in pick.legs:
        assert team_edge(rates, leg.market, leg.selection, leg.model_probability) >= MIN_TEAM_EDGE - 1e-9


def test_with_too_few_fixtures_the_search_is_unchanged(db_session):
    """Under-12 schedules keep the old rule (nothing to measure "usual" from), so Under 4.5 is still eligible."""

    for i in range(5):
        _add_match(db_session, i, home=0.5)
    pick = select_legs_by_confidence(db_session, min_probability=0.6, max_legs=5, whole_catalog=True)
    assert pick.legs and any(leg.market == "Total Goals 4.5" for leg in pick.legs)


def test_a_market_the_member_chose_is_never_second_guessed(db_session, fixtures):
    pick = select_legs_by_confidence(db_session, min_probability=0.6, max_legs=5, markets=("Total Goals 4.5",))
    assert pick.legs and {leg.market for leg in pick.legs} == {"Total Goals 4.5"}


def test_the_best_supported_leg_comes_first_not_merely_the_likeliest(db_session, fixtures):
    """Over 1.5 at 78% is on every match; a 90% home win is the strongest team and the likeliest of the
    chosen legs. Ranked by probability plus edge, the home win leads."""

    pick = select_legs_by_confidence(
        db_session, min_probability=0.6, max_legs=3, markets=("Match Result", "Total Goals 1.5", "Double Chance"),
    )
    rates = typical_rates(db_session)
    scores = [leg.model_probability + team_edge(rates, leg.market, leg.selection, leg.model_probability)
              for leg in pick.legs]
    assert scores == sorted(scores, reverse=True)
    assert pick.legs[0].market in {"Match Result", "Double Chance"}


def test_random_slips_also_skip_lines_the_teams_dont_move(db_session, fixtures):
    pick = select_random_legs(
        db_session, min_probability=0.6, min_legs=5, max_legs=10, whole_catalog=True, team_driven=True
    )
    assert pick.legs
    assert not {leg.market for leg in pick.legs} & {"Total Goals 0.5", "Total Goals 4.5"}


# --- the accumulator ------------------------------------------------------------------------------------


def test_the_accumulator_prefers_the_game_the_teams_lift_when_two_are_equally_near_the_middle(db_session):
    # Twelve ordinary games a few days out set the usual Over 1.5 rate (about 78%) but are outside the search
    # window; the two real candidates are tomorrow's. Both are exactly as far (5 points) from the 77% middle,
    # so without the team edge the lower match id wins; the one the teams lift above the usual rate must.
    for i in range(12):
        _add_match(db_session, i, over15=0.78, days=5)
    behind = _add_match(db_session, 100, over15=0.72, days=0.5)   # below the usual rate
    lifted = _add_match(db_session, 101, over15=0.82, days=0.5)   # above it
    assert behind.id < lifted.id

    pick = select_legs_accumulator(db_session, max_legs=1, markets=("Total Goals 1.5",), days_ahead=1)
    assert [leg.match_id for leg in pick.legs] == [lifted.id]


# --- the explainer gets the usual rate too ----------------------------------------------------------------


def test_the_fact_sheet_says_what_the_line_usually_is_when_it_is_known(db_session, fixtures):
    from app import match_explainer

    match = fixtures[-1]
    prediction = db_session.query(Prediction).filter_by(match_id=match.id).one()
    facts = match_explainer.facts_for(db_session, match, prediction, "Match Result", "Home Win")
    usual = sum(0.30 + 0.04 * i for i in range(16)) / 16
    assert facts["pick"]["usual_for_any_match_pct"] == pytest.approx(round(usual * 100, 1))


def test_the_scheduled_scripts_slips_keep_their_own_rules(db_session, fixtures):
    """Only what a member generates is team-driven; the band-defined risk slips and random picks the
    scripts build for AI Picks are unchanged, so the public track record isn't altered by this."""

    def markets(team_driven):
        pool = selection._build_random_pool(
            db_session, min_probability=0.6, markets=(), leagues=(), league=None, days_ahead=7,
            whole_catalog=True, team_driven=team_driven,
        )
        return {leg.market for legs in pool.values() for leg in legs}

    assert "Total Goals 4.5" in markets(False)          # how the scripts call it: unchanged
    assert "Total Goals 4.5" not in markets(True)       # what a member's search does now
