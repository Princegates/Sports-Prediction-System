"""One of Europe's top clubs playing a club that isn't one: a generated slip treats the top club as the
favourite -- backs it to win, or to win or draw (its Double Chance) -- and never backs the other side."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from app.betcode import slip_builder
from app.betcode.top_clubs import favourite_side, top_club
from app.db.models import Match, Prediction, Team
from app.outcomes.engine import _sides_backed, generation_outcomes
from app.outcomes.registry import outcomes_from_prediction
from app.timeutil import utcnow
from tests.test_select_band_legs import _prediction

EPL = "English Premier League"


@pytest.mark.parametrize("name, league, club", [
    ("Liverpool FC", EPL, "Liverpool"),
    ("Manchester City FC", EPL, "Manchester City"),
    ("Club Atlético de Madrid", "Spanish La Liga", "Atletico Madrid"),
    ("Athletic Club", "Spanish La Liga", "Athletic Bilbao"),
    ("Real Betis Balompié", "Spanish La Liga", "Real Betis"),
    ("FC Internazionale Milano", "Italian Serie A", "Inter"),
    ("AC Milan", "Italian Serie A", "AC Milan"),
    ("FC Bayern München", "German Bundesliga", "Bayern Munich"),
    ("Bayer 04 Leverkusen", "German Bundesliga", "Bayer Leverkusen"),
    ("Paris Saint-Germain", "French Ligue 1", "Paris Saint-Germain"),
    ("Olympique de Marseille", "French Ligue 1", "Marseille"),
    ("OGC Nice", "French Ligue 1", "Nice"),
    ("AFC Ajax", "Dutch Eredivisie", "Ajax"),
    ("PSV Eindhoven", "Dutch Eredivisie", "PSV"),
    ("SL Benfica", "Portuguese Primeira Liga", "Benfica"),
    ("Sporting CP", "Portuguese Primeira Liga", "Sporting CP"),
    ("FC Porto", "Portuguese Primeira Liga", "Porto"),
    ("Fenerbahçe", "Turkish Süper Lig", "Fenerbahce"),
    ("Beşiktaş JK", "Turkish Süper Lig", "Besiktas"),
    ("Galatasaray SK", "Turkish Süper Lig", "Galatasaray"),
    ("Beşiktaş", "Turkish Süper Lig", "Besiktas"),
    ("Celtic", "Scottish Premiership", "Celtic"),
    ("Rangers", "Scottish Premiership", "Rangers"),
    ("Queens Park Rangers FC", "English Championship", None),
    ("Sporting Escaldes", "Andorran Primera Divisió", None),
    # Not top clubs: other clubs, look-alike names, and a big name outside the big five.
    ("AFC Bournemouth", EPL, None),
    ("Paris FC", "French Ligue 1", None),
    ("Inter Club d'Escaldes", "Andorran Primera Divisió", None),
    ("Liverpool", "Uruguayan Primera División", None),
    ("TSG 1899 Hoffenheim", "German Bundesliga", None),
])
def test_the_top_clubs_are_known_by_the_names_the_data_uses(name, league, club):
    assert top_club(name, league) == club


def test_only_a_top_club_against_another_club_has_a_favourite():
    assert favourite_side("Arsenal FC", EPL, "AFC Bournemouth", EPL) == "Home"
    assert favourite_side("Brentford FC", EPL, "Liverpool FC", EPL) == "Away"
    assert favourite_side("Arsenal FC", EPL, "Chelsea FC", EPL) is None  # both top: the model decides
    assert favourite_side("Brentford FC", EPL, "Fulham FC", EPL) is None


def test_the_top_club_is_backed_and_the_other_side_never_is_even_when_the_model_leans_the_other_way():
    # The model makes the away side slightly stronger (0.40 v 0.30); the home side is the top club.
    outcomes = generation_outcomes(outcomes_from_prediction(_prediction(1, 0.30, 0.30, 0.40, full_catalog=True)),
                                   favourite="Home")
    picks = {(o.market, o.selection) for o in outcomes}
    assert ("Double Chance", "Home/Draw") in picks  # win or draw
    assert ("Match Result", "Home Win") in picks and ("Draw No Bet", "Home") in picks
    for gone in (("Double Chance", "Draw/Away"), ("Double Chance", "Home/Away"), ("Match Result", "Away Win"),
                 ("Match Result", "Draw"), ("Draw No Bet", "Away"), ("Away Team or GG", "Yes"),
                 ("Away Win To Nil", "Yes"), ("Asian Handicap +0.5", "Away")):
        assert gone not in picks, gone
    assert not any({"Away", "both"} & _sides_backed(o) for o in outcomes)
    # Bets that back neither team are untouched.
    assert ("Both Teams To Score", "Yes") in picks and ("Total Goals 2.5", "Over 2.5") in picks


def test_any_other_game_keeps_the_usual_rule():
    outcomes = generation_outcomes(outcomes_from_prediction(_prediction(1, 0.60, 0.25, 0.15, full_catalog=True)))
    picks = {(o.market, o.selection) for o in outcomes}
    assert ("Double Chance", "Draw/Away") in picks  # the weaker side with cover
    assert ("Double Chance", "Home/Draw") not in picks  # the stronger side never with cover


def _game(db, home, away, league=EPL, *, probs=(0.35, 0.30, 0.35)):
    teams = [Team(name=home, league=league, aliases=[]), Team(name=away, league=league, aliases=[])]
    db.add_all(teams)
    db.commit()
    m = Match(league=league, season="2026", date=utcnow() + dt.timedelta(days=1), home_team_id=teams[0].id,
              away_team_id=teams[1].id, status="SCHEDULED")
    db.add(m)
    db.commit()
    p = _prediction(m.id, *probs, full_catalog=True)
    db.add(p)
    db.commit()
    return m


def test_a_double_chance_slip_backs_the_top_club_to_win_or_draw(db_session):
    _game(db_session, "AFC Bournemouth", "Liverpool FC", probs=(0.40, 0.30, 0.30))  # model leans Bournemouth
    _game(db_session, "FC Barcelona", "Rayo Vallecano", "Spanish La Liga", probs=(0.30, 0.30, 0.40))
    pick = slip_builder.build(db_session, {"max_legs": 2, "min_probability": 0.5, "markets": ["Double Chance"],
                                           "leagues": [EPL, "Spanish La Liga"]})
    got = {(leg.home_team, leg.selection) for leg in pick.legs}
    assert got == {("AFC Bournemouth", "Draw/Away"), ("FC Barcelona", "Home/Draw")}


def test_no_generated_slip_backs_the_other_side_of_a_top_club_game(db_session):
    _game(db_session, "Brentford FC", "Arsenal FC", probs=(0.45, 0.30, 0.25))
    for settings in ({"max_legs": 1, "min_probability": 0.3},
                     {"max_legs": 1, "min_probability": 0.3, "markets": ["Match Result", "Double Chance",
                                                                          "Draw No Bet"]},
                     {"max_legs": 1, "min_probability": 0.3, "style": "accumulator"}):
        pick = slip_builder.build(db_session, {"leagues": [EPL], **settings})
        for leg in pick.legs:  # Brentford are at home: nothing may back them
            backed = _sides_backed(SimpleNamespace(market=leg.market, selection=leg.selection))
            assert not ({"Home", "both"} & backed), (settings, leg.market, leg.selection)



# --- clubs the admin lists, and clear favourites from the ratings -----------------------------------------------

def test_a_club_the_admin_lists_is_a_favourite_in_any_league(db_session):
    from app import app_settings
    from app.betcode.top_clubs import FavouriteRule

    app_settings.set_values(db_session, {"favourite_clubs": "Hearts of Oak, Asante Kotoko"})
    rule = FavouriteRule.load(db_session)
    game = SimpleNamespace(home_team=SimpleNamespace(name="Medeama SC", league="Ghana Premier League"),
                           away_team=SimpleNamespace(name="Accra Hearts of Oak SC", league="Ghana Premier League"))
    assert rule.side(game) is None  # "Accra Hearts of Oak" isn't the name listed
    game.away_team.name = "Hearts of Oak"
    assert rule.side(game) == "Away"


def _rated(elo_diff, home, away):
    return SimpleNamespace(model_breakdown={"elo": {"elo_diff": elo_diff}}, home_win=home, away_win=away)


def test_the_ratings_make_a_clear_favourite_of_a_side_well_ahead():
    from app.betcode.top_clubs import FavouriteRule

    rule = FavouriteRule(elo_gap=150)
    game = SimpleNamespace(home_team=SimpleNamespace(name="Wigan", league="English League One"),
                           away_team=SimpleNamespace(name="Burton", league="English League One"))
    assert rule.side(game, _rated(180, 0.62, 0.15)) == "Home"
    assert rule.side(game, _rated(-200, 0.12, 0.66)) == "Away"
    assert rule.side(game, _rated(120, 0.50, 0.22)) is None  # not far enough ahead
    assert rule.side(game, _rated(170, 0.30, 0.40)) is None  # the model doesn't agree it's the likelier winner
    assert FavouriteRule(elo_gap=0).side(game, _rated(400, 0.8, 0.05)) is None  # switched off


def test_a_clear_favourite_is_backed_to_score_and_the_underdog_not_to():
    outcomes = generation_outcomes(outcomes_from_prediction(_prediction(1, 0.70, 0.20, 0.10, full_catalog=True)),
                                   favourite="Home")
    picks = {(o.market, o.selection) for o in outcomes}
    assert ("Home Goals 0.5", "Over 0.5") in picks and ("Away Goals 0.5", "Under 0.5") in picks
    assert ("Home Goals 0.5", "Under 0.5") not in picks and ("Away Goals 0.5", "Over 0.5") not in picks
    assert ("Home Clean Sheet", "Yes") in picks and ("Away Clean Sheet", "Yes") not in picks


def test_a_league_game_with_a_clear_favourite_from_the_ratings_gets_win_or_draw(db_session):
    m = _game(db_session, "Wigan Athletic", "Burton Albion", "English League One", probs=(0.62, 0.23, 0.15))
    p = db_session.query(Prediction).filter(Prediction.match_id == m.id).one()
    p.model_breakdown = {**p.model_breakdown, "elo": {"elo_diff": 190}}
    db_session.commit()
    pick = slip_builder.build(db_session, {"max_legs": 1, "min_probability": 0.5, "markets": ["Double Chance"],
                                           "leagues": ["English League One"]})
    assert [(leg.market, leg.selection) for leg in pick.legs] == [("Double Chance", "Home/Draw")]


# --- AI Generation: top-club games first ------------------------------------------------------------------------

@pytest.fixture()
def mixed_weekend(db_session):
    """Three games with a top club, rated a little LESS likely than three games without one."""

    top = [_game(db_session, h, a, probs=(0.62, 0.23, 0.15)) for h, a in
           (("Arsenal FC", "AFC Bournemouth"), ("Liverpool FC", "Brentford FC"), ("Chelsea FC", "Fulham FC"))]
    other = [_game(db_session, h, a, probs=(0.72, 0.18, 0.10)) for h, a in
             (("Everton FC", "Leeds United FC"), ("Wolverhampton Wanderers FC", "Burnley FC"),
              ("Brighton & Hove Albion FC", "Sunderland AFC"))]
    return top, other


@pytest.mark.parametrize("settings", [
    {"max_legs": 3},
    {"max_legs": 3, "markets": ["Match Result", "Double Chance"]},
    {"max_legs": 3, "style": "accumulator"},
])
def test_ai_generation_puts_top_club_games_first(db_session, mixed_weekend, settings):
    top, _ = mixed_weekend
    pick = slip_builder.build(db_session, {"min_probability": 0.5, "leagues": [EPL], **settings})
    assert len(pick.legs) == 3
    assert {leg.match_id for leg in pick.legs} == {m.id for m in top}, [(leg.home_team, leg.market) for leg in pick.legs]


def test_other_games_fill_the_slip_after_the_top_club_games(db_session, mixed_weekend):
    top, other = mixed_weekend
    pick = slip_builder.build(db_session, {"min_probability": 0.5, "leagues": [EPL], "max_legs": 5})
    ids = {leg.match_id for leg in pick.legs}
    assert {m.id for m in top} <= ids and len(ids & {m.id for m in other}) == 2


def test_a_price_slip_takes_top_club_games_first_when_the_price_allows(db_session, mixed_weekend):
    from app.db.models import MatchOdds

    top, other = mixed_weekend
    for m in top + other:
        db_session.add(MatchOdds(match_id=m.id, bookmaker="Bet9ja", market="Match Result", selection="Home Win",
                                 decimal_odds=1.5))
    db_session.commit()
    pick = slip_builder.build(db_session, {"min_probability": 0.5, "leagues": [EPL], "target_odds": 3.4,
                                           "max_legs": 3, "markets": ["Match Result"]})
    assert {leg.match_id for leg in pick.legs} == {m.id for m in top}


def test_the_random_slip_draws_top_club_games_first(db_session, mixed_weekend):
    import random

    from app.betcode.selection import select_random_legs

    top, _ = mixed_weekend
    for seed in range(5):  # whatever the draw, the top-club games come first
        pick = select_random_legs(db_session, min_probability=0.5, min_legs=3, max_legs=3, leagues=(EPL,),
                                  whole_catalog=True, team_driven=True, top_first=True, rng=random.Random(seed))
        assert {leg.match_id for leg in pick.legs} == {m.id for m in top}


def test_the_ai_generation_random_route_asks_for_top_club_games_first(monkeypatch, db_session, auth_headers):
    from fastapi.testclient import TestClient

    from app.api import routes_betcodes
    from app.main import app

    seen = {}
    real = routes_betcodes.select_random_legs
    monkeypatch.setattr(routes_betcodes, "select_random_legs", lambda *a, **k: seen.update(k) or real(*a, **k))
    TestClient(app).post("/api/betcodes/suggest-random", headers=auth_headers, json={})
    assert seen.get("top_first") is True
