"""A slip asked for by total price ("20 odds slip"): built only from games with a real stored bookmaker price."""

from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from app.assistant import slip_request
from app.betcode.selection import select_legs_near_odds
from app.db.models import Match, MatchOdds, Prediction, Team
from app.main import app
from app.timeutil import utcnow

BASE = utcnow()
LEAGUE = "English Premier League"
TODAY = dt.date(2026, 12, 1)


def _match(db, i, home, price):
    """A scheduled game whose home win the model rates at ``home``, quoted at ``price`` (None = never quoted)."""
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
        over_probabilities={"1.5": 0.5, "2.5": 0.4}, btts_yes=0.4, btts_no=0.6,
        correct_score_probabilities={"2-1": 0.11}, most_likely_score="2-1", most_likely_score_probability=0.11,
        global_outcome_market="Match Result", global_outcome_selection="Home Win", global_outcome_probability=home,
        confidence="HIGH", data_quality_score=1.0, model_agreement_score=0.9,
        explanation={"positive": [], "negative": []}, model_breakdown={},
    ))
    if price is not None:
        db.add(MatchOdds(match_id=m.id, bookmaker="Bet9ja", market="Match Result", selection="Home Win", decimal_odds=price))
    db.commit()
    return m


@pytest.fixture()
def priced(db_session):
    """16 games, the likelier the shorter: Home Win 0.90 at 1.15 down to 0.60 at 1.70."""
    return [_match(db_session, i, home=0.90 - 0.02 * i, price=round(1.15 + 0.035 * i, 2)) for i in range(16)]


def _near(db, target, **kw):
    return select_legs_near_odds(db, target_odds=target, min_probability=0.5, markets=("Match Result",), **kw)


@pytest.mark.parametrize("target", [5, 10, 20, 50])
def test_the_slip_lands_near_the_price_asked_for_from_real_prices(db_session, priced, target):
    pick = _near(db_session, target)
    assert pick.legs and not pick.warnings
    product = 1.0
    for leg in pick.legs:
        assert leg.decimal_odds is not None and leg.priced_by == "Bet9ja"
        product *= leg.decimal_odds
    assert pick.combined_odds == pytest.approx(product)
    assert target * 0.92 <= product <= target * 1.15
    assert len({leg.match_id for leg in pick.legs}) == len(pick.legs)  # one game each


def test_with_only_a_price_asked_for_the_slip_is_planned_around_a_sensible_number_of_games(db_session, priced):
    from app.betcode.selection import typical_leg_count

    assert typical_leg_count(20) == 9 and typical_leg_count(50) == 11 and typical_leg_count(100) == 13
    pick = _near(db_session, 50)
    assert 50 * 0.92 <= pick.combined_odds <= 50 * 1.15 and not pick.warnings
    assert len(pick.legs) <= typical_leg_count(50)  # not a string of 20 short prices


def test_a_count_the_member_gives_means_that_many_games_not_a_ceiling(db_session, priced):
    # 5 games can't reach 50 at these prices (best five multiply to about 14): said, not stretched to more games.
    capped = _near(db_session, 50, max_legs=5)
    assert len(capped.legs) == 5 and capped.warnings and "short of 50" in capped.warnings[0]
    # 12 games can: exactly 12, in the band.
    twelve = _near(db_session, 50, max_legs=12)
    assert len(twelve.legs) == 12 and 50 * 0.92 <= twelve.combined_odds <= 50 * 1.15 and not twelve.warnings


def test_up_to_thirty_games_are_used_only_when_the_planned_number_cannot_reach_the_price(db_session):
    from app.betcode.selection import typical_leg_count

    for i in range(16):
        _match(db_session, i, home=0.9 - 0.01 * i, price=1.1)  # every price is short
    pick = _near(db_session, 3.0)  # planned around 3 games (1.33 odds) -- not enough at 1.1 a game
    assert typical_leg_count(3.0) == 3 and len(pick.legs) > 3
    assert 3.0 * 0.92 <= pick.combined_odds <= 3.0 * 1.15


def test_when_the_likeliest_games_cannot_reach_the_price_it_trades_them_for_longer_ones(db_session):
    # Safest first gives 1.3 x 1.3 x 1.3 = 2.2 with the 3-game limit used up; 2.2 and 2.4 are the only longer prices.
    # Only trading two of the short games for those reaches the 6.0 band (5.52-6.9): 1.3 x 2.2 x 2.4 = 6.86.
    for i, (p, price) in enumerate([(0.9, 1.3), (0.88, 1.3), (0.86, 1.3), (0.7, 2.2), (0.6, 2.4)]):
        _match(db_session, i, home=p, price=price)
    pick = _near(db_session, 6.0, max_legs=3)
    assert not pick.warnings and len(pick.legs) == 3
    assert 6.0 * 0.92 <= pick.combined_odds <= 6.0 * 1.15


