"""Picks a member says to leave out ("no Under 4.5", "no draws") never appear on a slip."""

from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from app.betcode.selection import select_legs_by_confidence, select_legs_near_odds, select_random_legs
from app.db.models import Match, Prediction, Team
from app.main import app
from app.timeutil import utcnow

BASE = utcnow()
LEAGUE = "English Premier League"


def _match(db, i, home=0.5, under45=0.93):
    teams = [Team(name=f"Home{i}", league=LEAGUE, aliases=[]), Team(name=f"Away{i}", league=LEAGUE, aliases=[])]
    db.add_all(teams)
    db.commit()
    m = Match(league=LEAGUE, season="2025-26", date=BASE + dt.timedelta(days=2, minutes=i),
              home_team_id=teams[0].id, away_team_id=teams[1].id, status="SCHEDULED")
    db.add(m)
    db.commit()
    draw = (1 - home) * 0.55
    db.add(Prediction(
        match_id=m.id, model_version="test", home_win=home, draw=draw, away_win=1 - home - draw,
        over_probabilities={"0.5": 0.96, "1.5": 0.8, "2.5": 0.55, "3.5": 0.3, "4.5": 1 - under45},
        btts_yes=0.5, btts_no=0.5, correct_score_probabilities={"2-1": 0.11}, most_likely_score="2-1",
        most_likely_score_probability=0.11, global_outcome_market="Match Result", global_outcome_selection="Home Win",
        global_outcome_probability=home, confidence="HIGH", data_quality_score=1.0, model_agreement_score=0.9,
        explanation={"positive": [], "negative": []}, model_breakdown={},
    ))
    db.commit()
    return m


@pytest.fixture()
def games(db_session):
    return [_match(db_session, i, home=0.3 + 0.05 * i) for i in range(12)]


def _picks(pick):
    return {(leg.market, leg.selection) for leg in pick.legs}


def test_a_pick_to_avoid_is_never_used(db_session, games):
    base = dict(min_probability=0.5, max_legs=20, markets=("Total Goals 4.5",), whole_catalog=False)
    assert ("Total Goals 4.5", "Under 4.5") in _picks(select_legs_by_confidence(db_session, **base))
    avoiding = select_legs_by_confidence(db_session, avoid=frozenset({("Total Goals 4.5", "Under 4.5")}), **base)
    assert ("Total Goals 4.5", "Under 4.5") not in _picks(avoiding)


def test_a_whole_market_can_be_avoided(db_session, games):
    wide = dict(min_probability=0.5, max_legs=20, whole_catalog=True)
    assert any(m == "Match Result" for m, _ in _picks(select_legs_by_confidence(db_session, **wide)))
    out = select_legs_by_confidence(db_session, avoid=frozenset({("Match Result", None)}), **wide)
    assert all(m != "Match Result" for m, _ in _picks(out))


def test_avoiding_applies_to_random_and_price_slips_too(db_session, games):
    avoid = frozenset({("Total Goals 4.5", "Under 4.5"), ("Match Result", "Draw")})
    random_pick = select_random_legs(db_session, min_probability=0.5, min_legs=10, max_legs=12, whole_catalog=True, avoid=avoid)
    assert not (_picks(random_pick) & set(avoid))
    near = select_legs_near_odds(db_session, target_odds=3.0, min_probability=0.5, whole_catalog=True, avoid=avoid)
    assert not (_picks(near) & set(avoid))


def test_the_route_takes_a_list_of_picks_to_avoid(db_session, games, auth_headers):
    client = TestClient(app)
    body = {"min_probability": 0.5, "max_legs": 20, "markets": ["Total Goals 4.5"], "leagues": [LEAGUE]}
    with_it = client.post("/api/betcodes/suggest", json=body, headers=auth_headers).json()
    assert any(l["selection"] == "Under 4.5" for l in with_it["legs"])
    without = client.post("/api/betcodes/suggest", json={**body, "avoid": [{"market": "Total Goals 4.5", "selection": "Under 4.5"}]},
                          headers=auth_headers).json()
    assert all(l["selection"] != "Under 4.5" for l in without["legs"])


# --- a different kind of bet on every game -----------------------------------------------------------------------


def _varied(db, n=16):
    """Games whose goal lines, result and BTTS all differ, so many kinds of bet qualify."""
    out = []
    for i in range(n):
        m = _match(db, i, home=0.35 + 0.035 * (i % 16), under45=0.90 + 0.005 * (i % 4))
        p = db.query(Prediction).filter_by(match_id=m.id).one()
        p.over_probabilities = {"0.5": 0.93 + 0.004 * (i % 5), "1.5": 0.70 + 0.03 * (i % 6), "2.5": 0.40 + 0.04 * (i % 7),
                                "3.5": 0.22 + 0.02 * (i % 5), "4.5": 0.07 + 0.01 * (i % 4)}
        p.btts_yes, p.btts_no = 0.45 + 0.03 * (i % 6), 0.55 - 0.03 * (i % 6)
        out.append(m)
    db.commit()
    return out


