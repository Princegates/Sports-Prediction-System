"""The slip-assistant scoring set is itself tested: every case's ideal reply must pass its own expectations
after going through the same checking real replies get -- so a case can never be wrong, and the checker
actually catches wrong answers."""

from __future__ import annotations

import datetime as dt

import pytest

from app.assistant import slip_eval, slip_request
from app.assistant.slip_eval_cases import CASES, L1, LL, PL, BL, SA, Case
from app.db.models import Match, Prediction, Team
from app.timeutil import utcnow

TODAY = utcnow().date()


@pytest.fixture()
def world(db_session):
    """Every league and team the cases name, each with a game coming up."""
    teams = {}
    for name, league, aliases in (
        ("Arsenal", PL, ["Gunners"]), ("Chelsea", PL, []), ("Manchester City", PL, ["Man City"]),
        ("Manchester United", PL, ["Man United", "Man Utd"]), ("Newcastle United", PL, []),
        ("Barcelona", LL, ["Barca"]), ("Real Madrid", LL, []), ("Paris Saint-Germain", L1, ["PSG"]),
        ("Bayern Munich", BL, []), ("Juventus", SA, []),
    ):
        t = Team(name=name, league=league, aliases=aliases)
        db_session.add(t)
        teams[name] = t
    db_session.commit()
    names = list(teams)
    for i in range(0, len(names), 2):
        a, b = teams[names[i]], teams[names[i + 1]]
        m = Match(league=a.league, season="2025-26", date=utcnow() + dt.timedelta(days=2),
                  home_team_id=a.id, away_team_id=b.id, status="SCHEDULED")
        db_session.add(m)
    db_session.commit()
    return teams


def test_every_case_has_unique_text_and_an_ideal_that_passes_its_own_expectations(db_session, world):
    assert len({c.text for c in CASES}) == len(CASES)
    failures = []
    for case in CASES:
        got = slip_request.sanitise(case.ideal(TODAY), db_session, TODAY, case.current)
        outcome = slip_eval.check(case, got, db_session, TODAY)
        if outcome.status != "pass":
            failures.append((case.text, outcome.status, outcome.problems))
    assert failures == []


def test_the_set_covers_the_kinds_of_message_that_matter():
    intents = {c.expect.get("intent") for c in CASES}
    assert {"build", "refine", "again", "question", "other"} <= intents
    notes = " ".join(c.note for c in CASES).lower()
    for needle in ("pidgin", "french", "spanish", "portuguese", "injection", "ambiguous"):
        assert needle in notes
    assert len(CASES) >= 35


def test_the_checker_catches_a_wrong_reading(db_session, world):
    case = next(c for c in CASES if c.text == "give me 5 safe games for tomorrow")
    wrong = slip_request.sanitise({"intent": "build", "max_legs": 9, "min_probability": 0.6}, db_session, TODAY)
    outcome = slip_eval.check(case, wrong, db_session, TODAY)
    assert outcome.status == "fail"
    joined = " ".join(outcome.problems)
    assert "max_legs 9" in joined and "chance floor" in joined and "tomorrow" in joined


def test_no_reply_at_all_is_a_failure_and_unknown_teams_are_skipped_not_failed(db_session):
    case = next(c for c in CASES if c.text == "just man city matches")
    assert slip_eval.check(case, None, db_session, TODAY).status == "skip"   # this database has no Manchester City
    plain = next(c for c in CASES if c.text == "10 games")
    assert slip_eval.check(plain, None, db_session, TODAY).status == "fail"


def test_a_team_stored_as_arsenal_fc_still_satisfies_an_expectation_of_arsenal(db_session):
    """Production names are often "Arsenal FC"; the scorer compares the way the assistant matches (normalised)."""

    a = Team(name="Arsenal FC", league=PL, aliases=[])
    c = Team(name="Chelsea FC", league=PL, aliases=[])
    db_session.add_all([a, c])
    db_session.commit()
    db_session.add(Match(league=PL, season="2025-26", date=utcnow() + dt.timedelta(days=2),
                         home_team_id=a.id, away_team_id=c.id, status="SCHEDULED"))
    db_session.commit()
    case = next(x for x in CASES if x.text.startswith("arsenal and chelsea games"))
    got = slip_request.sanitise(case.ideal(TODAY), db_session, TODAY)
    assert got.criteria["teams"] == ["Arsenal FC", "Chelsea FC"]
    outcome = slip_eval.check(case, got, db_session, TODAY)
    assert outcome.status == "pass", outcome.problems