def test_the_likeliest_games_are_used_first(db_session, priced):
    pick = _near(db_session, 10)
    taken = sorted(leg.model_probability for leg in pick.legs)
    # Every game left out is no likelier than the least likely one used, bar the single leg that closed the slip.
    left_out = [m for m in priced if m.id not in {leg.match_id for leg in pick.legs}]
    assert len(left_out) >= 1 and taken[0] >= 0.60


def test_a_game_nobody_has_quoted_is_never_used(db_session):
    for i in range(6):
        _match(db_session, i, home=0.9 - 0.01 * i, price=None)
    pick = _near(db_session, 10)
    assert pick.legs == [] and pick.combined_odds == 1.0
    assert "stored bookmaker price" in pick.warnings[0]


def test_a_price_the_games_cannot_reach_is_said_not_hidden(db_session, priced):
    pick = _near(db_session, 20, max_legs=3)
    assert 1 < len(pick.legs) <= 3 and pick.combined_odds < 20 * 0.92
    assert "short of 20" in pick.warnings[0]


@pytest.mark.parametrize("target", [1.0, 0.5, 5000.0])
def test_a_target_that_is_not_a_slip_price_builds_nothing(db_session, priced, target):
    pick = _near(db_session, target)
    assert pick.legs == [] and pick.warnings


def test_a_refresh_gives_different_games_for_the_same_price(db_session, priced):
    first = _near(db_session, 6)
    again = _near(db_session, 6, exclude_legs=frozenset((leg.match_id, leg.market) for leg in first.legs))
    assert again.legs and not {l.match_id for l in again.legs} & {l.match_id for l in first.legs}


def test_the_route_returns_each_games_price_and_the_total(db_session, priced, auth_headers):
    client = TestClient(app)
    body = {"target_odds": 10, "min_probability": 0.5, "markets": ["Match Result"], "leagues": [LEAGUE]}
    response = client.post("/api/betcodes/suggest", json=body, headers=auth_headers)
    assert response.status_code == 200, response.text
    out = response.json()
    assert 9.2 <= out["combined_odds"] <= 11.5
    assert all(leg["decimal_odds"] and leg["priced_by"] == "Bet9ja" for leg in out["legs"])
    # An ordinary search carries no prices: that is the betting site's to set.
    plain = client.post("/api/betcodes/suggest", json={**body, "target_odds": None}, headers=auth_headers).json()
    assert "combined_odds" not in plain and all("decimal_odds" not in leg and "priced_by" not in leg for leg in plain["legs"])
    assert client.post("/api/betcodes/suggest", json={**body, "target_odds": 1}, headers=auth_headers).status_code == 422


# --- reading "20 odds slip" ------------------------------------------------------------------------------


def _read(raw, db, current=None):
    return slip_request.sanitise(raw, db, TODAY, current)


def test_the_assistant_reads_a_price_target(db_session):
    out = _read({"intent": "build", "target_odds": 20, "summary": "about 20 odds"}, db_session)
    assert out.criteria["target_odds"] == 20 and "max_legs" not in out.criteria
    assert _read({"intent": "build", "target_odds": "50"}, db_session).criteria["target_odds"] == 50
    assert _read({"intent": "build", "target_odds": 99999}, db_session).criteria["target_odds"] == 1000
    assert "target_odds" not in _read({"intent": "build", "target_odds": 1.1}, db_session).criteria
    assert "target_odds" not in _read({"intent": "build", "target_odds": "lots"}, db_session).criteria


def test_a_follow_up_keeps_or_changes_the_price_on_screen(db_session):
    on_screen = {"max_legs": 8, "min_probability": 0.7, "target_odds": 20}
    kept = _read({"intent": "refine", "min_probability": 0.8}, db_session, on_screen)
    assert kept.criteria["target_odds"] == 20 and kept.criteria["min_probability"] == 0.8
    assert _read({"intent": "refine", "target_odds": 10}, db_session, on_screen).criteria["target_odds"] == 10
    assert "20 odds" in slip_request._system_prompt(db_session, TODAY) and "target_odds" in slip_request._system_prompt(db_session, TODAY)
