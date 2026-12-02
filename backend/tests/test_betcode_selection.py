"""The selection engine: turning preferences into real-priced legs.

The failure modes worth guarding against are the ones that would look fine
on screen and be wrong underneath -- a leg with no real price, two legs on
the same match multiplied together as if independent, or a combined
probability that quietly ignores what stacking actually costs.
"""

from __future__ import annotations

import datetime as dt
import math

import pytest

import random

from app.timeutil import utcnow
from app.betcode.selection import (
    MAX_USER_JITTER,
    SlipCriteria,
    _build_random_pool,
    build_candidate_legs,
    build_confidence_candidates,
    price_legs,
    resolve_legs_unpriced,
    select_floor_leg_slip,
    select_legs,
    select_legs_by_confidence,
    select_legs_featuring_every_market,
    select_random_legs,
    select_ranged_leg_slip,
)
from app.db.models import Match, MatchOdds, Prediction, Team

BASE = utcnow() + dt.timedelta(hours=6)


def _prediction(match_id: int, *, home=0.75, draw=0.15, away=0.10, btts_yes=0.55, btts_no=0.45) -> Prediction:
    return Prediction(
        match_id=match_id,
        model_version="test",
        home_win=home,
        draw=draw,
        away_win=away,
        over_probabilities={"2.5": 0.60},
        btts_yes=btts_yes,
        btts_no=btts_no,
        correct_score_probabilities={"2-1": 0.11},
        most_likely_score="2-1",
        most_likely_score_probability=0.11,
        global_outcome_market="Match Result",
        global_outcome_selection="Home Win",
        global_outcome_probability=home,
        confidence="HIGH",
        data_quality_score=1.0,
        model_agreement_score=0.9,
        explanation={"positive": [], "negative": []},
        model_breakdown={},
    )


@pytest.fixture()
def three_matches(db_session):
    """Three scheduled fixtures, each a heavy home favourite, each with a
    stored 'Bet9ja' price for Home Win. One extra match has BTTS priced too,
    to test the one-leg-per-match rule."""

    made = {}
    for name in ["Arsenal", "Chelsea", "Spurs", "Everton", "Villa", "Wolves"]:
        team = Team(name=name, league="English Premier League", aliases=[])
        db_session.add(team)
        made[name] = team
    db_session.commit()
    for t in made.values():
        db_session.refresh(t)

    pairs = [("Arsenal", "Chelsea", 0.90), ("Spurs", "Everton", 0.85), ("Villa", "Wolves", 0.80)]
    matches = []
    for i, (home, away, prob) in enumerate(pairs):
        m = Match(
            league="English Premier League", season="2025-26", date=BASE + dt.timedelta(days=i + 1),
            home_team_id=made[home].id, away_team_id=made[away].id, status="SCHEDULED",
        )
        db_session.add(m)
        matches.append(m)
    db_session.commit()
    for m, (_, _, prob) in zip(matches, pairs):
        db_session.refresh(m)
        db_session.add(_prediction(m.id, home=prob, draw=(1 - prob) * 0.6, away=(1 - prob) * 0.4))
        db_session.add(MatchOdds(
            match_id=m.id, bookmaker="Bet9ja", market="Match Result", selection="Home Win", decimal_odds=1.30,
        ))
    # The first match also has a qualifying BTTS price -- higher probability
    # than its Home Win, so the "best outcome per match" rule should prefer it.
    db_session.add(MatchOdds(
        match_id=matches[0].id, bookmaker="Bet9ja", market="Both Teams To Score", selection="No", decimal_odds=1.80,
    ))
    db_session.commit()
    return matches


def test_a_leg_needs_a_real_price_from_somewhere_not_just_a_qualifying_probability(db_session):
    """A match that clears the accuracy floor but has no stored price from
    *any* bookmaker contributes nothing -- there is no synthetic fallback
    price. Genuinely unpriced, not merely filtered to a league with no
    matches (that's a different, already-covered case)."""

    home = Team(name="Villa", league="English Premier League", aliases=[])
    away = Team(name="Wolves", league="English Premier League", aliases=[])
    db_session.add_all([home, away])
    db_session.commit()
    match = Match(
        league="English Premier League", season="2025-26", date=BASE + dt.timedelta(days=1),
        home_team_id=home.id, away_team_id=away.id, status="SCHEDULED",
    )
    db_session.add(match)
    db_session.commit()
    db_session.refresh(match)
    db_session.add(_prediction(match.id, home=0.9, draw=0.06, away=0.04))
    db_session.commit()

    legs = build_candidate_legs(db_session, SlipCriteria(bookmaker="SportyBet", target_odds=2.0, min_probability=0.5))
    assert legs == []


def test_which_bookmaker_the_code_is_for_does_not_affect_pricing(db_session, three_matches):
    """The bug this fixed: `bookmaker` used to double as both "who the final
    code is for" and "whose prices to use", so asking for a code from a
    bookmaker this project has never captured odds from (SportyBet, MSport,
    Bet9ja are Ghanaian brands; the odds this project actually captures come
    from whoever the data source returns, e.g. Bet365) silently zeroed every
    preview. `bookmaker` must now be free to be anything -- pricing pools
    whatever bookmaker's quote is actually on file, per price_bookmaker."""

    for name in ["SportyBet", "MSport", "Bet9ja", "A Bookmaker Nobody Captured Odds From"]:
        legs = build_candidate_legs(
            db_session, SlipCriteria(bookmaker=name, target_odds=2.0, min_probability=0.5)
        )
        assert len(legs) == 3, f"bookmaker={name!r} should not change which legs are found"
        assert all(leg.priced_by == "Bet9ja" for leg in legs)  # the only bookmaker three_matches actually priced


