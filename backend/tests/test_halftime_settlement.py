"""A "1st Half"/"2nd Half" leg needs the match's half-time score (the second half is full time less half time).
API-Football sends it with every finished fixture; it is now kept, filled in for matches a settled pick is still
waiting on, and an "unresolved" pick is graded again once it arrives -- instead of sitting on "confirming result"
for good (a random daily pick's "2H Total Goals 2.5: Under 2.5" leg did, though it won)."""

from __future__ import annotations

import datetime as dt

from app.data import api_football_ingest
from app.data.api_football_ingest import matches_missing_halftime, store_halftime, sync_live_matches
from app.data.providers.api_football import ApiFootballClient
from app.db.models import AdminPick, BookingSlip, Match, Team
from app.pick_settlement import settle_admin_pick
from app.timeutil import utcnow


class ScriptedClient(ApiFootballClient):
    """The live board is empty; a by-id lookup answers from ``by_id``."""

    def __init__(self, by_id: dict[int, dict]):
        super().__init__("test-key")
        self.by_id = by_id
        self.calls: list[tuple[str, dict]] = []

    def get(self, path: str, params: dict | None = None) -> list[dict]:
        params = params or {}
        self.calls.append((path, params))
        self.quota.used_this_run += 1
        if "ids" in params:
            return [self.by_id[int(i)] for i in str(params["ids"]).split("-") if int(i) in self.by_id]
        return []


def _row(fixture_id: int, *, ft=(1, 1), ht=(1, 0), short="FT") -> dict:
    return {
        "fixture": {"id": fixture_id, "date": utcnow().isoformat() + "+00:00", "status": {"short": short}},
        "league": {"id": 94, "name": "Primeira Liga"},
        "teams": {"home": {"name": "FC Alverca"}, "away": {"name": "Moreirense FC"}},
        "goals": {"home": ft[0], "away": ft[1]},
        "score": {"halftime": {"home": ht[0], "away": ht[1]} if ht else {"home": None, "away": None},
                  "fulltime": {"home": ft[0], "away": ft[1]}},
    }


def _finished_match(db, *, fixture_id=5001, ft=(1, 1), days_ago=1) -> Match:
    home = Team(name="FC Alverca", league="Portuguese Primeira Liga", aliases=[])
    away = Team(name="Moreirense FC", league="Portuguese Primeira Liga", aliases=[])
    db.add_all([home, away])
    db.commit()
    match = Match(
        league="Portuguese Primeira Liga", season="2026", date=utcnow() - dt.timedelta(days=days_ago),
        home_team_id=home.id, away_team_id=away.id, status="FINISHED", home_score=ft[0], away_score=ft[1],
        api_fixture_id=fixture_id,
    )
    db.add(match)
    db.commit()
    db.refresh(match)
    return match


def _second_half_pick(db, match: Match, **kw) -> AdminPick:
    pick = AdminPick(
        legs=[{"match_id": match.id, "market": "2H Total Goals 2.5", "selection": "Under 2.5", "model_probability": 0.7}],
        priced=False, label="Random Daily Pick #2", source="system_random_daily_2",
        expires_at=utcnow() + dt.timedelta(days=1), **kw,
    )
    db.add(pick)
    db.commit()
    db.refresh(pick)
    return pick


def test_the_half_time_score_api_football_sends_is_kept():
    match = Match(league="x", season="1", date=utcnow(), home_team_id=1, away_team_id=2, status="FINISHED")
    assert store_halftime(match, _row(1, ht=(2, 0))) is True
    assert (match.ht_home_score, match.ht_away_score) == (2, 0)
    assert store_halftime(match, _row(1, ht=(0, 0))) is False  # never overwritten
    blank = Match(league="x", season="1", date=utcnow(), home_team_id=1, away_team_id=2, status="FINISHED")
    assert store_halftime(blank, _row(1, ht=None)) is False and blank.ht_home_score is None


def test_a_second_half_leg_settles_once_the_half_time_score_arrives(db_session):
    match = _finished_match(db_session, ft=(1, 1))
    pick = _second_half_pick(db_session, match)

    # No half-time score yet: the leg can't be graded.
    assert settle_admin_pick(db_session, pick) is True
    db_session.commit()
    assert pick.result == "unresolved" and pick.leg_results == ["unresolved"]

    # The live sync fills it in -- one request by fixture id -- and the next read settles the pick: 1-0 at
    # half-time, 1-1 at full time, so the second half had 1 goal: Under 2.5 won.
    assert [m.id for m in matches_missing_halftime(db_session)] == [match.id]
    client = ScriptedClient({5001: _row(5001, ft=(1, 1), ht=(1, 0))})
    report = sync_live_matches(db_session, client)
    assert report.halftimes_filled == 1
    assert ("fixtures", {"ids": "5001"}) in client.calls
    db_session.refresh(match)
    assert (match.ht_home_score, match.ht_away_score) == (1, 0)

    assert settle_admin_pick(db_session, pick) is True
    db_session.commit()  # as every reader that settles a pick does
    assert pick.result == "won" and pick.leg_results == ["won"]
    assert matches_missing_halftime(db_session) == []


