"""Scores one slip-assistant reply against a case from slip_eval_cases (see that module for what the
``expect`` keys mean). Used by scripts/eval_slip_assistant.py and the tests."""

from __future__ import annotations

import datetime as dt
import math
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
    if "value" in e and bool(c.get("prefer_value")) != e["value"]:
        problems.append(f"value {bool(c.get('prefer_value'))}, expected {e['value']}")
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


# --- checking the slip that the settings actually build ------------------------------------------------------------

def check_slip(settings: dict, pick) -> list[str]:
    """Every way the built slip breaks what the settings asked for (empty when it keeps to all of it). An empty slip
    isn't judged here -- that's the data (no games fit), not the builder; callers count it separately. A price that
    can't be reached only passes when the slip says so in a warning (an honest miss, not a silent one)."""

    from app.betcode.selection import (
        MAX_KIND_SHARE, ODDS_BAND_ABOVE, ODDS_BAND_BELOW, _bet_group,
    )
    from app.betcode.slip_builder import DEFAULT_LEGS, is_priced

    legs = list(pick.legs)
    if not legs:
        return []
    problems: list[str] = []
    priced = is_priced(settings)
    count = settings.get("max_legs")
    if priced and count and settings.get("target_odds") and len(legs) != count and not pick.warnings:
        problems.append(f"{len(legs)} games, asked for exactly {count}, with no warning")
    limit = count if count else (30 if priced else DEFAULT_LEGS)
    if len(legs) > limit:
        problems.append(f"{len(legs)} games, more than the {limit} allowed")
    floor = settings.get("min_probability")
    if floor is not None:
        weak = [l for l in legs if l.model_probability < floor - 1e-6]
        if weak:
            problems.append(f"{len(weak)} game(s) below the {floor:.0%} floor")
    if len({l.match_id for l in legs}) != len(legs):
        problems.append("two legs from the same match")
    if settings.get("leagues"):
        outside = {l.league for l in legs} - set(settings["leagues"])
        if outside:
            problems.append(f"games from leagues not asked for: {sorted(outside)}")
    if settings.get("teams"):
        wanted = set(settings["teams"])
        stray = [l for l in legs if l.home_team not in wanted and l.away_team not in wanted]
        if stray:
            problems.append(f"{len(stray)} game(s) without any of the teams asked for")
    if settings.get("markets"):
        stray_m = {l.market for l in legs} - set(settings["markets"])
        if stray_m:
            problems.append(f"bet types not asked for: {sorted(stray_m)}")
    for a in settings.get("avoid") or []:
        market, selection = a.get("market"), a.get("selection")
        if any(l.market == market and (selection is None or l.selection == selection) for l in legs):
            problems.append(f"uses {market}{': ' + selection if selection else ''}, which was to be left out")
    for key, test in (("date_from", lambda d, v: d >= v), ("date_to", lambda d, v: d <= v)):
        value = settings.get(key)
        if value:
            day = dt.date.fromisoformat(str(value)[:10])
            if any(not test(l.kickoff.date(), day) for l in legs):
                problems.append(f"games outside the dates asked for ({key} {day})")
    if settings.get("target_odds"):
        target = float(settings["target_odds"])
        odds = pick.combined_odds or 0
        if not target * ODDS_BAND_BELOW <= odds <= target * ODDS_BAND_ABOVE and not pick.warnings:
            problems.append(f"{odds:.2f} odds for a {target:g} target, with no warning")
    if not settings.get("markets") and len(legs) >= 2:
        kinds = [_bet_group(l.market) for l in legs]
        if len(set(kinds)) >= 2:
            top = max(kinds.count(k) for k in set(kinds))
            if priced and top > max(1, math.ceil(len(legs) * MAX_KIND_SHARE)):
                problems.append(f"one kind of bet is {top} of {len(legs)} games")
            # Each game a different kind while kinds last; after that, repeats must be spread evenly.
            if not priced and settings.get("style") != "accumulator" and top > math.ceil(len(legs) / len(set(kinds))):
                problems.append(f"one kind of bet is used {top} times while others are used less (uneven repeats)")
    return problems
