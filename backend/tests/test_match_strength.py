"""Risk goes on the strong teams, not the close games: a game with no real favourite only takes safe picks, while a
strong favourite's game can carry a riskier bet (app.betcode.selection.strength_floor)."""

from __future__ import annotations

import pytest

from app.betcode.selection import _build_random_pool, select_legs_near_odds, strength_floor
from app.db.models import MatchOdds
from tests.test_select_band_legs import add_matches

CLOSE = (0.38, 0.27, 0.35)   # no real favourite
STRONG = (0.80, 0.13, 0.07)  # a strong home favourite


@pytest.mark.parametrize("favourite_win, floor", [
    (0.35, 0.65), (0.50, 0.65), (0.55, 0.575), (0.65, 0.425), (0.80, 0.20), (0.95, 0.0),
])
def test_the_closer_the_game_the_safer_its_pick_must_be(favourite_win, floor):
    assert strength_floor(favourite_win) == pytest.approx(floor)


def _games(db):
    close = add_matches(db, 4, *CLOSE, full_catalog=True)
    strong = add_matches(db, 4, *STRONG, start=10, full_catalog=True)
    return {m.id for m in close}, {m.id for m in strong}


def _pool(db, **kw):
    args = dict(min_probability=0.3, markets=(), leagues=(), league=None, days_ahead=3, whole_catalog=True)
    return _build_random_pool(db, **{**args, **kw})


def test_a_close_game_only_offers_safe_picks_and_a_strong_one_riskier_ones(db_session):
    close, strong = _games(db_session)
    pool = _pool(db_session)
    close_legs = [leg for m in close for leg in pool.get(m, [])]
    strong_legs = [leg for m in strong for leg in pool[m]]
    assert close_legs and all(leg.model_probability >= 0.65 for leg in close_legs)
    assert any(leg.model_probability < 0.60 for leg in strong_legs)  # the strong games can carry the risk

    # Without the rule the close games offer risky picks too -- so the rule is what keeps them off.
    loose = _pool(db_session, by_strength=False)
    assert any(leg.model_probability < 0.65 for m in close for leg in loose.get(m, []))


def test_markets_the_member_chose_are_not_second_guessed(db_session):
    close, _ = _games(db_session)
    pool = _pool(db_session, markets=("Match Result",), whole_catalog=False)
    assert close <= set(pool)  # 38% home wins, still there because the member asked for Match Result


def test_a_price_slip_puts_its_risk_on_the_strong_games(db_session):
    close, strong = _games(db_session)
    for legs in _pool(db_session, by_strength=False).values():
        for leg in legs:
            db_session.add(MatchOdds(match_id=leg.match_id, bookmaker="Bet9ja", market=leg.market,
                                     selection=leg.selection, decimal_odds=round(0.95 / leg.model_probability, 2)))
    db_session.commit()

    pick = select_legs_near_odds(db_session, target_odds=8, max_legs=6, min_probability=0.3, days_ahead=3,
                                 whole_catalog=True)
    assert len(pick.legs) == 6, pick.warnings
    on_close = [leg for leg in pick.legs if leg.match_id in close]
    on_strong = [leg for leg in pick.legs if leg.match_id in strong]
    assert all(leg.model_probability >= 0.65 for leg in on_close)
    assert on_strong and min(leg.model_probability for leg in pick.legs) == min(
        leg.model_probability for leg in on_strong)
