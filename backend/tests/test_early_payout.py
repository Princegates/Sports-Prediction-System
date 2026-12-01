"""SportyBet's 1UP / 2UP early-payout bets: the chance, the grading, the
registry entries, the stronger-team rule and the booking ids."""

from __future__ import annotations

import math
import random

import pytest

from app.betcode import sportybet as sb
from app.outcomes.early_payout import EARLY_PAYOUT_MARKETS, up_probabilities
from app.outcomes.engine import generation_outcomes, secondary_outcomes, select_global_most_likely
from app.outcomes.grading import grade_outcome
from app.outcomes.registry import build_outcome_registry, matrix_derived_outcomes
from app.prediction_models.poisson_model import build_score_matrix, markets_from_matrix


def _brute_force(lh: float, la: float, up: int, max_goals: int = 12) -> tuple[float, float]:
    """The same question answered by walking every order of goals explicitly."""

    total = lh + la
    p = lh / total
    home_paid = away_paid = mass = 0.0

    def walk(n_left: int, diff: int, h_led: bool, a_led: bool, prob: float, weight: float) -> None:
        nonlocal home_paid, away_paid
        if n_left == 0:
            if h_led or diff > 0:
                home_paid += weight * prob
            if a_led or diff < 0:
                away_paid += weight * prob
            return
        for by_home, pr in ((True, p), (False, 1 - p)):
            d = diff + (1 if by_home else -1)
            walk(n_left - 1, d, h_led or d >= up, a_led or -d >= up, prob * pr, weight)

    for n in range(max_goals + 1):
        weight = math.exp(-total) * total**n / math.factorial(n)
        mass += weight
        walk(n, 0, False, False, 1.0, weight)
    return home_paid / mass, away_paid / mass


@pytest.mark.parametrize("lh, la, up", [(1.6, 1.1, 1), (1.6, 1.1, 2), (2.3, 0.7, 1), (0.8, 2.0, 2), (1.2, 1.2, 1)])
def test_the_early_payout_chance_matches_walking_every_order_of_goals(lh, la, up):
    home, away = up_probabilities(lh, la, up, max_goals=12)
    expected_home, expected_away = _brute_force(lh, la, up)
    assert home == pytest.approx(expected_home, abs=1e-9)
    assert away == pytest.approx(expected_away, abs=1e-9)


def test_the_early_payout_chance_matches_a_simulation():
    rng = random.Random(7)
    lh, la, n = 1.7, 1.0, 120_000
    paid = 0
    for _ in range(n):
        goals, t = 0, rng.expovariate(1.0)
        while t < lh + la:  # a Poisson count of goals in the match
            goals += 1
            t += rng.expovariate(1.0)
        diff, led = 0, False
        for _ in range(goals):
            diff += 1 if rng.random() < lh / (lh + la) else -1
            led = led or diff >= 1
        paid += led or diff > 0
    assert up_probabilities(lh, la, 1)[0] == pytest.approx(paid / n, abs=0.01)


def test_a_team_is_never_less_likely_to_be_paid_than_to_win_and_1up_beats_2up():
    for lh, la in [(1.6, 1.1), (2.4, 0.6), (0.9, 1.9)]:
        m = build_score_matrix(lh, la)
        n = len(m)
        win_home = sum(m[h][a] for h in range(n) for a in range(n) if h > a)
        win_away = sum(m[h][a] for h in range(n) for a in range(n) if h < a)
        one = up_probabilities(lh, la, 1)
        two = up_probabilities(lh, la, 2)
        assert one[0] >= two[0] >= win_home - 0.01 and one[1] >= two[1] >= win_away - 0.01
    assert up_probabilities(0.0, 0.0, 1) == (0.0, 0.0)