def test_price_bookmaker_set_still_filters_strictly(db_session, three_matches):
    """The escape hatch: someone who *does* care which bookmaker's numbers
    price the slip can still ask for exactly one."""

    legs = build_candidate_legs(
        db_session,
        SlipCriteria(bookmaker="Bet9ja", target_odds=2.0, min_probability=0.5, price_bookmaker="SportyBet"),
    )
    assert legs == []

    legs = build_candidate_legs(
        db_session,
        SlipCriteria(bookmaker="Bet9ja", target_odds=2.0, min_probability=0.5, price_bookmaker="Bet9ja"),
    )
    assert len(legs) == 3


def test_one_leg_per_match_prefers_the_stronger_outcome(db_session, three_matches):
    """The first match has both a 90% Home Win and, after correcting for the
    BTTS-No price set up above, a higher-probability BTTS candidate -- only
    one of the two may be used."""

    criteria = SlipCriteria(bookmaker="Bet9ja", target_odds=1.1, min_probability=0.5, max_legs=1, days_ahead=2)
    legs = build_candidate_legs(db_session, criteria)
    on_first_match = [leg for leg in legs if leg.match_id == three_matches[0].id]
    assert len(on_first_match) == 1


def test_market_filter_is_respected(db_session, three_matches):
    # The fixture's only BTTS price is "No" at its default 0.45 probability,
    # so the floor has to sit below that for this filter to have anything to
    # find -- separate from the accuracy floor used elsewhere in this file.
    criteria = SlipCriteria(
        bookmaker="Bet9ja", target_odds=1.5, min_probability=0.4, markets=("Both Teams To Score",),
    )
    legs = build_candidate_legs(db_session, criteria)
    assert legs and all(leg.market == "Both Teams To Score" for leg in legs)


def test_greedy_selection_stops_once_the_target_is_met(db_session, three_matches):
    result = select_legs(db_session, SlipCriteria(bookmaker="Bet9ja", target_odds=1.5, min_probability=0.5))
    assert result.met_target
    # 1.30 alone already clears nothing, but two legs (1.30 * 1.30 = 1.69) do,
    # and the search must stop there rather than adding every candidate.
    assert len(result.legs) == 2
    assert result.combined_odds == pytest.approx(1.69, abs=0.001)


def test_legs_are_chosen_safest_first(db_session, three_matches):
    """Sorted by model probability descending before anything is added, so a
    two-leg slip always uses the two strongest picks available, never a
    weaker one that happened to be considered first."""

    result = select_legs(db_session, SlipCriteria(bookmaker="Bet9ja", target_odds=1.5, min_probability=0.5))
    probabilities = [leg.model_probability for leg in result.legs]
    assert probabilities == sorted(probabilities, reverse=True)
    assert probabilities[0] == pytest.approx(0.90, abs=0.01)


def test_combined_probability_is_the_product_not_an_average(db_session, three_matches):
    result = select_legs(
        db_session, SlipCriteria(bookmaker="Bet9ja", target_odds=1.6, min_probability=0.5, max_legs=2),
    )
    expected = 1.0
    for leg in result.legs:
        expected *= leg.model_probability
    assert result.combined_probability == pytest.approx(expected)
    # Never mistakeable for a single leg's own probability -- multiplying two
    # numbers under 1 always produces something smaller than either.
    assert result.combined_probability < min(leg.model_probability for leg in result.legs)


def test_warns_plainly_about_the_stacking_cost_when_legs_are_chosen(db_session, three_matches):
    result = select_legs(db_session, SlipCriteria(bookmaker="Bet9ja", target_odds=1.5, min_probability=0.5))
    assert any("multiplies the risk" in w for w in result.warnings)


def test_never_swaps_in_a_weaker_leg_just_to_reach_the_target(db_session, three_matches):
    """The leg cap can stop a slip short of its target -- that is reported,
    not silently patched over by lowering the accuracy floor mid-search."""

    result = select_legs(
        db_session, SlipCriteria(bookmaker="Bet9ja", target_odds=100.0, min_probability=0.5, max_legs=2),
    )
    assert not result.met_target
    assert len(result.legs) == 2
    assert any("leg cap" in w or "target" in w for w in result.warnings)


def test_empty_database_produces_a_clear_warning_not_a_crash(db_session):
    result = select_legs(db_session, SlipCriteria(bookmaker="Bet9ja", target_odds=2.0))
    assert result.legs == []
    assert not result.met_target
    assert result.warnings


def test_a_target_of_one_or_less_is_rejected_up_front(db_session, three_matches):
    result = select_legs(db_session, SlipCriteria(bookmaker="Bet9ja", target_odds=1.0))
    assert result.legs == []
    assert "greater than 1.0" in result.warnings[0]


def test_matches_missing_a_prediction_are_never_built_on_demand(db_session):
    """Selection reads what already exists -- see the module docstring for
    why building a day's models because someone opened this page would be
    the wrong trade."""

    home = Team(name="A", league="English Premier League", aliases=[])
    away = Team(name="B", league="English Premier League", aliases=[])
    db_session.add_all([home, away])
    db_session.commit()
    db_session.add(Match(
        league="English Premier League", season="2025-26", date=BASE, status="SCHEDULED",
        home_team_id=home.id, away_team_id=away.id,
    ))
    db_session.commit()

    legs = build_candidate_legs(db_session, SlipCriteria(bookmaker="Bet9ja", target_odds=2.0, min_probability=0.1))
    assert legs == []
    assert db_session.query(Prediction).count() == 0


def test_league_filter_excludes_other_leagues(db_session, three_matches):
    result = select_legs(
        db_session, SlipCriteria(bookmaker="Bet9ja", target_odds=1.2, min_probability=0.5, league="Spanish La Liga"),
    )
    assert result.legs == []


