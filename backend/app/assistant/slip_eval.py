"""Scores one slip-assistant reply against a case from slip_eval_cases (see that module for what the
``expect`` keys mean). Used by scripts/eval_slip_assistant.py and the tests."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.assistant import slip_request
from app.assistant.slip_eval_cases import Case, _next


@dataclass
class Outcome:
    status: str                      # "pass" | "fail" | "skip"
    problems: list[str] = field(default_factory=list)


def _known(case: Case, db: Session, today: dt.date) -> list[str]:
    """What the case expects that the database doesn't have (so it can't be scored)."""

    missing: list[str] = []
    leagues = set(slip_request.league_names(db))
    index, _ = slip_request._team_index(db, today)    # keyed on the normalised name ("Arsenal FC" -> "arsenal")
    for lg in case.expect.get("leagues", []):
        if lg not in leagues:
            missing.append(lg)
    for tm in case.expect.get("teams", []):
        if slip_request._norm_team(tm) not in index:
            missing.append(tm)
    return missing


def _dates_problem(want: str, c: dict, today: dt.date) -> str | None:
    start, end = c.get("date_from"), c.get("date_to")
    span = None
    if start and end:
        span = (dt.date.fromisoformat(end) - dt.date.fromisoformat(start)).days + 1
    if want == "none":
        return None if not (start or end or c.get("days_ahead")) else "expected no dates"
    if want == "today":
        return None if start == end == today.isoformat() else f"expected today, got {start}..{end}"
    if want == "tomorrow":
        d = (today + dt.timedelta(days=1)).isoformat()
        return None if start == end == d else f"expected tomorrow, got {start}..{end}"
    if want == "saturday":
        d = _next(today, 5).isoformat()
        return None if start == end == d else f"expected Saturday {d}, got {start}..{end}"
    if want == "weekend":
        sat = _next(today, 5)
        begins = {sat.isoformat(), today.isoformat()} if today.weekday() >= 5 else {sat.isoformat()}
        return None if start in begins and span in (1, 2) else f"expected the weekend, got {start}..{end}"
    if want == "week":
        ok = (c.get("days_ahead") is not None and 5 <= c["days_ahead"] <= 8) or (span is not None and 5 <= span <= 8)
        return None if ok else f"expected about a week, got {start}..{end} / days_ahead {c.get('days_ahead')}"
    if want.startswith("days:"):
        n = int(want.split(":")[1])
        ok = c.get("days_ahead") == n or span == n
        return None if ok else f"expected {n} days, got {start}..{end} / days_ahead {c.get('days_ahead')}"
    return f"unknown dates expectation {want!r}"


def check(case: Case, got: slip_request.SlipRequest | None, db: Session, today: dt.date) -> Outcome:
    missing = _known(case, db, today)
    if missing:
        return Outcome("skip", [f"database has no {', '.join(missing)}"])
    if got is None:
        return Outcome("fail", ["no usable reply from the model"])

    e, c, problems = case.expect, got.criteria, []
    if "intent" in e and got.intent != e["intent"]:
        problems.append(f"intent {got.intent!r}, expected {e['intent']!r}")
    if e.get("reply") and not (got.reply or "").strip():
        problems.append("expected a reply to show the member")
    if "legs" in e and c.get("max_legs") != e["legs"]:
        problems.append(f"max_legs {c.get('max_legs')}, expected {e['legs']}")
    if "legs_min" in e and (c.get("max_legs") or 0) < e["legs_min"]:
        problems.append(f"max_legs {c.get('max_legs')}, expected at least {e['legs_min']}")
    if "legs_max" in e and (c.get("max_legs") or 99) > e["legs_max"]:
        problems.append(f"max_legs {c.get('max_legs')}, expected at most {e['legs_max']}")
    floor = c.get("min_probability")
    if "floor_min" in e and (floor is None or floor < e["floor_min"]):
        problems.append(f"chance floor {floor}, expected at least {e['floor_min']}")
    if "floor_max" in e and (floor is None or floor > e["floor_max"]):
        problems.append(f"chance floor {floor}, expected at most {e['floor_max']}")
    for market, selection in e.get("avoid", []):
        if {"market": market, "selection": selection} not in c.get("avoid", []):
            problems.append(f"not avoiding {market}: {selection}")
    if "add" in e and got.add_games != e["add"]:
        problems.append(f"add_games {got.add_games}, expected {e['add']}")
    if "odds" in e and c.get("target_odds") != e["odds"]:
        problems.append(f"target_odds {c.get('target_odds')}, expected {e['odds']}")
    if "style" in e and c.get("style") != e["style"]:
        problems.append(f"style {c.get('style')!r}, expected {e['style']!r}")
    for lg in e.get("leagues", []):
        if lg not in c.get("leagues", []):
            problems.append(f"missing league {lg}")
    got_teams = {slip_request._norm_team(t) for t in c.get("teams", [])}
    for tm in e.get("teams", []):
        if slip_request._norm_team(tm) not in got_teams:
            problems.append(f"missing team {tm}")
    for m in e.get("markets", []):
        if not any(m.lower() in x.lower() for x in c.get("markets", [])):
            problems.append(f"no market like {m!r}")
    for key, label in (("no_teams", "teams"), ("no_leagues", "leagues"), ("no_markets", "markets")):
        if e.get(key) and c.get(label):
            problems.append(f"expected no {label}, got {c.get(label)}")
    if "dates" in e:
        problem = _dates_problem(e["dates"], c, today)
        if problem:
            problems.append(problem)
    if e.get("ignored") and not any(n.startswith("Can't do") for n in got.notes):
        problems.append("expected a note that something can't be done")
    return Outcome("fail" if problems else "pass", problems)