@pytest.mark.parametrize(
    "market, selection, home, away, ht, expected",
    [
        ("1X2 - 1UP", "Home", 2, 0, (1, 0), True),      # won
        ("1X2 - 1UP", "Home", 1, 1, (1, 0), True),      # drew, but was ahead at half-time
        ("1X2 - 1UP", "Home", 0, 1, (0, 0), False),     # never scored: cannot have led
        ("1X2 - 1UP", "Home", 1, 2, (0, 1), None),      # scored once and lost: depends on when
        ("1X2 - 2UP", "Home", 1, 0, (1, 0), True),      # won
        ("1X2 - 2UP", "Home", 1, 1, (1, 0), False),     # one goal can never be a 2-goal lead
        ("1X2 - 2UP", "Home", 2, 2, (2, 0), True),      # two up at half-time
        ("1X2 - 2UP", "Home", 2, 3, (1, 1), None),
        ("1X2 - 1UP", "Away", 0, 2, (0, 1), True),
        ("1X2 - 1UP", "Away", 1, 0, (0, 0), False),
    ],
)
def test_grading_settles_what_the_score_settles_and_leaves_the_rest_to_a_person(market, selection, home, away, ht, expected):
    verdict = grade_outcome(market, selection, home_score=home, away_score=away, ht_home_score=ht[0], ht_away_score=ht[1])
    assert verdict is expected


def test_the_registry_offers_both_markets_for_home_and_away_only():
    outcomes = matrix_derived_outcomes(2.2, 0.8, matches_available=20)
    by = {(o.market, o.selection): o.probability for o in outcomes}
    for market in EARLY_PAYOUT_MARKETS:
        assert (market, "Home") in by and (market, "Away") in by and (market, "Draw") not in by
    assert by[("1X2 - 1UP", "Home")] > by[("1X2 - 2UP", "Home")] > 0.6


def test_early_payout_never_becomes_the_headline_or_an_also_likely_pick():
    outcomes = build_outcome_registry(0.7, 0.2, 0.1, {"2.5": 0.5}, 0.5, 0.5, {"1-0": 0.1}, matches_available=20)
    outcomes += matrix_derived_outcomes(2.6, 0.5, matches_available=20)
    headline = select_global_most_likely([o for o in outcomes if o.market not in EARLY_PAYOUT_MARKETS])
    assert headline.market not in EARLY_PAYOUT_MARKETS
    assert not [o for o in secondary_outcomes(outcomes, exclude=(headline.market, headline.selection), n=200)
                if o.market in EARLY_PAYOUT_MARKETS]


def test_generated_slips_back_only_the_stronger_team_with_these_bets():
    home_strong = {(o.market, o.selection) for o in generation_outcomes(_with_match_result(2.2, 0.8))}
    assert ("1X2 - 1UP", "Home") in home_strong and ("1X2 - 2UP", "Home") in home_strong
    assert ("1X2 - 1UP", "Away") not in home_strong and ("1X2 - 2UP", "Away") not in home_strong

    away_strong = {(o.market, o.selection) for o in generation_outcomes(_with_match_result(0.8, 2.2))}
    assert ("1X2 - 1UP", "Away") in away_strong and ("1X2 - 1UP", "Home") not in away_strong


def _with_match_result(lh: float, la: float):
    g = markets_from_matrix(build_score_matrix(lh, la), lh, la)
    return build_outcome_registry(
        g.home_win, g.draw, g.away_win, g.over_probabilities, g.btts_yes, g.btts_no,
        g.correct_score_probabilities, matches_available=20,
    ) + matrix_derived_outcomes(lh, la, matches_available=20)


def test_the_bets_book_on_sportybet_with_its_own_market_ids():
    assert sb.translate("1X2 - 1UP", "Home") == ("60200", None, "1")
    assert sb.translate("1X2 - 1UP", "Away") == ("60200", None, "3")
    assert sb.translate("1X2 - 2UP", "Home") == ("60100", None, "1")
    assert sb.translate("1X2 - 2UP", "Away") == ("60100", None, "3")