def _add_la_liga_match(db_session) -> Match:
    home = Team(name="Real Madrid", league="Spanish La Liga", aliases=[])
    away = Team(name="Barcelona", league="Spanish La Liga", aliases=[])
    db_session.add_all([home, away])
    db_session.commit()
    for t in (home, away):
        db_session.refresh(t)

    match = Match(
        league="Spanish La Liga", season="2025-26", date=BASE + dt.timedelta(days=1),
        home_team_id=home.id, away_team_id=away.id, status="SCHEDULED",
    )
    db_session.add(match)
    db_session.commit()
    db_session.refresh(match)
    db_session.add(_prediction(match.id, home=0.85, draw=0.10, away=0.05))
    db_session.add(MatchOdds(
        match_id=match.id, bookmaker="Bet9ja", market="Match Result", selection="Home Win", decimal_odds=1.20,
    ))
    db_session.commit()
    return match


def test_leagues_plural_includes_matches_from_any_of_the_listed_leagues(db_session, three_matches):
    """Multi-league search: a match qualifies by being in ANY of the leagues
    listed, not all of them -- three EPL matches plus one La Liga match, all
    should come back when both leagues are named."""

    la_liga_match = _add_la_liga_match(db_session)

    result = select_legs(
        db_session,
        SlipCriteria(
            bookmaker="Bet9ja", target_odds=1_000_000.0, min_probability=0.5, max_legs=10,
            leagues=("English Premier League", "Spanish La Liga"),
        ),
    )
    match_ids = {leg.match_id for leg in result.legs}
    assert match_ids == {m.id for m in three_matches} | {la_liga_match.id}


def test_leagues_plural_still_excludes_leagues_not_listed(db_session, three_matches):
    _add_la_liga_match(db_session)

    result = select_legs(
        db_session,
        SlipCriteria(bookmaker="Bet9ja", target_odds=1_000_000.0, min_probability=0.5, leagues=("Spanish La Liga",)),
    )
    assert all(leg.league == "Spanish La Liga" for leg in result.legs)
    assert len(result.legs) == 1


def test_leagues_plural_takes_precedence_over_singular_league(db_session, three_matches):
    """Both fields set at once shouldn't happen from any real caller, but if
    it does, the newer multi-select field wins -- it's the one an actual UI
    control drives."""

    _add_la_liga_match(db_session)

    result = select_legs(
        db_session,
        SlipCriteria(
            bookmaker="Bet9ja", target_odds=1_000_000.0, min_probability=0.5,
            league="Spanish La Liga", leagues=("English Premier League",),
        ),
    )
    assert all(leg.league == "English Premier League" for leg in result.legs)
    assert len(result.legs) == 3


def test_default_markets_skip_a_trivial_near_certain_goal_line(db_session):
    """A bookmaker prices a Total Goals line for nearly every half/quarter
    line up to 8.5+, and one that far out clears well above 99% for almost
    any match -- correctly priced, and worthless as a recommendation, since
    the odds on it are barely above a stake-only return. Left unfiltered,
    that line would win _best_priced_outcome's "highest probability" compare
    against every real market on offer, every single time. Confirms
    DEFAULT_MARKETS keeps that out of the default pool while still picking a
    market a bettor would recognise -- here, Match Result."""

    home = Team(name="Arsenal", league="English Premier League", aliases=[])
    away = Team(name="Chelsea", league="English Premier League", aliases=[])
    db_session.add_all([home, away])
    db_session.commit()
    db_session.refresh(home)
    db_session.refresh(away)

    match = Match(
        league="English Premier League", season="2025-26", date=BASE, status="SCHEDULED",
        home_team_id=home.id, away_team_id=away.id,
    )
    db_session.add(match)
    db_session.commit()
    db_session.refresh(match)

    prediction = _prediction(match.id, home=0.70, draw=0.18, away=0.12)
    prediction.over_probabilities = {"2.5": 0.60, "7.5": 0.009}  # Under 7.5 = 1 - 0.009 = 99.1%
    db_session.add(prediction)
    db_session.add(MatchOdds(
        match_id=match.id, bookmaker="Bet9ja", market="Match Result", selection="Home Win", decimal_odds=1.60,
    ))
    db_session.add(MatchOdds(
        match_id=match.id, bookmaker="Bet9ja", market="Total Goals 7.5", selection="Under 7.5", decimal_odds=1.01,
    ))
    db_session.commit()

    legs = build_candidate_legs(
        db_session, SlipCriteria(bookmaker="Bet9ja", target_odds=2.0, min_probability=0.5),
    )

    assert len(legs) == 1
    assert (legs[0].market, legs[0].selection) == ("Match Result", "Home Win")


def test_an_extreme_goal_line_is_still_reachable_if_asked_for_explicitly(db_session):
    """DEFAULT_MARKETS only changes the *default* -- an unusual market is
    still selectable by naming it in criteria.markets."""

    home = Team(name="Arsenal", league="English Premier League", aliases=[])
    away = Team(name="Chelsea", league="English Premier League", aliases=[])
    db_session.add_all([home, away])
    db_session.commit()
    db_session.refresh(home)
    db_session.refresh(away)

    match = Match(
        league="English Premier League", season="2025-26", date=BASE, status="SCHEDULED",
        home_team_id=home.id, away_team_id=away.id,
    )
    db_session.add(match)
    db_session.commit()
    db_session.refresh(match)

    prediction = _prediction(match.id, home=0.70, draw=0.18, away=0.12)
    prediction.over_probabilities = {"2.5": 0.60, "7.5": 0.009}  # Under 7.5 = 1 - 0.009 = 99.1%
    db_session.add(prediction)
    db_session.add(MatchOdds(
        match_id=match.id, bookmaker="Bet9ja", market="Total Goals 7.5", selection="Under 7.5", decimal_odds=1.01,
    ))
    db_session.commit()

    legs = build_candidate_legs(
        db_session,
        SlipCriteria(bookmaker="Bet9ja", target_odds=1.05, min_probability=0.5, markets=("Total Goals 7.5",)),
    )

    assert len(legs) == 1
    assert (legs[0].market, legs[0].selection) == ("Total Goals 7.5", "Under 7.5")


