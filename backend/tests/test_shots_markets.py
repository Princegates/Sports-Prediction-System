"""Shots markets (total shots, shots on target, each team's shots on target, most shots on target), and grading
for them and for corners: from the match's counted stats, which API-Football sends with a finished fixture."""

from __future__ import annotations

import datetime as dt

import pytest

from app.data.api_football_ingest import matches_missing_halftime, store_match_stats, sync_live_matches
from app.db.models import AdminPick, Match, Team
from app.outcomes.grading import grade_outcome
from app.outcomes.registry import outcomes_from_prediction
from app.pick_settlement import settle_admin_pick
from app.prediction_models import shots_model
from app.timeutil import utcnow
from tests.test_halftime_settlement import ScriptedClient
from tests.test_select_band_legs import _prediction


def _stats(**kw):
    from types import SimpleNamespace

    base = dict(home_corners=None, away_corners=None, home_shots=None, away_shots=None,
                home_shots_on_target=None, away_shots_on_target=None)
    return SimpleNamespace(**{**base, **kw})


# --- markets ---------------------------------------------------------------------------------------------------

def test_a_prediction_with_shots_expectations_offers_the_shots_markets():
    p = _prediction(1, 0.5, 0.25, 0.25, full_catalog=True)
    p.model_breakdown["poisson"].update(lambda_home_shots=13.0, lambda_away_shots=10.5,
                                        lambda_home_sot=4.6, lambda_away_sot=3.6)
    by = {(o.market, o.selection): o.probability for o in outcomes_from_prediction(p)}
    assert 0.5 < by[("Total Shots 22.5", "Over 22.5")] < 0.65  # 23.5 expected
    assert by[("Total Shots on Target 6.5", "Over 6.5")] == pytest.approx(1 - by[("Total Shots on Target 6.5", "Under 6.5")])
    assert by[("Home Shots on Target 2.5", "Over 2.5")] > by[("Away Shots on Target 2.5", "Over 2.5")]
    most = [by[("Most Shots on Target", s)] for s in ("Home", "Away", "Equal")]
    assert sum(most) == pytest.approx(1.0) and most[0] > most[1]


def test_without_shots_history_there_are_no_shots_markets():
    p = _prediction(1, 0.5, 0.25, 0.25, full_catalog=True)
    assert not any("Shots" in o.market for o in outcomes_from_prediction(p))


def test_the_model_reads_each_sides_shots_from_the_leagues_history(db_session):
    league = "English Premier League"
    teams = [Team(name=n, league=league, aliases=[]) for n in ("Shooters", "Blockers", "Others")]
    db_session.add_all(teams)
    db_session.commit()
    s, b, o = teams
    for i in range(12):
        when = utcnow() - dt.timedelta(days=7 * (i + 1))
        db_session.add_all([
            Match(league=league, season="2026", date=when, home_team_id=s.id, away_team_id=o.id, status="FINISHED",
                  home_score=1, away_score=0, home_shots=20, away_shots=8, home_shots_on_target=8,
                  away_shots_on_target=2),
            Match(league=league, season="2026", date=when, home_team_id=o.id, away_team_id=b.id, status="FINISHED",
                  home_score=0, away_score=0, home_shots=10, away_shots=9, home_shots_on_target=3,
                  away_shots_on_target=3),
        ])
    db_session.commit()
    shots = shots_model.expected_shots(db_session, s.id, b.id, league, utcnow())
    sot = shots_model.expected_shots_on_target(db_session, s.id, b.id, league, utcnow())
    assert shots is not None and sot is not None and shots[0] > shots[1] and sot[0] > sot[1]
    assert shots_model.expected_shots(db_session, s.id, b.id, "Ghana Premier League", utcnow()) is None


# --- grading ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("market, selection, expected", [
    ("Total Corners 9.5", "Over 9.5", True),
    ("Total Corners 11.5", "Over 11.5", False),
    ("Most Corners", "Home", True),
    ("Total Shots 22.5", "Under 22.5", True),
    ("Total Shots on Target 6.5", "Over 6.5", True),
    ("Home Shots on Target 4.5", "Over 4.5", True),
    ("Away Shots on Target 2.5", "Under 2.5", False),
    ("Most Shots on Target", "Equal", False),
    ("Most Shots on Target", "Home", True),
])
def test_corners_and_shots_are_graded_from_the_match_stats(market, selection, expected):
    stats = _stats(home_corners=7, away_corners=4, home_shots=12, away_shots=9,
                   home_shots_on_target=5, away_shots_on_target=3)
    assert grade_outcome(market, selection, home_score=1, away_score=0, stats=stats) is expected


def test_without_the_stats_they_wait_rather_than_guess():
    assert grade_outcome("Total Corners 9.5", "Over 9.5", home_score=1, away_score=0) is None
    assert grade_outcome("Total Shots 22.5", "Over 22.5", home_score=1, away_score=0, stats=_stats()) is None
    # A goals market is untouched by any of this.
    assert grade_outcome("Total Goals 0.5", "Over 0.5", home_score=1, away_score=0, stats=_stats()) is True


# --- the stats API-Football sends with a finished fixture --------------------------------------------------------

def _row(fixture_id, *, home_id=10, away_id=20):
    return {
        "fixture": {"id": fixture_id, "date": utcnow().isoformat() + "+00:00", "status": {"short": "FT"}},
        "teams": {"home": {"id": home_id, "name": "FC Alverca"}, "away": {"id": away_id, "name": "Moreirense FC"}},
        "goals": {"home": 2, "away": 1},
        "score": {"halftime": {"home": 1, "away": 0}},
        "statistics": [
            {"team": {"id": away_id}, "statistics": [
                {"type": "Shots on Goal", "value": 3}, {"type": "Total Shots", "value": 9},
                {"type": "Corner Kicks", "value": 4}, {"type": "Ball Possession", "value": "45%"}]},
            {"team": {"id": home_id}, "statistics": [
                {"type": "Shots on Goal", "value": 6}, {"type": "Total Shots", "value": "14"},
                {"type": "Corner Kicks", "value": 7}]},
        ],
    }