def _quote_everything(db, matches):
    """Every selection of the kinds of bet that carry prices is quoted, at short prices: 1.1 to 1.5."""
    from app.assistant import slip_request
    from app.db.models import MatchOdds

    wanted = ("Match Result", "Double Chance", "Draw No Bet", "Both Teams To Score", "Total Goals 1.5", "Total Goals 2.5",
              "Total Goals 3.5", "Total Goals 4.5")
    catalog = slip_request.selections_by_market()
    for m in matches:
        for market in wanted:
            for selection in catalog[market]:
                price = round(1.1 + ((len(market) + len(selection)) % 5) * 0.1, 2)
                db.add(MatchOdds(match_id=m.id, bookmaker="Bet9ja", market=market, selection=selection, decimal_odds=price))
    db.commit()


def test_bet_groups_make_every_goal_line_one_kind_of_bet():
    from app.betcode.selection import _bet_group

    assert {_bet_group(m) for m in ("Total Goals 0.5", "Total Goals 4.5", "Home Goals 1.5", "HT Total Goals 2.5",
                                    "2H Total Goals 0.5")} == {"Goals over/under"}
    assert _bet_group("Handicap +3") == _bet_group("Asian Handicap -0.5") == "Handicap"
    assert _bet_group("Total Corners 9.5") == _bet_group("Total Corners 11.5") == "Total Corners"
    assert len({_bet_group(m) for m in ("Match Result", "Both Teams To Score", "Double Chance", "Draw No Bet")}) == 4


def test_a_slip_with_no_market_chosen_uses_a_different_kind_of_bet_on_each_game(db_session):
    """Every game a different kind of bet while the kinds last; then kinds repeat evenly, so a long slip still
    gets the number of games asked for ("30 games" mustn't stop at the number of kinds)."""
    import math
    from collections import Counter
    from app.betcode.selection import _bet_group

    _varied(db_session)
    short = select_legs_by_confidence(db_session, min_probability=0.5, max_legs=3, whole_catalog=True)
    kinds3 = [_bet_group(leg.market) for leg in short.legs]
    assert len(short.legs) == 3 and len(set(kinds3)) == 3            # enough kinds: all different

    full = select_legs_by_confidence(db_session, min_probability=0.5, max_legs=12, whole_catalog=True)
    counts = Counter(_bet_group(leg.market) for leg in full.legs)
    assert len(full.legs) == 12                                         # the count asked for, not the kinds
    assert len({leg.match_id for leg in full.legs}) == 12
    assert max(counts.values()) <= math.ceil(12 / len(counts))          # repeats spread evenly
    assert any("used again" in w for w in full.warnings)


def test_a_price_slip_with_no_market_chosen_is_varied_too(db_session):
    from app.betcode.selection import _bet_group
    from app.db.models import MatchOdds

    for m in _varied(db_session):
        for market, selection, price in (("Match Result", "Home Win", 1.6), ("Total Goals 1.5", "Over 1.5", 1.3),
                                         ("Total Goals 0.5", "Over 0.5", 1.1), ("Both Teams To Score", "No", 1.7),
                                         ("Double Chance", "1X", 1.25), ("Total Goals 4.5", "Under 4.5", 1.1)):
            db_session.add(MatchOdds(match_id=m.id, bookmaker="Bet9ja", market=market, selection=selection, decimal_odds=price))
    db_session.commit()
    pick = select_legs_near_odds(db_session, target_odds=3.5, min_probability=0.5, whole_catalog=True)
    kinds = [_bet_group(leg.market) for leg in pick.legs]
    assert pick.legs and all(leg.decimal_odds for leg in pick.legs)
    assert kinds.count("Goals over/under") <= 1 and len(set(kinds)) == len(kinds)


def test_a_price_slip_repeats_a_kind_of_bet_only_when_the_target_needs_it(db_session):
    from app.betcode.selection import _bet_group
    from app.db.models import MatchOdds

    for m in _varied(db_session):
        for market, selection, price in (("Match Result", "Home Win", 1.6), ("Total Goals 1.5", "Over 1.5", 1.3),
                                         ("Both Teams To Score", "No", 1.7)):
            db_session.add(MatchOdds(match_id=m.id, bookmaker="Bet9ja", market=market, selection=selection, decimal_odds=price))
    db_session.commit()
    # Three kinds of bet are priced; 30 odds can't be reached with one leg of each, so kinds repeat -- and it gets there.
    pick = select_legs_near_odds(db_session, target_odds=30, min_probability=0.5, whole_catalog=True)
    assert 30 * 0.92 <= pick.combined_odds <= 30 * 1.15
    assert len({_bet_group(l.market) for l in pick.legs}) == 3 and len(pick.legs) > 3
    # With three kinds to choose from a repeat is expected, so it isn't flagged; it is when only one or two qualify.