# --- price_legs: pricing an explicit, already-chosen list of picks --------


def test_price_legs_prices_an_explicit_pick_from_a_real_stored_quote(db_session, three_matches):
    legs, warnings = price_legs(db_session, [(three_matches[0].id, "Match Result", "Home Win")])
    assert len(legs) == 1
    assert legs[0].decimal_odds == pytest.approx(1.30, abs=0.001)
    assert legs[0].priced_by == "Bet9ja"
    assert warnings == []


def test_price_legs_prices_several_picks_across_different_matches(db_session, three_matches):
    refs = [(m.id, "Match Result", "Home Win") for m in three_matches]
    legs, warnings = price_legs(db_session, refs)
    assert len(legs) == 3
    assert warnings == []


def test_price_legs_skips_a_pick_with_no_stored_price_and_says_so(db_session, three_matches):
    """Both Teams To Score is only priced for the first match -- asking for
    it on the second must be skipped, not synthesized."""

    legs, warnings = price_legs(db_session, [(three_matches[1].id, "Both Teams To Score", "Yes")])
    assert legs == []
    assert len(warnings) == 1
    assert "no stored bookmaker price" in warnings[0].lower()


def test_price_legs_keeps_only_the_first_pick_from_a_repeated_match(db_session, three_matches):
    """One leg per match, same reasoning as the search engine: a second
    outcome on an already-priced fixture is correlated, not independent."""

    refs = [
        (three_matches[0].id, "Match Result", "Home Win"),
        (three_matches[0].id, "Both Teams To Score", "No"),
    ]
    legs, warnings = price_legs(db_session, refs)
    assert len(legs) == 1
    assert legs[0].market == "Match Result"
    assert len(warnings) == 1
    assert "already have a leg from this match" in warnings[0]


def test_price_legs_skips_an_outcome_the_prediction_does_not_offer(db_session, three_matches):
    legs, warnings = price_legs(db_session, [(three_matches[0].id, "Match Result", "Nonexistent Selection")])
    assert legs == []
    assert len(warnings) == 1
    assert "isn't an outcome" in warnings[0]


def test_price_legs_skips_an_unknown_match(db_session, three_matches):
    legs, warnings = price_legs(db_session, [(999_999, "Match Result", "Home Win")])
    assert legs == []
    assert "not found" in warnings[0]


def test_price_legs_with_no_refs_returns_nothing(db_session):
    assert price_legs(db_session, []) == ([], [])


def test_price_legs_skips_a_finished_match(db_session, three_matches):
    """A leg on a match that has already ended must never resolve, even
    though its stored Prediction and MatchOdds rows are still present and
    would otherwise resolve cleanly."""

    three_matches[0].status = "FINISHED"
    db_session.commit()

    legs, warnings = price_legs(db_session, [(three_matches[0].id, "Match Result", "Home Win")])
    assert legs == []
    assert len(warnings) == 1
    assert "finished" in warnings[0].lower()


def test_resolve_legs_unpriced_skips_a_finished_match(db_session, three_matches):
    three_matches[0].status = "FINISHED"
    db_session.commit()

    legs, warnings = resolve_legs_unpriced(db_session, [(three_matches[0].id, "Match Result", "Home Win")])
    assert legs == []
    assert len(warnings) == 1
    assert "finished" in warnings[0].lower()


def test_resolve_legs_unpriced_resolves_a_scheduled_match(db_session, three_matches):
    legs, warnings = resolve_legs_unpriced(db_session, [(three_matches[0].id, "Match Result", "Home Win")])
    assert len(legs) == 1
    assert legs[0].decimal_odds is None
    assert warnings == []


# --- select_legs_by_confidence: no price, no target, books directly -------
#
# The no-odds sibling used by AI Generation's page and chat's accumulator
# intent once neither combines toward a priced target anymore -- a match
# qualifies on model probability alone, so it needs no MatchOdds row at all.


def test_confidence_candidates_need_no_stored_price(db_session, three_matches):
    for m in three_matches:
        db_session.query(MatchOdds).filter(MatchOdds.match_id == m.id).delete()
    db_session.commit()

    legs = build_confidence_candidates(db_session, min_probability=0.5)
    assert len(legs) == 3
    assert all(leg.decimal_odds is None for leg in legs)


def test_confidence_selection_picks_safest_first_up_to_the_cap(db_session, three_matches):
    # Restricted to Match Result: left unfiltered, Double Chance (also in
    # DEFAULT_MARKETS) is a probability union of Match Result and is always
    # at least as likely, so it would legitimately win the "best outcome"
    # comparison on every match here -- correct behavior, just not what
    # this test is checking.
    pick = select_legs_by_confidence(db_session, min_probability=0.5, max_legs=2, markets=("Match Result",))
    assert [round(leg.model_probability, 2) for leg in pick.legs] == [0.90, 0.85]
    assert pick.candidates_considered == 3


def test_confidence_selection_combined_probability_is_the_product(db_session, three_matches):
    pick = select_legs_by_confidence(db_session, min_probability=0.5, max_legs=3)
    expected = math.prod(leg.model_probability for leg in pick.legs)
    assert pick.combined_probability == pytest.approx(expected)


def test_confidence_selection_respects_the_probability_floor(db_session, three_matches):
    pick = select_legs_by_confidence(db_session, min_probability=0.87, max_legs=10, markets=("Match Result",))
    assert len(pick.legs) == 1
    assert pick.legs[0].model_probability == pytest.approx(0.90)


def test_confidence_selection_respects_a_market_filter(db_session, three_matches):
    pick = select_legs_by_confidence(db_session, min_probability=0.5, max_legs=10, markets=("Both Teams To Score",))
    assert all(leg.market == "Both Teams To Score" for leg in pick.legs)


