"""select_legs_accumulator: a long slip of likely-but-not-certain legs (66-84%),
one per game, the kind of bet matched to the game."""

import datetime as dt
from collections import Counter

import pytest

from app.betcode.selection import (
    ACCUMULATOR_CEILING, ACCUMULATOR_FLOOR, ACCUMULATOR_MARKETS, select_legs_accumulator,
)
from app.db.models import Match, Prediction, Team
from app.outcomes.early_payout import up_probabilities
from app.timeutil import utcnow

LEAGUE = "English Premier League"

STRONG_HOME = (2.4, 0.8)    # home win ~73%
FAVOURITE_HOME = (2.0, 0.9)  # ~63%
SLIGHT_HOME = (1.8, 1.0)     # ~56%
OPEN = (1.5, 1.4)
SLIGHT_AWAY = (1.0, 1.8)
FAVOURITE_AWAY = (0.9, 2.0)
STRONG_AWAY = (0.8, 2.4)
BALANCED = (1.6, 1.1)
PROFILES = (STRONG_HOME, FAVOURITE_HOME, SLIGHT_HOME, OPEN, SLIGHT_AWAY, FAVOURITE_AWAY, STRONG_AWAY, BALANCED)


def _prediction(match_id: int, lam_h: float, lam_a: float) -> Prediction:
    from math import exp, factorial
    n = 12
    ph = [exp(-lam_h) * lam_h ** k / factorial(k) for k in range(n)]
    pa = [exp(-lam_a) * lam_a ** k / factorial(k) for k in range(n)]
    home = sum(ph[i] * pa[j] for i in range(n) for j in range(n) if i > j)
    draw = sum(ph[i] * pa[i] for i in range(n))
    away = max(0.0, 1 - home - draw)
    over = {t: 1 - sum(ph[i] * pa[j] for i in range(n) for j in range(n) if i + j <= int(float(t)))
            for t in ("1.5", "2.5", "3.5")}
    btts = (1 - ph[0]) * (1 - pa[0])
    return Prediction(
        match_id=match_id, model_version="test", home_win=home, draw=draw, away_win=away,
        over_probabilities=over, btts_yes=btts, btts_no=1 - btts,
        correct_score_probabilities={"2-1": 0.11}, most_likely_score="2-1", most_likely_score_probability=0.11,
        global_outcome_market="Match Result", global_outcome_selection="Home Win",
        global_outcome_probability=max(home, draw, away),
        confidence="HIGH", data_quality_score=1.0, model_agreement_score=0.9,
        explanation={"positive": [], "negative": []},
        model_breakdown={"poisson": {"lambda_home": lam_h, "lambda_away": lam_a}},
    )


PROFILE_OF: dict[int, tuple[float, float]] = {}


def add_games(db, lambdas, count, *, start=0):
    created = []
    for i in range(start, start + count):
        h = Team(name=f"Home{lambdas}{i}", league=LEAGUE, aliases=[])
        a = Team(name=f"Away{lambdas}{i}", league=LEAGUE, aliases=[])
        db.add_all([h, a])
        db.commit()
        match = Match(
            league=LEAGUE, season="2025-26", date=utcnow() + dt.timedelta(hours=3 + (i % 20)),
            home_team_id=h.id, away_team_id=a.id, status="SCHEDULED",
        )
        db.add(match)
        db.commit()
        db.add(_prediction(match.id, *lambdas))
        db.commit()
        PROFILE_OF[match.id] = lambdas
        created.append(match)
    return created


def build(db, max_legs, **kw):
    kw.setdefault("days_ahead", 2)
    return select_legs_accumulator(db, max_legs=max_legs, **kw)


def mix(db, each=5):
    for i, profile in enumerate(PROFILES):
        add_games(db, profile, each, start=i * 100)


@pytest.mark.parametrize("count", [16, 30])
def test_every_leg_sits_in_the_band_one_per_game(db_session, count):
    mix(db_session)
    pick = build(db_session, count)
    assert len(pick.legs) == count
    assert all(ACCUMULATOR_FLOOR <= l.model_probability <= ACCUMULATOR_CEILING for l in pick.legs)
    assert len({l.match_id for l in pick.legs}) == count
    assert {l.market for l in pick.legs} <= set(ACCUMULATOR_MARKETS)
    assert [l.kickoff for l in pick.legs] == sorted(l.kickoff for l in pick.legs)


def test_no_market_takes_more_than_a_third_of_the_slip(db_session):
    mix(db_session)
    pick = build(db_session, 30)
    assert max(Counter(l.market for l in pick.legs).values()) <= 10
    assert len({l.market for l in pick.legs}) >= 4


def test_the_bet_is_matched_to_the_game(db_session):
    mix(db_session)
    pick = build(db_session, 30)
    by_market = {}
    for leg in pick.legs:
        by_market.setdefault(leg.market, []).append(leg)

    # Early payout goes on the side that is the favourite, never the underdog.
    for leg in by_market.get("1X2 - 1UP", []) + by_market.get("1X2 - 2UP", []):
        lam_h, lam_a = PROFILE_OF[leg.match_id]
        assert (leg.selection == "Home") == (lam_h > lam_a)
    # "Home/Away Team or Over 2.5" likewise: the stronger side only.
    for leg in by_market.get("Home Team or Over 2.5", []):
        lam_h, lam_a = PROFILE_OF[leg.match_id]
        assert lam_h > lam_a
    for leg in by_market.get("Away or Over 2.5", []):
        lam_h, lam_a = PROFILE_OF[leg.match_id]
        assert lam_a > lam_h
    assert by_market.get("1X2 - 1UP") or by_market.get("1X2 - 2UP")


def test_a_team_to_score_bet_is_for_the_weaker_side(db_session):
    mix(db_session)
    pick = build(db_session, 30)
    for leg in pick.legs:
        lam_h, lam_a = PROFILE_OF[leg.match_id]
        if leg.market == "Home Goals 0.5":
            assert lam_h < lam_a
        if leg.market == "Away Goals 0.5":
            assert lam_a < lam_h


def test_only_the_markets_chosen_are_used(db_session):
    mix(db_session)
    chosen = ("1X2 - 1UP", "Total Goals 1.5")
    pick = build(db_session, 16, markets=chosen)
    assert pick.legs
    assert {l.market for l in pick.legs} <= set(chosen)
    # Two markets between sixteen legs: neither is capped below half the slip.
    assert len(pick.legs) >= 10


def test_a_slip_short_of_games_says_so(db_session):
    add_games(db_session, OPEN, 4)
    pick = build(db_session, 16)
    assert len(pick.legs) <= 4
    assert any("fewer than" in w for w in pick.warnings)