def test_the_stats_of_a_finished_fixture_are_kept_by_side():
    match = Match(league="x", season="1", date=utcnow(), home_team_id=1, away_team_id=2, status="FINISHED")
    assert store_match_stats(match, _row(1)) is True
    assert (match.home_corners, match.away_corners) == (7, 4)
    assert (match.home_shots, match.away_shots) == (14, 9)
    assert (match.home_shots_on_target, match.away_shots_on_target) == (6, 3)
    assert store_match_stats(match, _row(1)) is False  # never overwritten


def test_a_corners_leg_settles_once_the_stats_arrive(db_session):
    home = Team(name="FC Alverca", league="Portuguese Primeira Liga", aliases=[])
    away = Team(name="Moreirense FC", league="Portuguese Primeira Liga", aliases=[])
    db_session.add_all([home, away])
    db_session.commit()
    match = Match(league="Portuguese Primeira Liga", season="2026", date=utcnow() - dt.timedelta(days=1),
                  home_team_id=home.id, away_team_id=away.id, status="FINISHED", home_score=2, away_score=1,
                  ht_home_score=1, ht_away_score=0, api_fixture_id=7001)
    db_session.add(match)
    db_session.commit()
    pick = AdminPick(legs=[{"match_id": match.id, "market": "Total Corners 9.5", "selection": "Over 9.5",
                            "model_probability": 0.6}],
                     priced=False, label="Pick", source="system_random_daily_1",
                     expires_at=utcnow() + dt.timedelta(days=1))
    db_session.add(pick)
    db_session.commit()
    settle_admin_pick(db_session, pick)
    db_session.commit()
    assert pick.result == "unresolved"

    assert [m.id for m in matches_missing_halftime(db_session)] == [match.id]
    report = sync_live_matches(db_session, ScriptedClient({7001: _row(7001)}))
    assert report.halftimes_filled == 1
    assert settle_admin_pick(db_session, pick) is True and pick.result == "won"  # 7 + 4 = 11 corners


# --- AI Picks never use shots markets ---------------------------------------------------------------------------

def test_the_ai_picks_slips_never_use_shots_markets(db_session):
    """Shots markets are for AI Generation and the Markets page; the scheduled AI Picks (risk tiers, random picks,
    high-odds slips) leave them out -- even when shots are the only kind left."""

    from app.betcode.selection import (
        AI_PICKS_MAX_PER_KIND, SlipCriteria, select_band_legs, select_floor_leg_slip, select_random_legs,
    )
    from app.db.models import MatchOdds
    from tests.test_select_band_legs import add_matches

    games = add_matches(db_session, 30, 0.55, 0.25, 0.20, full_catalog=True, hours_ahead=30)
    for p in db_session.query(__import__("app.db.models", fromlist=["Prediction"]).Prediction).all():
        p.model_breakdown = {**p.model_breakdown, "poisson": {
            **p.model_breakdown["poisson"], "lambda_home_shots": 13.0, "lambda_away_shots": 10.5,
            "lambda_home_sot": 4.6, "lambda_away_sot": 3.6}}
    db_session.commit()
    from app.betcode.selection import _build_random_pool as pool_of

    # A price on every pick on offer, shots included, as real odds imports give.
    for legs in pool_of(db_session, min_probability=0.5, markets=(), leagues=(), league=None, days_ahead=3,
                        whole_catalog=True).values():
        for leg in legs:
            db_session.add(MatchOdds(match_id=leg.match_id, bookmaker="Bet9ja", market=leg.market,
                                     selection=leg.selection, decimal_odds=round(0.95 / leg.model_probability, 2)))
    db_session.commit()

    # Without the rule, shots markets are candidates; with it, none are (so the rule is what keeps them out).
    from app.betcode.selection import _build_random_pool

    def pool_markets(no_shots):
        pool = _build_random_pool(db_session, min_probability=0.55, markets=(), leagues=(), league=None,
                                  days_ahead=3, whole_catalog=True, no_shots=no_shots)
        return {leg.market for legs in pool.values() for leg in legs}

    assert any("Shots" in m for m in pool_markets(False))
    assert not any("Shots" in m for m in pool_markets(True))

    band = select_band_legs(db_session, min_probability=0.55, max_probability=0.9, min_legs=10, max_legs=15,
                            days_ahead=3, whole_catalog=True, max_per_kind=AI_PICKS_MAX_PER_KIND, no_shots=True)
    rand = select_random_legs(db_session, min_probability=0.55, min_legs=10, max_legs=15, days_ahead=3,
                              whole_catalog=True, max_per_kind=AI_PICKS_MAX_PER_KIND, no_shots=True)
    jackpot = select_floor_leg_slip(db_session, SlipCriteria(bookmaker="system", target_odds=5, days_ahead=3), 2, 10, 5,
                                    max_per_kind=AI_PICKS_MAX_PER_KIND, no_shots=True)
    for slip in (band, rand, jackpot):
        assert slip.legs and not any("Shots" in leg.market for leg in slip.legs)


def test_the_ai_picks_jobs_ask_for_no_shots():
    import inspect
    from pathlib import Path

    from app import random_picks, risk_picks

    script = Path(__file__).resolve().parents[1] / "scripts" / "generate_high_risk_slips.py"
    for source in (inspect.getsource(risk_picks), inspect.getsource(random_picks), script.read_text()):
        assert "no_shots=True" in source