def test_confidence_selection_respects_a_league_filter(db_session, three_matches):
    pick = select_legs_by_confidence(db_session, min_probability=0.5, max_legs=10, leagues=("Spanish La Liga",))
    assert pick.legs == []
    assert pick.candidates_considered == 0


def test_confidence_selection_with_no_qualifying_match_warns_plainly(db_session):
    pick = select_legs_by_confidence(db_session, min_probability=0.5, max_legs=5)
    assert pick.legs == []
    assert len(pick.warnings) == 1
    assert "clears" in pick.warnings[0].lower()


def test_confidence_selection_notes_when_more_candidates_exist_than_the_cap(db_session, three_matches):
    pick = select_legs_by_confidence(db_session, min_probability=0.5, max_legs=1)
    assert len(pick.legs) == 1
    assert any("best supported" in w.lower() for w in pick.warnings)


def test_confidence_selection_warns_about_the_stacking_cost(db_session, three_matches):
    pick = select_legs_by_confidence(db_session, min_probability=0.5, max_legs=3)
    assert any("multiplies the risk" in w for w in pick.warnings)


def test_confidence_selection_one_leg_per_match_prefers_the_stronger_outcome(db_session, three_matches):
    """Same rule build_candidate_legs enforces (correlated outcomes on one
    fixture aren't independent legs) -- here without needing either outcome
    to have a stored price."""

    pick = select_legs_by_confidence(db_session, min_probability=0.5, max_legs=10)
    match_ids = [leg.match_id for leg in pick.legs]
    assert len(match_ids) == len(set(match_ids))


# --- select_random_legs: a drawn, not ranked, slip -------------------------


def test_random_selection_draws_a_size_within_the_requested_range(db_session, three_matches):
    pick = select_random_legs(
        db_session, min_probability=0.5, min_legs=1, max_legs=3, markets=("Match Result",), rng=random.Random(1),
    )
    assert 1 <= len(pick.legs) <= 3
    assert pick.candidates_considered == 3


def test_random_selection_caps_at_however_many_candidates_actually_qualify(db_session, three_matches):
    # Only 3 matches exist at all, so asking for up to 10 still can't return
    # more than 3 -- the draw is capped by the pool, not padded to the ask.
    pick = select_random_legs(db_session, min_probability=0.5, min_legs=5, max_legs=10, rng=random.Random(1))
    assert len(pick.legs) <= 3
    assert any("fewer than the usual" in w for w in pick.warnings)


def test_random_selection_combined_probability_is_the_product(db_session, three_matches):
    pick = select_random_legs(
        db_session, min_probability=0.5, min_legs=3, max_legs=3, markets=("Match Result",), rng=random.Random(2),
    )
    expected = math.prod(leg.model_probability for leg in pick.legs)
    assert pick.combined_probability == pytest.approx(expected)


def test_random_selection_one_leg_per_match(db_session, three_matches):
    pick = select_random_legs(db_session, min_probability=0.5, min_legs=3, max_legs=3, rng=random.Random(3))
    match_ids = [leg.match_id for leg in pick.legs]
    assert len(match_ids) == len(set(match_ids))


def test_random_selection_respects_the_probability_floor(db_session, three_matches):
    pick = select_random_legs(
        db_session, min_probability=0.87, min_legs=1, max_legs=10, markets=("Match Result",), rng=random.Random(4),
    )
    assert len(pick.legs) == 1
    assert pick.legs[0].model_probability == pytest.approx(0.90)


def test_random_selection_with_no_qualifying_match_warns_plainly(db_session):
    pick = select_random_legs(db_session, min_probability=0.5, min_legs=10, max_legs=15)
    assert pick.legs == []
    assert pick.candidates_considered == 0
    assert len(pick.warnings) == 1
    assert "clears" in pick.warnings[0].lower()


def test_random_selection_is_not_always_the_same_slip(db_session, three_matches):
    """Different rng seeds should be free to draw different subsets/orders --
    the whole point is that this isn't select_legs_by_confidence's stable
    safest-first ranking."""

    draws = {
        tuple(sorted(leg.match_id for leg in select_random_legs(
            db_session, min_probability=0.5, min_legs=1, max_legs=2, markets=("Match Result",), rng=random.Random(seed),
        ).legs))
        for seed in range(20)
    }
    assert len(draws) > 1


def test_random_selection_mixes_markets_not_just_matches(db_session, three_matches):
    """The bug this fixes: a heavy favourite (these fixtures are 80-90% home
    favourites) almost always has Handicap +3: Home as its single highest-
    probability DEFAULT_MARKETS outcome, since it's a very wide line. The old
    build_confidence_candidates-based draw collapsed each match to only that
    one strongest outcome before sampling, so a random slip kept coming back
    as Handicap +3 leg after leg -- randomly drawn matches, but one repeated
    market, not a mix. Over enough seeds, the market itself should vary too,
    not just which matches get picked."""

    markets_seen: set[str] = set()
    for seed in range(30):
        pick = select_random_legs(
            db_session, min_probability=0.5, min_legs=3, max_legs=3, rng=random.Random(seed),
        )
        markets_seen.update(leg.market for leg in pick.legs)

    assert len(markets_seen) > 1


