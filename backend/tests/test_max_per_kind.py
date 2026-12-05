""""No market more than twice": a limit a member sets (in words to the slip assistant) on how many games any one kind
of bet may be used on. All goal over/under lines count as one kind. Every kind of slip keeps it, even when that
means a shorter slip, and says so."""

from __future__ import annotations

import datetime as dt
from collections import Counter

import pytest
from fastapi.testclient import TestClient

from app.assistant import slip_request
from app.betcode import slip_builder
from app.betcode.selection import _bet_group, _build_random_pool
from app.db.models import MatchOdds
from app.main import app
from tests.test_select_band_legs import add_matches

TODAY = dt.date(2026, 12, 1)


def kinds(legs) -> Counter:
    return Counter(_bet_group(leg.market if hasattr(leg, "market") else leg["market"]) for leg in legs)


@pytest.fixture()
def games(db_session):
    """30 games with the whole catalog open, and a stored price on every pick (a little under fair), so price and
    value slips have many kinds of bet to choose from -- goal lines among the cheapest and likeliest."""

    add_matches(db_session, 10, 0.75, 0.15, 0.10, full_catalog=True, hours_ahead=30)
    add_matches(db_session, 10, 0.62, 0.22, 0.16, start=100, full_catalog=True, hours_ahead=30)
    add_matches(db_session, 10, 0.48, 0.27, 0.25, start=200, full_catalog=True, hours_ahead=30)
    pool = _build_random_pool(db_session, min_probability=0.5, markets=(), leagues=(), league=None, days_ahead=7,
                              whole_catalog=True)
    for legs in pool.values():
        for leg in legs:
            # Every third pick priced a touch over fair, so a value slip has some to use.
            fair = 1 / leg.model_probability
            price = fair * (1.06 if (leg.match_id + len(leg.market)) % 3 == 0 else 0.93)
            if price > 1.01:
                db_session.add(MatchOdds(match_id=leg.match_id, bookmaker="Bet9ja", market=leg.market,
                                         selection=leg.selection, decimal_odds=round(price, 2)))
    db_session.commit()


@pytest.mark.parametrize("settings", [
    {"max_legs": 20},                                              # ordinary, whole catalog
    {"max_legs": 12, "style": "accumulator"},                      # mixed accumulator
    {"max_legs": 10, "markets": ["Total Goals 1.5", "Total Goals 2.5", "Match Result", "Double Chance"]},
    {"max_legs": 8, "markets": ["Total Goals 1.5", "Both Teams To Score"], "feature_all_markets": True},
    {"target_odds": 20},                                           # price slip, the price decides the count
    {"target_odds": 30, "max_legs": 10},                           # price slip with a count
    {"prefer_value": True, "max_legs": 8},                         # value slip
])
def test_no_kind_of_bet_is_used_more_than_the_limit_on_any_kind_of_slip(db_session, games, settings):
    pick = slip_builder.build(db_session, {"min_probability": 0.55, "days_ahead": 7, "leagues": [],
                                           **settings, "max_per_kind": 2})
    assert pick.legs, pick.warnings
    assert max(kinds(pick.legs).values()) <= 2, kinds(pick.legs)
    assert len({leg.match_id for leg in pick.legs}) == len(pick.legs)


def test_without_the_limit_a_long_slip_does_repeat_kinds(db_session, games):
    """The limit is what keeps the slip mixed -- not something every slip already did."""

    pick = slip_builder.build(db_session, {"min_probability": 0.55, "leagues": [], "max_legs": 10,
                                           "markets": ["Total Goals 1.5", "Total Goals 2.5", "Match Result"]})
    assert max(kinds(pick.legs).values()) > 2


def test_a_slip_the_limit_shortens_says_why(db_session, games):
    pick = slip_builder.build(db_session, {"min_probability": 0.55, "leagues": [], "max_legs": 10,
                                           "markets": ["Total Goals 1.5", "Total Goals 2.5"], "max_per_kind": 2})
    assert len(pick.legs) == 2  # both goal lines are one kind
    assert any("more than twice" in w for w in pick.warnings), pick.warnings


def _read(raw, db, current=None):
    return slip_request.sanitise(raw, db, TODAY, current)


def test_the_assistant_reads_the_limit_and_keeps_it_on_screen(db_session):
    current = {"max_legs": 10, "min_probability": 0.7, "markets": [], "leagues": [], "teams": []}
    out = _read({"intent": "refine", "max_per_market": 2, "summary": "No kind of bet more than twice"}, db_session,
                current)
    assert out.criteria["max_per_kind"] == 2 and out.criteria["max_legs"] == 10

    # A later follow-up keeps it; 0 removes it; nonsense is clamped.
    kept = _read({"intent": "refine", "min_probability": 0.8}, db_session, {**current, "max_per_kind": 2})
    assert kept.criteria["max_per_kind"] == 2
    cleared = _read({"intent": "refine", "max_per_market": 0}, db_session, {**current, "max_per_kind": 2})
    assert "max_per_kind" not in cleared.criteria
    assert _read({"intent": "build", "max_per_market": 99}, db_session).criteria["max_per_kind"] == 10
    assert "max_per_market" in slip_request.SLIP_REPLY_SCHEMA["required"]


def test_the_route_takes_the_limit_and_keeps_it_for_generate_again(db_session, games, auth_headers):
    client = TestClient(app)
    res = client.post("/api/betcodes/suggest", headers=auth_headers, json={
        "max_legs": 10, "min_probability": 0.55, "markets": ["Total Goals 1.5", "Total Goals 2.5", "Match Result",
                                                             "Double Chance", "Both Teams To Score"],
        "max_per_kind": 2,
    })
    assert res.status_code == 200, res.text
    assert max(kinds(res.json()["legs"]).values()) <= 2
    assert client.post("/api/betcodes/suggest", headers=auth_headers,
                       json={"markets": [], "max_per_kind": 0}).status_code == 422
    assert slip_builder.keepable_settings({"max_legs": 10, "max_per_kind": 2})["max_per_kind"] == 2


@pytest.fixture()
def few_kinds_priced(db_session):
    """Prices on only five kinds of bet, goal lines the likeliest: a price slip's usual "half the slip" share
    would let goals fill five of ten games."""

    add_matches(db_session, 30, 0.62, 0.22, 0.16, full_catalog=True, hours_ahead=30)
    pool = _build_random_pool(db_session, min_probability=0.5, markets=(), leagues=(), league=None, days_ahead=7,
                              whole_catalog=True)
    wanted = {"Goals over/under", "Match Result", "Double Chance", "Both Teams To Score", "Handicap"}
    for legs in pool.values():
        for leg in legs:
            if _bet_group(leg.market) in wanted and 1 / leg.model_probability > 1.02:
                db_session.add(MatchOdds(match_id=leg.match_id, bookmaker="Bet9ja", market=leg.market,
                                         selection=leg.selection, decimal_odds=round(0.95 / leg.model_probability, 2)))
    db_session.commit()


@pytest.mark.parametrize("settings", [{"target_odds": 15, "max_legs": 10}, {"target_odds": 25}])
def test_a_price_slip_keeps_the_limit_where_it_would_otherwise_repeat(db_session, few_kinds_priced, settings):
    base = {"min_probability": 0.55, "leagues": [], **settings}
    unlimited = slip_builder.build(db_session, base)
    assert max(kinds(unlimited.legs).values()) > 2  # what the limit is for

    limited = slip_builder.build(db_session, {**base, "max_per_kind": 2})
    assert limited.legs and max(kinds(limited.legs).values()) <= 2, kinds(limited.legs)