def test_nothing_is_fetched_when_no_pick_is_waiting(db_session):
    _finished_match(db_session)
    client = ScriptedClient({})
    report = sync_live_matches(db_session, client)
    assert report.halftimes_filled == 0
    assert all("ids" not in params for _, params in client.calls)


def test_a_finished_fixture_from_the_live_board_keeps_its_half_time_score(db_session, monkeypatch):
    home = Team(name="FC Alverca", league="Portuguese Primeira Liga", aliases=[])
    away = Team(name="Moreirense FC", league="Portuguese Primeira Liga", aliases=[])
    db_session.add_all([home, away])
    db_session.commit()
    kickoff = utcnow() - dt.timedelta(hours=2)
    match = Match(league="Portuguese Primeira Liga", season="2026", date=kickoff, home_team_id=home.id,
                  away_team_id=away.id, status="LIVE", api_fixture_id=5002)
    db_session.add(match)
    db_session.commit()
    monkeypatch.setitem(api_football_ingest.ID_TO_LEAGUE, 94, "Portuguese Primeira Liga")

    class Board(ScriptedClient):
        def get(self, path, params=None):
            self.calls.append((path, params or {}))
            row = _row(5002, ft=(2, 1), ht=(0, 1))
            row["fixture"]["date"] = kickoff.isoformat() + "+00:00"
            return [row]

    sync_live_matches(db_session, Board({}))
    db_session.refresh(match)
    assert match.status == "FINISHED" and (match.home_score, match.away_score) == (2, 1)
    assert (match.ht_home_score, match.ht_away_score) == (0, 1)


def test_a_result_set_by_hand_or_long_settled_is_left_alone(db_session):
    match = _finished_match(db_session, ft=(1, 1))
    by_hand = _second_half_pick(db_session, match, result="won", settled_at=utcnow(), leg_results=["unresolved"])
    old = _second_half_pick(db_session, match, result="unresolved", settled_at=utcnow() - dt.timedelta(days=30),
                            leg_results=["unresolved"])
    match.ht_home_score, match.ht_away_score = 0, 0  # 1-1 in the second half alone: still Under 2.5
    db_session.commit()
    assert settle_admin_pick(db_session, by_hand) is False and by_hand.result == "won"
    assert settle_admin_pick(db_session, old) is False and old.result == "unresolved"


def test_a_members_booked_code_waiting_on_a_half_time_score_is_looked_up_too(db_session, auth_headers):
    from app.db.models import User

    user = db_session.query(User).filter(User.email == "test-user@example.com").one()
    match = _finished_match(db_session, fixture_id=5003)
    db_session.add(BookingSlip(
        user_id=user.id, bookmaker="SportyBet", criteria={}, combined_odds=None, combined_probability=0.7,
        legs=[{"match_id": match.id, "market": "HT Result", "selection": "Home"}], expires_at=utcnow(),
        provider="direct", status="code_ready", result="unresolved", leg_results=["unresolved"], settled_at=utcnow(),
    ))
    db_session.commit()
    assert [m.id for m in matches_missing_halftime(db_session)] == [match.id]


def test_a_quiet_poll_with_nothing_in_play_still_fills_in_a_missing_half_time(db_session, monkeypatch):
    from app import app_settings
    from app.data.api_football_ingest import run_live_sync_from_settings

    match = _finished_match(db_session, fixture_id=5004, ft=(1, 1))
    pick = _second_half_pick(db_session, match)
    settle_admin_pick(db_session, pick)
    db_session.commit()
    app_settings.set_values(db_session, {"api_football_key": "k"})
    client = ScriptedClient({5004: _row(5004, ft=(1, 1), ht=(1, 0))})
    monkeypatch.setattr(api_football_ingest, "ApiFootballClient", lambda *a, **k: client)

    report = run_live_sync_from_settings(db_session)
    assert report.idle and report.halftimes_filled == 1
    assert client.calls == [("fixtures", {"ids": "5004"})]  # the live board isn't paid for