def test_random_pool_keeps_only_the_strongest_selection_per_market(db_session):
    """_build_random_pool keeps every qualifying *market* per match, but
    only that market's own strongest selection -- a market with many
    selections (Correct Score especially) must not multiply the pool's
    size by how many of them clear the floor. Without this, "all leagues,
    all markets" held one Leg per scoreline per match in memory instead of
    one per market -- the same unbounded-until-trimmed shape that cost two
    other endpoints an OOM crash already (routes_matches.py,
    routes_predictions.py)."""

    home = Team(name="Arsenal", league="English Premier League", aliases=[])
    away = Team(name="Chelsea", league="English Premier League", aliases=[])
    db_session.add_all([home, away])
    db_session.commit()
    db_session.refresh(home)
    db_session.refresh(away)

    match = Match(
        league="English Premier League", season="2025-26", date=BASE + dt.timedelta(days=1),
        home_team_id=home.id, away_team_id=away.id, status="SCHEDULED",
    )
    db_session.add(match)
    db_session.commit()
    db_session.refresh(match)

    prediction = _prediction(match.id)
    # Four scorelines, all above the floor below -- one pool entry per
    # scoreline without the fix, one for the whole market with it.
    prediction.correct_score_probabilities = {"2-1": 0.11, "1-0": 0.10, "1-1": 0.09, "2-0": 0.08}
    db_session.add(prediction)
    db_session.commit()

    pool = _build_random_pool(
        db_session, min_probability=0.05, markets=("Correct Score",), leagues=(), league=None, days_ahead=7,
    )
    legs = pool[match.id]
    assert len(legs) == 1
    assert legs[0].market == "Correct Score"
    assert legs[0].selection == "2-1"  # the strongest of the four


def test_random_selection_notes_it_is_a_draw_not_a_ranking(db_session, three_matches):
    pick = select_random_legs(
        db_session, min_probability=0.5, min_legs=3, max_legs=3, markets=("Match Result",), rng=random.Random(5),
    )
    assert any("random draw" in w.lower() for w in pick.warnings)


# --- select_ranged_leg_slip: fixed leg count, ranged target ---------------
#
# The shape scripts/generate_weekly_picks.py needs: not "stop once a single
# floor is met" (select_legs), but "exactly N legs, combined odds inside a
# band" -- for a weekly Low/Medium/High risk accumulator, each always 10
# legs, distinguished by odds range rather than leg count.


def _ladder_matches(db_session, odds_list: list[float]) -> list[Match]:
    """One match per odds value, each a safe (75%) favourite so every leg
    clears an ordinary accuracy floor -- the ladder shape lives entirely in
    the odds, which is what these tests exercise."""

    matches = []
    for i, odds in enumerate(odds_list):
        home = Team(name=f"Home{i}", league="English Premier League", aliases=[])
        away = Team(name=f"Away{i}", league="English Premier League", aliases=[])
        db_session.add_all([home, away])
        db_session.commit()
        db_session.refresh(home)
        db_session.refresh(away)
        match = Match(
            league="English Premier League", season="2025-26", date=BASE + dt.timedelta(days=1, hours=i),
            home_team_id=home.id, away_team_id=away.id, status="SCHEDULED",
        )
        db_session.add(match)
        db_session.commit()
        db_session.refresh(match)
        db_session.add(_prediction(match.id, home=0.75, draw=0.15, away=0.10))
        db_session.add(MatchOdds(
            match_id=match.id, bookmaker="Bet9ja", market="Match Result", selection="Home Win", decimal_odds=odds,
        ))
        matches.append(match)
    db_session.commit()
    return matches


def test_select_ranged_leg_slip_picks_the_safest_qualifying_window(db_session):
    """15 matches on an ascending-odds ladder, so several 10-leg windows
    exist. A target range wide enough to cover both the very first window
    and the next one along must still return the first (lowest-odds, safest)
    one -- same "safest first" preference select_legs already applies."""

    odds_list = [round(1.05 + 0.03 * i, 2) for i in range(15)]
    _ladder_matches(db_session, odds_list)

    window0 = math.prod(odds_list[0:10])
    window1 = math.prod(odds_list[1:11])
    target_min, target_max = min(window0, window1) - 0.01, max(window0, window1) + 0.01

    criteria = SlipCriteria(bookmaker="system", target_odds=999, min_probability=0.5)
    result = select_ranged_leg_slip(db_session, criteria, 10, target_min, target_max)

    assert result.met_target
    assert len(result.legs) == 10
    assert result.combined_odds == pytest.approx(window0, rel=1e-6)
    assert sorted(leg.decimal_odds for leg in result.legs) == sorted(odds_list[0:10])


def test_select_ranged_leg_slip_reports_the_closest_miss_without_publishing_it(db_session):
    odds_list = [round(1.05 + 0.03 * i, 2) for i in range(15)]
    _ladder_matches(db_session, odds_list)

    criteria = SlipCriteria(bookmaker="system", target_odds=999, min_probability=0.5)
    result = select_ranged_leg_slip(db_session, criteria, 10, 10_000.0, 20_000.0)

    assert not result.met_target
    assert len(result.legs) == 10  # the closest window, not nothing
    assert any("closest achievable" in w for w in result.warnings)


def test_select_ranged_leg_slip_fails_cleanly_with_too_few_candidates(db_session):
    _ladder_matches(db_session, [1.20, 1.25, 1.30])

    criteria = SlipCriteria(bookmaker="system", target_odds=999, min_probability=0.5)
    result = select_ranged_leg_slip(db_session, criteria, 10, 5.0, 10.0)

    assert not result.met_target
    assert result.legs == []
    assert "need 10 for a full slip" in result.warnings[0]


def test_select_ranged_leg_slip_combined_probability_matches_the_chosen_legs(db_session):
    odds_list = [round(1.05 + 0.03 * i, 2) for i in range(12)]
    _ladder_matches(db_session, odds_list)

    window0 = math.prod(odds_list[0:10])
    criteria = SlipCriteria(bookmaker="system", target_odds=999, min_probability=0.5)
    result = select_ranged_leg_slip(db_session, criteria, 10, window0 - 0.01, window0 + 0.01)

    assert result.met_target
    expected_probability = 1.0
    for leg in result.legs:
        expected_probability *= leg.model_probability
    assert result.combined_probability == pytest.approx(expected_probability)


