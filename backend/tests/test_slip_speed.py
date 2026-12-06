"""How long building a slip takes, without changing what it builds.

ht_ft_joint_outcomes sums the half-time x second-half scoreline grid with arrays instead of walking it cell by
cell (it ran for every game on every slip built, and was most of a slip's time). It must give exactly what the walk
gave: the same outcomes, in the same order, with the same chances. The walk is kept here as the reference. And a
short slip's alternatives stop at a time budget."""

from __future__ import annotations

import random
import time

import pytest

from app.outcomes.registry import (
    _DOUBLE_CHANCE_MEMBERS,
    _DOUBLE_CHANCE_PHRASE,
    _HT_FT_GOALS_LINE,
    _HT_OR_FT_MEANING,
    _HT_RESULT_GOALS_LINES,
    _HT_VS_2H_GOALS_LINE,
    _RESULT_PHRASE,
    _RESULT_SHORT,
    _SECOND_HALF_PHRASE,
    HT_OR_FT_MARKET,
    Outcome,
    ht_ft_joint_outcomes,
    second_half_lambdas,
)
from app.prediction_models.poisson_model import HT_MAX_GOALS, build_score_matrix


def reference_ht_ft_joint_outcomes(
    lambda_home: float,
    lambda_away: float,
    lambda_home_ht: float,
    lambda_away_ht: float,
    matches_available: int,
) -> list[Outcome]:
    """Every market that needs BOTH halves at once: the classic HT/FT grid,
    every combo built on top of it, half-time-result-plus-full-time-stat
    combos, first-half-vs-second-half markets, and "which half had more
    goals".

    Built from exactly the two pieces every other half-time market here
    already uses -- nothing new is estimated. The second half's own lambda
    is simply the remainder, ``lambda - lambda_ht``: goals in two
    non-overlapping stretches of an independent Poisson process add up the
    same way the whole match's scoring rate does, which is the identical
    arithmetic that produced ``lambda_home_ht`` in the first place (see
    ``ensemble.py``'s use of ``ht_goal_fraction``). No new statistic is fit
    and no minute-level event data is required -- see this module's
    docstring, and ``matrix_derived_outcomes``'s, for why that line isn't
    crossed elsewhere either.

    The full joint (HT scoreline, 2H scoreline) distribution is walked once,
    in a single pass, and every combo below reads off that same walk rather
    than five separate approximations of it.

    Two of the resulting groups -- HT/FT combined with Double Chance, either
    half's -- are unions of each other the same way plain Double Chance is
    (see ``DOMINANT_UNION_GROUPS``): each event satisfies more than one of a
    group's own selections, so those groups don't sum to 1 and are excluded
    from headline/secondary-outcome ranking the same way.

    Deliberately not included: "HT + FT Result" (identical to HT/FT itself --
    same joint distribution, same numbers, so it isn't built a second time
    under a second name).
    """

    ht_matrix = build_score_matrix(lambda_home_ht, lambda_away_ht, max_goals=HT_MAX_GOALS)
    lambda_home_2h, lambda_away_2h = second_half_lambdas(lambda_home, lambda_away, lambda_home_ht, lambda_away_ht)
    h2_matrix = build_score_matrix(lambda_home_2h, lambda_away_2h, max_goals=HT_MAX_GOALS)
    ht_max = len(ht_matrix) - 1
    h2_max = len(h2_matrix) - 1

    def result_of(h: int, a: int) -> str:
        return "Home" if h > a else ("Away" if h < a else "Draw")

    def goals_bucket(total: int) -> str:
        return str(total) if total < 5 else "5+"

    ht_ft_p: dict[tuple[str, str], float] = {}
    ht_ft_dc_p: dict[tuple[str, str], float] = {}
    ht_result_goals_p: dict[tuple[str, str, bool], float] = {}
    ht_result_btts_p: dict[tuple[str, bool], float] = {}
    ht_dc_btts_p: dict[tuple[str, bool], float] = {}
    ht_ft_goals_p: dict[tuple[str, str, bool], float] = {}
    ht_ft_btts_p: dict[tuple[str, str, bool], float] = {}
    ht_ft_exact_p: dict[tuple[str, str, str], float] = {}
    ht_2h_result_p: dict[tuple[str, str], float] = {}
    ht_2h_goals_p: dict[tuple[bool, bool], float] = {}
    half_most_goals_p = {"1st Half": 0.0, "2nd Half": 0.0, "Equal": 0.0}

    for h1 in range(ht_max + 1):
        for a1 in range(ht_max + 1):
            p_ht = ht_matrix[h1][a1]
            if p_ht <= 0:
                continue
            ht_result = result_of(h1, a1)
            ht_total = h1 + a1

            for h2 in range(h2_max + 1):
                for a2 in range(h2_max + 1):
                    p = p_ht * h2_matrix[h2][a2]
                    if p <= 0:
                        continue

                    h2_total = h2 + a2
                    ft_h, ft_a = h1 + h2, a1 + a2
                    ft_result = result_of(ft_h, ft_a)
                    ft_total = ft_h + ft_a
                    ft_btts = ft_h >= 1 and ft_a >= 1

                    key2 = (ht_result, ft_result)
                    ht_ft_p[key2] = ht_ft_p.get(key2, 0.0) + p

                    for ht_dc in _DOUBLE_CHANCE_MEMBERS[ht_result]:
                        for ft_dc in _DOUBLE_CHANCE_MEMBERS[ft_result]:
                            k = (ht_dc, ft_dc)
                            ht_ft_dc_p[k] = ht_ft_dc_p.get(k, 0.0) + p
                        k = (ht_dc, ft_btts)
                        ht_dc_btts_p[k] = ht_dc_btts_p.get(k, 0.0) + p

                    for line in _HT_RESULT_GOALS_LINES:
                        k = (ht_result, line, ft_total > float(line))
                        ht_result_goals_p[k] = ht_result_goals_p.get(k, 0.0) + p

                    k = (ht_result, ft_btts)
                    ht_result_btts_p[k] = ht_result_btts_p.get(k, 0.0) + p

                    k = (ht_result, ft_result, ft_total > float(_HT_FT_GOALS_LINE))
                    ht_ft_goals_p[k] = ht_ft_goals_p.get(k, 0.0) + p

                    k = (ht_result, ft_result, ft_btts)
                    ht_ft_btts_p[k] = ht_ft_btts_p.get(k, 0.0) + p

                    k = (ht_result, ft_result, goals_bucket(ft_total))
                    ht_ft_exact_p[k] = ht_ft_exact_p.get(k, 0.0) + p

                    k = (ht_result, result_of(h2, a2))
                    ht_2h_result_p[k] = ht_2h_result_p.get(k, 0.0) + p

                    k = (ht_total > float(_HT_VS_2H_GOALS_LINE), h2_total > float(_HT_VS_2H_GOALS_LINE))
                    ht_2h_goals_p[k] = ht_2h_goals_p.get(k, 0.0) + p

                    if ht_total > h2_total:
                        half_most_goals_p["1st Half"] += p
                    elif ht_total < h2_total:
                        half_most_goals_p["2nd Half"] += p
                    else:
                        half_most_goals_p["Equal"] += p

    outcomes: list[Outcome] = []

    outcomes += [
        Outcome(
            "HT/FT", f"{_RESULT_SHORT[h]}/{_RESULT_SHORT[f]}", p, "ht_ft", 5,
            f"At half-time {_RESULT_PHRASE[h]}; at full-time {_RESULT_PHRASE[f]}.",
        )
        for (h, f), p in ht_ft_p.items()
    ]

    # SportyBet's "1st Half Result or Match Result": a side's selection wins if
    # that side leads at half-time OR wins the match (so the three overlap).
    outcomes += [
        Outcome(
            HT_OR_FT_MARKET, side,
            sum(p for (h, f), p in ht_ft_p.items() if side in (h, f)),
            "ht_or_ft_result", 5,
            _HT_OR_FT_MEANING[side],
        )
        for side in ("Home", "Draw", "Away")
    ]

    outcomes += [
        Outcome(
            "HT + FT Double Chance", f"{ht_dc} & {ft_dc}", p, "ht_ft_double_chance", 5,
            f"At half-time {_DOUBLE_CHANCE_PHRASE[ht_dc]}; at full-time {_DOUBLE_CHANCE_PHRASE[ft_dc]}.",
        )
        for (ht_dc, ft_dc), p in ht_ft_dc_p.items()
    ]

    outcomes += [
        Outcome(
            f"HT Result & Total Goals {line}", f"{h} & {'Over' if over else 'Under'} {line}", p,
            f"ht_result_goals_{line}", 5,
            f"At half-time {_RESULT_PHRASE[h]}, combined with full-time total goals "
            f"{'over' if over else 'under'} {line}.",
        )
        for (h, line, over), p in ht_result_goals_p.items()
    ]

    outcomes += [
        Outcome(
            "HT Result & BTTS", f"{h} & BTTS {'Yes' if btts else 'No'}", p, "ht_result_btts", 5,
            f"At half-time {_RESULT_PHRASE[h]}, combined with both teams to score "
            f"{'yes' if btts else 'no'} by full-time.",
        )
        for (h, btts), p in ht_result_btts_p.items()
    ]

    outcomes += [
        Outcome(
            "HT Double Chance & BTTS", f"{ht_dc} & BTTS {'Yes' if btts else 'No'}", p, "ht_double_chance_btts", 5,
            f"At half-time {_DOUBLE_CHANCE_PHRASE[ht_dc]}, combined with both teams to score "
            f"{'yes' if btts else 'no'} by full-time.",
        )
        for (ht_dc, btts), p in ht_dc_btts_p.items()
    ]

    outcomes += [
        Outcome(
            f"HT/FT & Total Goals {_HT_FT_GOALS_LINE}",
            f"{_RESULT_SHORT[h]}/{_RESULT_SHORT[f]} & {'Over' if over else 'Under'} {_HT_FT_GOALS_LINE}", p,
            f"ht_ft_goals_{_HT_FT_GOALS_LINE}", 10,
            f"At half-time {_RESULT_PHRASE[h]} and at full-time {_RESULT_PHRASE[f]}, combined with full-time "
            f"total goals {'over' if over else 'under'} {_HT_FT_GOALS_LINE}.",
        )
        for (h, f, over), p in ht_ft_goals_p.items()
    ]

    outcomes += [
        Outcome(
            "HT/FT & BTTS", f"{_RESULT_SHORT[h]}/{_RESULT_SHORT[f]} & BTTS {'Yes' if btts else 'No'}", p,
            "ht_ft_btts", 10,
            f"At half-time {_RESULT_PHRASE[h]} and at full-time {_RESULT_PHRASE[f]}, combined with both teams "
            f"to score {'yes' if btts else 'no'} by full-time.",
        )
        for (h, f, btts), p in ht_ft_btts_p.items()
    ]

    outcomes += [
        Outcome(
            "HT/FT & Exact Goals",
            f"{_RESULT_SHORT[h]}/{_RESULT_SHORT[f]} & " + ("5+ goals" if bucket == "5+" else f"{bucket} goal" + ("" if bucket == "1" else "s")),
            p, "ht_ft_exact_goals", 10,
            f"At half-time {_RESULT_PHRASE[h]} and at full-time {_RESULT_PHRASE[f]}, with total match goals "
            f"{'5 or more' if bucket == '5+' else bucket}.",
        )
        for (h, f, bucket), p in ht_ft_exact_p.items()
    ]

    outcomes += [
        Outcome(
            "HT + 2H Result", f"{h} & {s}", p, "ht_2h_result", 5,
            f"At half-time {_RESULT_PHRASE[h]}; in the second half alone, {_SECOND_HALF_PHRASE[s]}.",
        )
        for (h, s), p in ht_2h_result_p.items()
    ]

    # Home/Away Team To Win Both Halves / Either Half (SportyBet markets
    # 48-51) -- the same ht_2h_result_p joint above, just re-sliced to one
    # team's own two outcomes instead of shown as the full 3x3 grid. "Both
    # halves" is one specific (ht, h2) pair; "either half" is every pair
    # where that team won at least one of the two.
    home_both = ht_2h_result_p.get(("Home", "Home"), 0.0)
    away_both = ht_2h_result_p.get(("Away", "Away"), 0.0)
    home_either = sum(p for (h, s), p in ht_2h_result_p.items() if h == "Home" or s == "Home")
    away_either = sum(p for (h, s), p in ht_2h_result_p.items() if h == "Away" or s == "Away")
    outcomes += [
        Outcome("Home Team To Win Both Halves", "Yes", home_both, "home_win_both_halves", 5,
                "The home team is ahead at half-time and wins the second half outright."),
        Outcome("Home Team To Win Both Halves", "No", 1 - home_both, "home_win_both_halves", 5,
                "The home team fails to lead at half-time, or fails to win the second half outright, or both."),
        Outcome("Away Team To Win Both Halves", "Yes", away_both, "away_win_both_halves", 5,
                "The away team is ahead at half-time and wins the second half outright."),
        Outcome("Away Team To Win Both Halves", "No", 1 - away_both, "away_win_both_halves", 5,
                "The away team fails to lead at half-time, or fails to win the second half outright, or both."),
        Outcome("Home Team To Win Either Half", "Yes", home_either, "home_win_either_half", 5,
                "The home team is ahead at half-time, wins the second half outright, or both."),
        Outcome("Home Team To Win Either Half", "No", 1 - home_either, "home_win_either_half", 5,
                "The home team is neither ahead at half-time nor wins the second half outright."),
        Outcome("Away Team To Win Either Half", "Yes", away_either, "away_win_either_half", 5,
                "The away team is ahead at half-time, wins the second half outright, or both."),
        Outcome("Away Team To Win Either Half", "No", 1 - away_either, "away_win_either_half", 5,
                "The away team is neither ahead at half-time nor wins the second half outright."),
    ]

    outcomes += [
        Outcome(
            f"HT & 2H Total Goals {_HT_VS_2H_GOALS_LINE}",
            f"{'Over' if ht_over else 'Under'} {_HT_VS_2H_GOALS_LINE} HT & {'Over' if h2_over else 'Under'} {_HT_VS_2H_GOALS_LINE} 2H",
            p, f"ht_2h_goals_{_HT_VS_2H_GOALS_LINE}", 5,
            f"Half-time goals {'over' if ht_over else 'under'} {_HT_VS_2H_GOALS_LINE}, combined with second-half-"
            f"only goals {'over' if h2_over else 'under'} {_HT_VS_2H_GOALS_LINE}.",
        )
        for (ht_over, h2_over), p in ht_2h_goals_p.items()
    ]

    outcomes += [
        Outcome(
            "Half With Most Goals", k, v, "half_most_goals", 5,
            "The first half has more total goals than the second."
            if k == "1st Half" else "The second half has more total goals than the first."
            if k == "2nd Half" else "Both halves have the same total goals.",
        )
        for k, v in half_most_goals_p.items()
    ]

    return [o for o in outcomes if matches_available >= o.min_data_requirement]