def test_the_chance_floor_is_never_lowered_to_find_variety(db_session):
    """"Safe" (85%+) stays safe: every game is at least that likely, even when that leaves few kinds of bet."""
    from app.db.models import MatchOdds

    for m in _varied(db_session):
        for market, selection, price in (("Total Goals 4.5", "Under 4.5", 1.1), ("Total Goals 1.5", "Over 1.5", 1.25),
                                         ("Match Result", "Home Win", 1.7), ("Both Teams To Score", "No", 1.8),
                                         ("Double Chance", "1X", 1.3)):
            db_session.add(MatchOdds(match_id=m.id, bookmaker="Bet9ja", market=market, selection=selection, decimal_odds=price))
    db_session.commit()
    pick = select_legs_near_odds(db_session, target_odds=1.8, min_probability=0.85, whole_catalog=True)
    assert pick.legs and all(leg.model_probability >= 0.85 for leg in pick.legs)
    # And when the price can't be reached at that floor, it says so instead of loosening it.
    hard = select_legs_near_odds(db_session, target_odds=200, min_probability=0.85, whole_catalog=True)
    assert all(leg.model_probability >= 0.85 for leg in hard.legs)
    assert hard.combined_odds < 200 * 0.92 and any("short of 200" in w for w in hard.warnings)


def test_a_count_with_a_price_gives_exactly_that_many_games_in_a_mix_of_kinds(db_session):
    """"12 safe games aimed at 15 odds": that many games, none below the floor, and not one market piled up."""
    from app.betcode.selection import _bet_group

    _quote_everything(db_session, _varied(db_session, n=40))
    pick = select_legs_near_odds(db_session, target_odds=15, max_legs=12, min_probability=0.7, whole_catalog=True)
    kinds = [_bet_group(leg.market) for leg in pick.legs]
    assert len(pick.legs) == 12 and all(leg.model_probability >= 0.7 for leg in pick.legs)
    assert 15 * 0.92 <= pick.combined_odds <= 15 * 1.15
    assert len({leg.match_id for leg in pick.legs}) == 12
    assert len(set(kinds)) >= 3 and max(kinds.count(k) for k in set(kinds)) <= 6  # never more than half on one kind


def test_two_kinds_of_bet_never_become_one_market_even_if_the_price_is_missed(db_session):
    """Only goal lines and one other kind are priced: no more than half the slip is goals, and a miss is said."""
    from app.assistant import slip_request
    from app.betcode.selection import _bet_group
    from app.db.models import MatchOdds

    for m in _varied(db_session, n=40):
        quotes = [("Total Goals 4.5", "Under 4.5", 1.1), ("Total Goals 1.5", "Over 1.5", 1.25), ("Total Goals 3.5", "Under 3.5", 1.2)]
        quotes += [("Double Chance", sel, 1.15 + 0.05 * k) for k, sel in enumerate(slip_request.selections_by_market()["Double Chance"])]
        for market, selection, price in quotes:
            db_session.add(MatchOdds(match_id=m.id, bookmaker="B", market=market, selection=selection, decimal_odds=price))
    db_session.commit()
    pick = select_legs_near_odds(db_session, target_odds=15, max_legs=12, min_probability=0.7, whole_catalog=True)
    kinds = [_bet_group(leg.market) for leg in pick.legs]
    assert max(kinds.count(k) for k in set(kinds)) <= 6 and len(set(kinds)) >= 2


def test_the_more_games_the_safer_each_one_must_be(db_session):
    """A long slip asks more of each game (risk multiplies): 12 games at a 60% floor come out at 86% or better when
    enough kinds of bet are that safe, while a short slip may use the weaker games."""
    from app.betcode.selection import SAFER_FLOOR_BASE, SAFER_FLOOR_MAX, SAFER_FLOOR_PER_GAME

    assert round(min(SAFER_FLOOR_MAX, SAFER_FLOOR_BASE + SAFER_FLOOR_PER_GAME * 6), 2) == 0.74
    assert round(min(SAFER_FLOOR_MAX, SAFER_FLOOR_BASE + SAFER_FLOOR_PER_GAME * 12), 2) == 0.86
    assert round(min(SAFER_FLOOR_MAX, SAFER_FLOOR_BASE + SAFER_FLOOR_PER_GAME * 30), 2) == 0.90

    matches = []
    for i in range(40):
        strong = i % 2 == 0
        m = _match(db_session, i, home=0.93 if strong else 0.42, under45=0.96 if strong else 0.88)
        p = db_session.query(Prediction).filter_by(match_id=m.id).one()
        p.over_probabilities = {"0.5": 0.97, "1.5": 0.9 if strong else 0.65, "2.5": 0.6, "3.5": 0.3, "4.5": 0.04 if strong else 0.12}
        p.btts_no = 0.88 if strong else 0.45
        p.btts_yes = 1 - p.btts_no
        matches.append(m)
    db_session.commit()
    _quote_everything(db_session, matches)
    long_slip = select_legs_near_odds(db_session, target_odds=20, max_legs=12, min_probability=0.6, whole_catalog=True)
    assert len(long_slip.legs) == 12
    assert min(l.model_probability for l in long_slip.legs) >= 0.86