# --- select_floor_leg_slip: leg-count range, open-ended target --------------
#
# The shape scripts/generate_high_risk_slips.py needs: a variable leg count
# (10-20, not a fixed 10) and a floor rather than a closed band -- "at least
# 50x", with no ceiling.


def test_select_floor_leg_slip_always_takes_at_least_min_legs(db_session):
    """Even when the floor is cleared well before min_legs worth of legs are
    in, the slip still comes out at min_legs -- the leg count is a
    requirement of the shape, not just whatever it takes to clear the odds."""

    odds_list = [2.0] * 15  # six legs alone would clear 50x (2**6 = 64)
    _ladder_matches(db_session, odds_list)

    criteria = SlipCriteria(bookmaker="system", target_odds=999, min_probability=0.5)
    result = select_floor_leg_slip(db_session, criteria, 10, 20, 50.0)

    assert result.met_target
    assert len(result.legs) == 10
    assert result.combined_odds == pytest.approx(2.0 ** 10)


def test_select_floor_leg_slip_adds_legs_past_min_until_the_floor_clears(db_session):
    """min_legs worth of the safest legs isn't enough to clear the floor, so
    it keeps adding (still cheapest-first) past min_legs, up to max_legs."""

    odds_list = [round(1.05 + 0.03 * i, 2) for i in range(20)]
    _ladder_matches(db_session, odds_list)

    target = math.prod(odds_list[0:14])  # needs 14 legs, more than the 10-leg minimum
    criteria = SlipCriteria(bookmaker="system", target_odds=999, min_probability=0.5)
    result = select_floor_leg_slip(db_session, criteria, 10, 20, target)

    assert result.met_target
    assert len(result.legs) == 14
    assert sorted(leg.decimal_odds for leg in result.legs) == sorted(odds_list[0:14])


def test_select_floor_leg_slip_stops_at_max_legs_short_of_the_floor(db_session):
    odds_list = [round(1.05 + 0.03 * i, 2) for i in range(20)]
    _ladder_matches(db_session, odds_list)

    criteria = SlipCriteria(bookmaker="system", target_odds=999, min_probability=0.5)
    result = select_floor_leg_slip(db_session, criteria, 10, 20, 10_000.0)

    assert not result.met_target
    assert len(result.legs) == 20
    assert any("short of the 10000.00 target" in w for w in result.warnings)


def test_select_floor_leg_slip_fails_cleanly_with_too_few_candidates(db_session):
    _ladder_matches(db_session, [1.20, 1.25, 1.30])

    criteria = SlipCriteria(bookmaker="system", target_odds=999, min_probability=0.5)
    result = select_floor_leg_slip(db_session, criteria, 10, 20, 50.0)

    assert not result.met_target
    assert result.legs == []
    assert "need at least 10" in result.warnings[0]


def test_select_floor_leg_slip_excludes_matches_already_used(db_session):
    """The exclusion set a caller builds slip-over-slip from -- without it,
    a second call over the same pool would just reproduce the first."""

    odds_list = [round(1.05 + 0.03 * i, 2) for i in range(20)]
    matches = _ladder_matches(db_session, odds_list)
    first_ten = frozenset(m.id for m in matches[:10])

    criteria = SlipCriteria(bookmaker="system", target_odds=999, min_probability=0.5)
    result = select_floor_leg_slip(db_session, criteria, 10, 10, 1.0, exclude_match_ids=first_ten)

    assert result.met_target
    assert all(leg.match_id not in first_ten for leg in result.legs)
    assert sorted(leg.decimal_odds for leg in result.legs) == sorted(odds_list[10:20])


def test_a_ranked_slip_uses_each_market_for_one_leg(db_session):
    """With every match a heavy favourite, one market (Draw No Bet or a wide
    handicap) is the strongest outcome everywhere -- a plain safest-first
    pick used to fill the whole slip with it. Each market now gives one leg;
    the rest come from the next-safest market on other matches."""

    from collections import Counter

    teams = []
    for i in range(16):
        t = Team(name=f"Club {i}", league="English Premier League", aliases=[])
        db_session.add(t)
        teams.append(t)
    db_session.commit()
    for i in range(8):
        m = Match(
            league="English Premier League", season="2025-26", date=BASE + dt.timedelta(hours=i + 1),
            home_team_id=teams[2 * i].id, away_team_id=teams[2 * i + 1].id, status="SCHEDULED",
        )
        db_session.add(m)
        db_session.commit()
        db_session.refresh(m)
        db_session.add(_prediction(m.id, home=0.88 - i * 0.01, draw=0.08, away=0.04 + i * 0.01))
    db_session.commit()

    pick = select_legs_by_confidence(db_session, min_probability=0.5, max_legs=8)
    families = Counter("Handicap" if leg.market.startswith("Handicap ") else leg.market for leg in pick.legs)
    # This data only yields Match Result and Double Chance in the default
    # set, so one of each -- not eight of whichever is strongest -- and the
    # slip says why it's short.
    assert families == Counter({"Double Chance": 1, "Match Result": 1})
    assert len({leg.match_id for leg in pick.legs}) == len(pick.legs)  # still one leg per match
    assert any("keeping each market to 1 leg" in w for w in pick.warnings)

    # Choosing the markets yourself: one leg each across them.
    chosen = select_legs_by_confidence(
        db_session, min_probability=0.5, max_legs=2, markets=("Match Result", "Double Chance", "Both Teams To Score"),
    )
    assert len({leg.market for leg in chosen.legs}) == len(chosen.legs) == 2


def test_a_single_chosen_market_still_fills_the_slip(db_session, three_matches):
    pick = select_legs_by_confidence(db_session, min_probability=0.5, max_legs=3, markets=("Match Result",))
    assert [leg.market for leg in pick.legs] == ["Match Result"] * 3


# --- per-user jitter: different members don't all land on the same slip ----