def _cases():
    rng = random.Random(7)
    cases = [(1.4, 1.1, 0.6, 0.45), (0.3, 0.2, 0.1, 0.08), (3.5, 0.4, 1.6, 0.15), (1.0, 1.0, 0.95, 0.96)]
    for _ in range(60):
        home, away = rng.uniform(0.2, 3.5), rng.uniform(0.2, 3.0)
        cases.append((home, away, home * rng.uniform(0.25, 0.65), away * rng.uniform(0.25, 0.65)))
    return cases


@pytest.mark.parametrize("lambdas", _cases())
@pytest.mark.parametrize("matches_available", [10, 3])
def test_the_array_sums_give_exactly_what_the_walk_gave(lambdas, matches_available):
    new = ht_ft_joint_outcomes(*lambdas, matches_available)
    old = reference_ht_ft_joint_outcomes(*lambdas, matches_available)
    def shape(o):
        return (o.market, o.selection, o.mutually_exclusive_group, o.min_data_requirement, o.definition)

    assert [shape(o) for o in new] == [shape(o) for o in old]
    assert [o.probability for o in new] == pytest.approx([o.probability for o in old], abs=1e-12)


def test_it_is_many_times_faster_than_the_walk():
    cases = _cases()[:30]
    started = time.perf_counter()
    for c in cases:
        reference_ht_ft_joint_outcomes(*c, 10)
    walk = time.perf_counter() - started
    started = time.perf_counter()
    for c in cases:
        ht_ft_joint_outcomes(*c, 10)
    arrays = time.perf_counter() - started
    assert arrays * 5 < walk, (arrays, walk)


def test_offering_alternatives_stops_at_its_time_budget(db_session, monkeypatch):
    """A slip that comes out short tries a longer window and lower floors, each a whole build: past the budget it
    offers what it found so far instead of keeping the member waiting."""

    from app.betcode import slip_builder

    calls = []

    def slow_build(db, settings, *, user_salt=None):
        calls.append(settings.get("min_probability"))
        clock[0] += 3.0
        return type("Pick", (), {"legs": []})()

    clock = [0.0]
    monkeypatch.setattr(slip_builder, "_build", slow_build)
    monkeypatch.setattr(slip_builder.time, "monotonic", lambda: clock[0])
    slip_builder._reach_the_count(db_session, {"min_probability": 0.85}, wanted=10, have=2, user_salt=None)
    assert 1 < len(calls) <= 3  # the longer window, then floors until 5 seconds have gone
