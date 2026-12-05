"""scripts/generate_random_picks.py publishes COUNT randomly-drawn slips per
cadence (daily/weekly) onto the same admin_picks table a human admin curates
by hand and scripts/generate_weekly_picks.py's three risk tiers already use --
distinguished only by AdminPick.source, so re-running one cadence replaces
its own rows instead of piling up duplicates, and never touches a row an
admin (or the other cadence) created.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import sys
from pathlib import Path

import pytest

from app.timeutil import utcnow
from app.db.models import AdminPick, Match, Team
from tests.test_select_band_legs import _prediction as band_prediction

BASE = utcnow() + dt.timedelta(hours=6)


@pytest.fixture()
def script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "generate_random_picks.py"
    spec = importlib.util.spec_from_file_location("generate_random_picks_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module



def _favorite_matches(db_session, count: int = 20) -> list[Match]:
    """count matches, each a 75%-favored (well above the script's 60% bar)
    home win -- no MatchOdds needed, since the random-pick engine books
    unpriced (see select_random_legs / resolve_legs_unpriced)."""

    matches = []
    for i in range(count):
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
        # Real predictions open up the whole catalog, so a slip can use many kinds of bet, none more than twice.
        db_session.add(band_prediction(match.id, 0.75, 0.15, 0.10, full_catalog=True))
        matches.append(match)
    db_session.commit()
    return matches


def test_generates_count_slips_for_each_requested_cadence(db_session, script):
    _favorite_matches(db_session)

    sys.argv = ["generate_random_picks.py", "--which", "both"]
    script.main()

    db_session.expire_all()
    picks = {p.source: p for p in db_session.query(AdminPick).all()}
    expected_sources = {
        "system_random_daily_1", "system_random_daily_2",
        "system_random_weekly_1", "system_random_weekly_2",
    }
    assert set(picks) == expected_sources
    for pick in picks.values():
        assert 10 <= len(pick.legs) <= 15
        assert pick.priced is False
        assert pick.booking_code is None
    # "#n" suffix once COUNT > 1 -- see random_picks.py's own COUNT == 1
    # special case (no suffix), which doesn't apply here.
    assert picks["system_random_daily_1"].label == "Random Daily Pick #1"
    assert picks["system_random_daily_2"].label == "Random Daily Pick #2"
    assert picks["system_random_weekly_1"].label == "Random Weekly Pick #1"
    assert picks["system_random_weekly_2"].label == "Random Weekly Pick #2"


def test_which_daily_only_touches_daily_rows(db_session, script):
    _favorite_matches(db_session)

    sys.argv = ["generate_random_picks.py", "--which", "daily"]
    script.main()

    db_session.expire_all()
    sources = {p.source for p in db_session.query(AdminPick).all()}
    assert sources == {"system_random_daily_1", "system_random_daily_2"}


def test_rerun_replaces_the_same_rows_rather_than_duplicating(db_session, script):
    _favorite_matches(db_session)
    sys.argv = ["generate_random_picks.py", "--which", "daily"]

    script.main()
    db_session.expire_all()
    first_ids = {p.source: p.id for p in db_session.query(AdminPick).all()}

    script.main()
    db_session.expire_all()
    rows = db_session.query(AdminPick).all()
    assert len(rows) == 2
    for row in rows:
        assert row.id == first_ids[row.source]


def test_regeneration_removes_stale_rows_left_by_a_previous_higher_count(db_session, script):
    """COUNT used to be 5 -- a deployment that generated under that count
    left system_random_daily_3..5 behind. A later run (COUNT == 2 now)
    should clean those up rather than leaving them forever rendered."""

    _favorite_matches(db_session)
    for n in (3, 4, 5):
        db_session.add(AdminPick(
            source=f"system_random_daily_{n}", legs=[], priced=False, label=f"Random Daily Pick #{n}",
            expires_at=utcnow() + dt.timedelta(days=2),
        ))
    db_session.commit()

    sys.argv = ["generate_random_picks.py", "--which", "daily"]
    script.main()

    db_session.expire_all()
    sources = {p.source for p in db_session.query(AdminPick).all()}
    assert sources == {"system_random_daily_1", "system_random_daily_2"}


def test_regeneration_clears_a_stale_booking_code(db_session, script):
    _favorite_matches(db_session)
    sys.argv = ["generate_random_picks.py", "--which", "daily"]

    script.main()
    db_session.expire_all()
    pick = db_session.query(AdminPick).filter(AdminPick.source == "system_random_daily_1").one()
    pick.booking_code = "STALE123"
    pick.booking_code_bookmaker = "SportyBet"
    db_session.commit()

    script.main()
    db_session.expire_all()
    pick = db_session.query(AdminPick).filter(AdminPick.source == "system_random_daily_1").one()
    assert pick.booking_code is None
    assert pick.booking_code_bookmaker is None


def test_admin_authored_and_other_cadence_picks_are_never_touched(db_session, script):
    matches = _favorite_matches(db_session)
    admin_pick = AdminPick(
        legs=[{"match_id": matches[0].id, "market": "Match Result", "selection": "Home Win"}],
        priced=True, label="Hand-picked banker", source=None,
        expires_at=matches[0].date + dt.timedelta(days=2),
    )
    weekly_pick = AdminPick(
        source="system_random_weekly_1", legs=[], priced=False, label="Last week's draw #1",
        expires_at=utcnow() + dt.timedelta(days=5),
    )
    db_session.add_all([admin_pick, weekly_pick])
    db_session.commit()
    db_session.refresh(admin_pick)
    db_session.refresh(weekly_pick)

    sys.argv = ["generate_random_picks.py", "--which", "daily"]
    script.main()

    db_session.expire_all()
    untouched_admin = db_session.get(AdminPick, admin_pick.id)
    assert untouched_admin is not None
    assert untouched_admin.label == "Hand-picked banker"

    untouched_weekly = db_session.get(AdminPick, weekly_pick.id)
    assert untouched_weekly is not None
    assert untouched_weekly.label == "Last week's draw #1"


def test_too_few_qualifying_matches_leaves_previous_rows_alone(db_session, script):
    _favorite_matches(db_session, count=2)  # below the "at least 3 legs" floor the script writes

    stale = AdminPick(
        source="system_random_daily_1", legs=[], priced=False, label="Yesterday's draw #1",
        expires_at=utcnow() + dt.timedelta(days=2),
    )
    db_session.add(stale)
    db_session.commit()
    db_session.refresh(stale)

    sys.argv = ["generate_random_picks.py", "--which", "daily"]
    script.main()

    db_session.expire_all()
    still_there = db_session.get(AdminPick, stale.id)
    assert still_there is not None
    assert still_there.label == "Yesterday's draw #1"


def test_dry_run_writes_nothing(db_session, script, capsys):
    _favorite_matches(db_session)

    sys.argv = ["generate_random_picks.py", "--which", "both", "--dry-run"]
    script.main()

    assert db_session.query(AdminPick).count() == 0
    assert "Dry run -- nothing written" in capsys.readouterr().out


def test_no_kind_of_bet_appears_more_than_twice_in_a_slip(db_session, script):
    from collections import Counter

    from app.betcode.selection import _bet_group

    _favorite_matches(db_session)
    sys.argv = ["generate_random_picks.py", "--which", "both"]
    script.main()

    db_session.expire_all()
    picks = db_session.query(AdminPick).all()
    assert picks
    for pick in picks:
        kinds = Counter(_bet_group(leg["market"]) for leg in pick.legs)
        assert max(kinds.values()) <= 2, (pick.source, kinds)
        assert len(kinds) >= 5, (pick.source, kinds)