@pytest.fixture()
def closely_matched_matches(db_session):
    """Five matches whose Home Win probabilities sit within MAX_USER_JITTER
    of each other -- close enough that _user_jitter can plausibly reorder
    them for at least some user_salt, unlike three_matches's own 0.90/0.85/
    0.80 spread, which is wider than any jitter should ever cross."""

    made = {}
    for name in ["A1", "A2", "B1", "B2", "C1", "C2", "D1", "D2", "E1", "E2"]:
        team = Team(name=name, league="English Premier League", aliases=[])
        db_session.add(team)
        made[name] = team
    db_session.commit()
    for t in made.values():
        db_session.refresh(t)

    pairs = [("A1", "A2", 0.700), ("B1", "B2", 0.705), ("C1", "C2", 0.710), ("D1", "D2", 0.695), ("E1", "E2", 0.715)]
    matches = []
    for i, (home, away, prob) in enumerate(pairs):
        m = Match(
            league="English Premier League", season="2025-26", date=BASE + dt.timedelta(days=i + 1),
            home_team_id=made[home].id, away_team_id=made[away].id, status="SCHEDULED",
        )
        db_session.add(m)
        matches.append(m)
    db_session.commit()
    for m, (_, _, prob) in zip(matches, pairs):
        db_session.refresh(m)
        db_session.add(_prediction(m.id, home=prob, draw=(1 - prob) * 0.6, away=(1 - prob) * 0.4))
    db_session.commit()
    return matches


def test_no_user_salt_keeps_the_exact_legacy_safest_first_order(db_session, closely_matched_matches):
    """None (no authenticated caller threaded through) must reproduce the
    pre-jitter ranking exactly -- the default stays the plain probability
    sort, unchanged."""

    pick = select_legs_by_confidence(db_session, min_probability=0.5, max_legs=5)
    probs = [leg.model_probability for leg in pick.legs]
    assert probs == sorted(probs, reverse=True)


def test_different_members_can_land_on_a_different_top_leg(db_session, closely_matched_matches):
    """Two different members asking for the exact same criteria must not be
    guaranteed the identical slip -- the whole point of user_salt. Tried
    across enough distinct salts that this is a statement about the
    mechanism, not a flake: hashlib.sha256 is deterministic, so if any
    salt in a reasonably large sample reorders the top leg, the mechanism
    demonstrably works."""

    tops = set()
    for user_id in range(1, 30):
        pick = select_legs_by_confidence(db_session, min_probability=0.5, max_legs=1, user_salt=user_id)
        tops.add(pick.legs[0].match_id)
    assert len(tops) > 1, "every one of 29 different members landed on the identical top leg"


def test_the_same_member_gets_the_same_slip_every_time(db_session, closely_matched_matches):
    """Jitter is deterministic per (user, leg) -- generating twice without
    clicking Refresh must not itself be a second source of randomness."""

    first = select_legs_by_confidence(db_session, min_probability=0.5, max_legs=5, user_salt=42)
    second = select_legs_by_confidence(db_session, min_probability=0.5, max_legs=5, user_salt=42)
    assert [leg.match_id for leg in first.legs] == [leg.match_id for leg in second.legs]


def test_jitter_never_promotes_a_much_weaker_leg_above_a_much_stronger_one(db_session, three_matches):
    """three_matches's own 0.90/0.85/0.80 Home Win spread is wider than
    MAX_USER_JITTER on both sides, so restricted to just that market the top
    leg must stay on the strongest match (Arsenal vs Chelsea) for every
    user_salt -- jitter reorders near-ties, it never overrides a real
    quality gap. (Left to the default market set, Double Chance's own
    derived probabilities for these three matches -- 0.96/0.94/0.92 --
    happen to compress to within jitter range of each other; that is
    jitter correctly doing its job on a genuine near-tie, not a bug, and
    is exactly what test_different_members_can_land_on_a_different_top_leg
    covers on purpose -- not what this test is isolating.)"""

    strongest_match_id = three_matches[0].id
    for user_id in range(1, 15):
        pick = select_legs_by_confidence(
            db_session, min_probability=0.5, max_legs=1, markets=("Match Result",), user_salt=user_id,
        )
        assert pick.legs[0].match_id == strongest_match_id


def test_jitter_also_varies_feature_every_market_s_choice_of_match(db_session, closely_matched_matches):
    """select_legs_featuring_every_market's own per-market ranking goes
    through the same _user_jitter -- not just select_legs_by_confidence's."""

    tops = set()
    for user_id in range(1, 30):
        pick = select_legs_featuring_every_market(
            db_session, min_probability=0.5, max_legs=1, markets=("Match Result",), user_salt=user_id,
        )
        tops.add(pick.legs[0].match_id)
    assert len(tops) > 1, "every one of 29 different members featured the identical match"


def test_a_stored_leg_calibration_corrects_ranking_and_the_floor(db_session, three_matches):
    """Graded history says Match Result legs claimed at 85-90% landed far less:
    the corrected numbers are what AI Generation ranks, filters and shows."""

    from app.leg_calibration import LegCalibration

    LegCalibration(curves={"Match Result": [(0.80, 0.70), (0.90, 0.78)]}, legs=500).save(db_session)

    pick = select_legs_by_confidence(db_session, min_probability=0.72, max_legs=3, markets=("Match Result",))

    # 0.90 -> 0.78 and 0.85 -> 0.74 clear the 72% floor; 0.80 -> 0.70 no longer does.
    assert [round(leg.model_probability, 2) for leg in pick.legs] == [0.78, 0.74]
    assert pick.candidates_considered == 2


def test_with_no_stored_calibration_nothing_changes(db_session, three_matches):
    pick = select_legs_by_confidence(db_session, min_probability=0.5, max_legs=3, markets=("Match Result",))
    assert [round(leg.model_probability, 2) for leg in pick.legs] == [0.90, 0.85, 0.80]
