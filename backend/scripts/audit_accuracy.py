#!/usr/bin/env python3
"""Grade the site's real predictions against real results. Read-only.

Every prediction the site makes is kept, so for each finished match this takes
the *last prediction made before kickoff* -- exactly what members saw, with no
hindsight -- and scores it against the result. Nothing is retrained and nothing
is written; it only reads.

    python scripts/audit_accuracy.py                 # the last 365 days
    python scripts/audit_accuracy.py --days 120
    python scripts/audit_accuracy.py --csv /tmp/audit.csv   # also one row per match

What it reports, overall, by group (top five leagues / other domestic leagues /
European cups) and by league:

* **Match result (1X2):** accuracy of the top pick, log loss and RPS (lower is
  better for both), next to two baselines that need no model at all: the
  league's own historical home/draw/away rates, and a flat 1/3 each. A model
  that does not beat the league's base rates is adding nothing there.
* **Each component on its own** (Elo, Poisson, gradient boosting), from the
  breakdown stored with every prediction, so a weak part shows up by name.
* **The blend that would have scored best** on these matches, per group. It is
  fitted on the same matches it is scored on, so treat it as a direction to
  test, not a result.
* **The market**, where pre-kickoff bookmaker odds were captured: the honest
  ceiling for any football model. The site never uses odds to predict.
* **Calibration:** when the site says 60%, does it land 60% of the time? For the
  1X2 top pick, the headline pick members see, and each confidence band.
* **Goal markets:** Over 2.5 and both-teams-to-score against their base rates.

Output is team-free summary numbers. ``--csv`` adds team names per match.
"""


import argparse
import csv
import datetime as dt
import math
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import and_, case, func, select
from sqlalchemy.orm import aliased

from app.db.models import Match, MatchOdds, Prediction, Team
from app.db.session import SessionLocal
from app.odds import MarketPrice, fair_probabilities
from app.betcode.selection import DEFAULT_MARKETS, DEFAULT_MIN_PROBABILITY
from app.outcomes.grading import grade_outcome
from app.outcomes.registry import outcomes_from_prediction
from app.prediction_models.elo import EUROPEAN_COMPETITIONS
from app.timeutil import utcnow

TOP_FIVE = {
    "English Premier League", "Spanish La Liga", "Italian Serie A", "German Bundesliga", "French Ligue 1",
}
OUTCOMES = ("H", "D", "A")
ODDS_SELECTIONS = {"Home Win": "H", "Draw": "D", "Away Win": "A"}
EPS = 1e-12


def group_of(league: str) -> str:
    if league in EUROPEAN_COMPETITIONS:
        return "European cups"
    if league in TOP_FIVE:
        return "Top five leagues"
    return "Other domestic leagues"


def _norm(p: dict[str, float] | None) -> dict[str, float] | None:
    if not p:
        return None
    try:
        vals = {k: float(p[k]) for k in OUTCOMES}
    except (KeyError, TypeError, ValueError):
        return None
    total = sum(vals.values())
    if total <= 0:
        return None
    return {k: v / total for k, v in vals.items()}


def _hda(component: dict | None) -> dict[str, float] | None:
    """A stored breakdown entry: elo/poisson use home_win/draw/away_win,
    ml stores H/D/A directly."""

    if not isinstance(component, dict):
        return None
    if "home_win" in component:
        return _norm({"H": component.get("home_win"), "D": component.get("draw"), "A": component.get("away_win")})
    return _norm(component)


@dataclass
class Row:
    match_id: int
    league: str
    kickoff: dt.datetime
    home: str
    away: str
    outcome: str
    goals: int
    btts: bool
    final: dict[str, float]
    elo: dict[str, float] | None
    poisson: dict[str, float] | None
    ml: dict[str, float] | None
    over25: float | None
    btts_yes: float | None
    headline_market: str
    headline_selection: str
    headline_prob: float
    headline_hit: bool | None
    confidence: str
    lead_hours: float
    base: dict[str, float] = field(default_factory=dict)
    market: dict[str, float] | None = None
    # AI Generation's markets: (market, selection, probability, landed) for
    # every selection in them, graded against the result.
    ai_legs: list[tuple[str, str, float, bool]] = field(default_factory=list)


def log_loss(p: dict[str, float], outcome: str) -> float:
    return -math.log(max(p[outcome], EPS))


def rps(p: dict[str, float], outcome: str) -> float:
    o = {k: 1.0 if k == outcome else 0.0 for k in OUTCOMES}
    c1 = p["H"] - o["H"]
    c2 = (p["H"] + p["D"]) - (o["H"] + o["D"])
    return (c1 * c1 + c2 * c2) / 2


def binary_log_loss(p: float, happened: bool) -> float:
    p = min(max(p, EPS), 1 - EPS)
    return -math.log(p if happened else 1 - p)


def score(rows: list[Row], get) -> tuple[int, float, float, float] | None:
    """(n, accuracy, log loss, RPS) of the probabilities ``get(row)`` returns."""

    pairs = [(get(r), r.outcome) for r in rows]
    pairs = [(p, o) for p, o in pairs if p]
    if not pairs:
        return None
    n = len(pairs)
    acc = sum(1 for p, o in pairs if max(p, key=p.get) == o) / n
    return n, acc, sum(log_loss(p, o) for p, o in pairs) / n, sum(rps(p, o) for p, o in pairs) / n


def blend(r: Row, we: float, wp: float, wm: float) -> dict[str, float] | None:
    parts = [(r.elo, we), (r.poisson, wp), (r.ml, wm)]
    parts = [(p, w) for p, w in parts if p is not None and w > 0]
    total = sum(w for _, w in parts)
    if total <= 0:
        return None
    return {k: sum(p[k] * w for p, w in parts) / total for k in OUTCOMES}


def best_blend(rows: list[Row]) -> tuple[tuple[float, float, float], float] | None:
    usable = [r for r in rows if r.elo and r.poisson]
    if len(usable) < 50:
        return None
    best = None
    steps = [i / 20 for i in range(21)]
    has_ml = any(r.ml for r in usable)
    for we in steps:
        for wp in steps:
            wm = round(1 - we - wp, 4)
            if wm < -1e-9 or (not has_ml and wm > 1e-9):
                continue  # without a trained model, ML weight means nothing
            losses = [blend(r, we, wp, max(wm, 0.0)) for r in usable]
            if any(p is None for p in losses):
                continue
            ll = sum(log_loss(p, r.outcome) for p, r in zip(losses, usable)) / len(usable)
            if best is None or ll < best[1]:
                best = ((we, wp, max(wm, 0.0)), ll)
    return best


def fmt(s: tuple[int, float, float, float] | None) -> str:
    if s is None:
        return "      --"
    n, acc, ll, r = s
    return f"{acc * 100:5.1f}%  LL {ll:.4f}  RPS {r:.4f}"


def load(db, since: dt.datetime, until: dt.datetime) -> list[Row]:
    latest = (
        select(Prediction.match_id, func.max(Prediction.created_at).label("ts"))
        .join(Match, Match.id == Prediction.match_id)
        .where(
            Match.home_score.is_not(None), Match.away_score.is_not(None),
            Match.date >= since, Match.date < until, Prediction.created_at < Match.date,
        )
        .group_by(Prediction.match_id)
        .subquery()
    )
    home_t, away_t = aliased(Team), aliased(Team)
    result = db.execute(
        select(Prediction, Match, home_t.name, away_t.name)
        .join(latest, and_(Prediction.match_id == latest.c.match_id, Prediction.created_at == latest.c.ts))
        .join(Match, Match.id == Prediction.match_id)
        .join(home_t, home_t.id == Match.home_team_id)
        .join(away_t, away_t.id == Match.away_team_id)
    ).all()

    rows: list[Row] = []
    seen: set[int] = set()
    for pred, match, home_name, away_name in result:
        if match.id in seen:  # two predictions stamped the same instant
            continue
        seen.add(match.id)
        final = _norm({"H": pred.home_win, "D": pred.draw, "A": pred.away_win})
        if final is None:
            continue
        hs, as_ = match.home_score, match.away_score
        outcome = "H" if hs > as_ else ("A" if hs < as_ else "D")
        breakdown = pred.model_breakdown or {}
        over = (pred.over_probabilities or {}).get("2.5")
        try:
            hit = grade_outcome(
                pred.global_outcome_market, pred.global_outcome_selection,
                home_score=hs, away_score=as_, ht_home_score=match.ht_home_score, ht_away_score=match.ht_away_score,
            )
        except Exception:  # noqa: BLE001 -- an ungradable market is just skipped
            hit = None
        ai_legs = []
        try:
            for o in outcomes_from_prediction(pred):
                if o.market not in DEFAULT_MARKETS:
                    continue
                landed = grade_outcome(o.market, o.selection, home_score=hs, away_score=as_,
                                       ht_home_score=match.ht_home_score, ht_away_score=match.ht_away_score)
                if landed is not None:
                    ai_legs.append((o.market, o.selection, float(o.probability), bool(landed)))
        except Exception:  # noqa: BLE001 -- one unreadable prediction must not stop the audit
            ai_legs = []
        rows.append(Row(
            match_id=match.id, league=match.league, kickoff=match.date, home=home_name, away=away_name,
            outcome=outcome, goals=hs + as_, btts=hs > 0 and as_ > 0, final=final,
            elo=_hda(breakdown.get("elo")), poisson=_hda(breakdown.get("poisson")), ml=_hda(breakdown.get("ml")),
            over25=float(over) if over is not None else None,
            btts_yes=float(pred.btts_yes) if pred.btts_yes is not None else None,
            headline_market=pred.global_outcome_market, headline_selection=pred.global_outcome_selection,
            headline_prob=float(pred.global_outcome_probability or 0), headline_hit=hit,
            confidence=pred.confidence or "", lead_hours=(match.date - pred.created_at).total_seconds() / 3600,
            ai_legs=ai_legs,
        ))
    return rows


def attach_base_rates(db, rows: list[Row], since: dt.datetime) -> dict[str, tuple[float, float]]:
    """Each league's home/draw/away rates from matches *before* the window, so
    the baseline is as blind to the results as the model was. Also returns
    each league's prior Over 2.5 and BTTS rates."""

    result = db.execute(
        select(
            Match.league,
            func.count(),
            func.sum(case((Match.home_score > Match.away_score, 1), else_=0)),
            func.sum(case((Match.home_score == Match.away_score, 1), else_=0)),
            func.sum(case((Match.home_score + Match.away_score > 2, 1), else_=0)),
            func.sum(case((and_(Match.home_score > 0, Match.away_score > 0), 1), else_=0)),
        )
        .where(Match.home_score.is_not(None), Match.away_score.is_not(None), Match.date < since)
        .group_by(Match.league)
    ).all()
    rates: dict[str, dict[str, float]] = {}
    goal_rates: dict[str, tuple[float, float]] = {}
    pooled = [0, 0, 0, 0, 0]
    for league, n, h, d, o25, bt in result:
        n, h, d, o25, bt = int(n or 0), int(h or 0), int(d or 0), int(o25 or 0), int(bt or 0)
        pooled = [pooled[0] + n, pooled[1] + h, pooled[2] + d, pooled[3] + o25, pooled[4] + bt]
        if n >= 30:
            rates[league] = {"H": h / n, "D": d / n, "A": (n - h - d) / n}
            goal_rates[league] = (o25 / n, bt / n)
    if pooled[0]:
        n = pooled[0]
        default = {"H": pooled[1] / n, "D": pooled[2] / n, "A": (n - pooled[1] - pooled[2]) / n}
        default_goals = (pooled[3] / n, pooled[4] / n)
    else:
        default, default_goals = {"H": 0.45, "D": 0.26, "A": 0.29}, (0.5, 0.5)
    for r in rows:
        r.base = rates.get(r.league, default)
    return {r.league: goal_rates.get(r.league, default_goals) for r in rows}


def attach_market(db, rows: list[Row]) -> None:
    """Fair (margin-free) 1X2 probabilities from odds captured before kickoff:
    each bookmaker's latest pre-kickoff prices, averaged across bookmakers."""

    by_id = {r.match_id: r for r in rows}
    if not by_id:
        return
    ids = list(by_id)
    latest: dict[tuple[int, str], dict[str, tuple[dt.datetime, float]]] = defaultdict(dict)
    for chunk in range(0, len(ids), 500):
        for o in db.execute(
            select(MatchOdds).where(MatchOdds.match_id.in_(ids[chunk:chunk + 500]), MatchOdds.selection.in_(list(ODDS_SELECTIONS)))
        ).scalars():
            row = by_id[o.match_id]
            if o.captured_at >= row.kickoff or not o.decimal_odds or o.decimal_odds <= 1:
                continue
            key = (o.match_id, o.bookmaker)
            prev = latest[key].get(o.selection)
            if prev is None or o.captured_at > prev[0]:
                latest[key][o.selection] = (o.captured_at, o.decimal_odds)
    per_match: dict[int, list[dict[str, float]]] = defaultdict(list)
    for (match_id, _bookmaker), prices in latest.items():
        if len(prices) != 3:
            continue
        fair = fair_probabilities([MarketPrice(sel, odds) for sel, (_ts, odds) in prices.items()])
        per_match[match_id].append({ODDS_SELECTIONS[s]: p for s, p in fair.items()})
    for match_id, books in per_match.items():
        by_id[match_id].market = {k: sum(b[k] for b in books) / len(books) for k in OUTCOMES}


def calibration_table(pairs: list[tuple[float, bool]], edges=(0.0, 0.4, 0.5, 0.6, 0.7, 0.8, 1.01)) -> list[str]:
    lines = []
    for lo, hi in zip(edges, edges[1:]):
        inside = [(p, h) for p, h in pairs if lo <= p < hi]
        if not inside:
            continue
        said = sum(p for p, _ in inside) / len(inside)
        landed = sum(1 for _, h in inside if h) / len(inside)
        gap = landed - said
        flag = "  <-- overconfident" if gap < -0.05 and len(inside) >= 30 else ("  <-- underconfident" if gap > 0.05 and len(inside) >= 30 else "")
        lines.append(f"    said {lo * 100:3.0f}-{min(hi, 1) * 100:3.0f}%: n={len(inside):5d}  said {said * 100:5.1f}%  landed {landed * 100:5.1f}%{flag}")
    return lines


def section(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


def report_group(name: str, rows: list[Row]) -> None:
    print(f"\n-- {name}: {len(rows)} matches --")
    print(f"  Site's prediction   {fmt(score(rows, lambda r: r.final))}")
    print(f"  League base rates   {fmt(score(rows, lambda r: r.base))}   (no model: the league's usual H/D/A split)")
    print(f"  Flat 1/3 each       {fmt(score(rows, lambda r: {k: 1 / 3 for k in OUTCOMES}))}")
    print(f"  Elo alone           {fmt(score(rows, lambda r: r.elo))}")
    print(f"  Poisson alone       {fmt(score(rows, lambda r: r.poisson))}")
    ml = score(rows, lambda r: r.ml)
    print(f"  Gradient boosting   {fmt(ml)}" + ("" if ml else "   (no trained model for these leagues)"))
    with_market = [r for r in rows if r.market]
    if with_market:
        print(f"  Market (odds), n={len(with_market)}: {fmt(score(with_market, lambda r: r.market))}"
              f"   vs site on the same matches: {fmt(score(with_market, lambda r: r.final))}")
    best = best_blend(rows)
    if best:
        (we, wp, wm), ll = best
        print(f"  Best blend on these matches: Elo {we:.2f} / Poisson {wp:.2f} / ML {wm:.2f}  ->  LL {ll:.4f}  (fitted here: a lead, not proof)")
    draws_said = statistics.mean(r.final["D"] for r in rows) if rows else 0
    draws_seen = sum(1 for r in rows if r.outcome == "D") / len(rows) if rows else 0
    picked_draw = sum(1 for r in rows if max(r.final, key=r.final.get) == "D") / len(rows) if rows else 0
    print(f"  Draws: predicted {draws_said * 100:.1f}% on average, happened {draws_seen * 100:.1f}%, picked as top outcome {picked_draw * 100:.1f}% of the time")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--days", type=int, default=365, help="How far back to grade (default 365)")
    parser.add_argument("--min-matches", type=int, default=25, help="Smallest league to list on its own row")
    parser.add_argument("--csv", default=None, help="Also write one row per graded match here")
    args = parser.parse_args()

    until = utcnow()
    since = until - dt.timedelta(days=args.days)
    with SessionLocal() as db:
        rows = load(db, since, until)
        if not rows:
            print(f"No finished matches since {since:%Y-%m-%d} with a prediction made before kickoff.")
            return 1
        goal_rates = attach_base_rates(db, rows, since)
        attach_market(db, rows)

    leads = sorted(r.lead_hours for r in rows)
    section(f"ACCURACY AUDIT  {since:%Y-%m-%d} to {until:%Y-%m-%d}  ({len(rows)} finished matches, last pre-kickoff prediction each)")
    print(f"Prediction made a median {statistics.median(leads):.0f} hours before kickoff "
          f"(10% were more than {leads[int(len(leads) * 0.9)]:.0f} hours before).")
    print("Log loss (LL) and RPS: lower is better. Accuracy alone moves ~2 points by luck on a few hundred matches.")

    section("1. MATCH RESULT (1X2), OVERALL AND BY GROUP")
    report_group("All matches", rows)
    groups: dict[str, list[Row]] = defaultdict(list)
    for r in rows:
        groups[group_of(r.league)].append(r)
    for name in ("Top five leagues", "Other domestic leagues", "European cups"):
        if groups.get(name):
            report_group(name, groups[name])

    section("2. BY LEAGUE  (skill = how much better than the league's base rates; below 0 = worse than no model)")
    by_league: dict[str, list[Row]] = defaultdict(list)
    for r in rows:
        by_league[r.league].append(r)
    table = []
    for league, lr in by_league.items():
        if len(lr) < args.min_matches:
            continue
        s, b = score(lr, lambda r: r.final), score(lr, lambda r: r.base)
        e, p = score(lr, lambda r: r.elo), score(lr, lambda r: r.poisson)
        skill = 1 - s[2] / b[2] if b and b[2] else float("nan")
        table.append((skill, league, len(lr), s, b, e, p))
    print(f"  {'league':34} {'n':>5} {'acc':>6} {'LL':>7} {'base LL':>8} {'skill':>7} {'Elo LL':>7} {'Pois LL':>8}")
    for skill, league, n, s, b, e, p in sorted(table):
        flag = "  <-- worse than base rates" if skill < 0 else ""
        print(f"  {league[:34]:34} {n:5d} {s[1] * 100:5.1f}% {s[2]:7.4f} {b[2]:8.4f} {skill * 100:6.1f}% "
              f"{(e[2] if e else float('nan')):7.4f} {(p[2] if p else float('nan')):8.4f}{flag}")
    small = sum(len(lr) for lr in by_league.values() if len(lr) < args.min_matches)
    if small:
        print(f"  (+ {small} matches in leagues with fewer than {args.min_matches} graded matches, counted above but not listed)")

    section("3. CALIBRATION: WHEN THE SITE SAYS X%, DOES IT LAND X%?")
    print("  1X2 top pick:")
    for line in calibration_table([(max(r.final.values()), max(r.final, key=r.final.get) == r.outcome) for r in rows]):
        print(line)
    headline = [(r.headline_prob, r.headline_hit) for r in rows if r.headline_hit is not None]
    if headline:
        print(f"  Headline pick members see (any market), n={len(headline)}, hit {sum(1 for _, h in headline if h) / len(headline) * 100:.1f}%:")
        for line in calibration_table(headline, edges=(0.0, 0.5, 0.6, 0.7, 0.8, 0.9, 1.01)):
            print(line)
        markets: dict[str, list[bool]] = defaultdict(list)
        for r in rows:
            if r.headline_hit is not None:
                markets[r.headline_market].append(r.headline_hit)
        print("  Headline pick by market (most used first):")
        for market, hits in sorted(markets.items(), key=lambda kv: -len(kv[1]))[:8]:
            said = statistics.mean(r.headline_prob for r in rows if r.headline_market == market and r.headline_hit is not None)
            print(f"    {market[:40]:40} n={len(hits):5d}  said {said * 100:5.1f}%  landed {sum(hits) / len(hits) * 100:5.1f}%")
    print("  Confidence band (1X2 top pick):")
    for band in ("HIGH", "MEDIUM", "LOW"):
        br = [r for r in rows if r.confidence == band]
        if br:
            hit = sum(1 for r in br if max(r.final, key=r.final.get) == r.outcome) / len(br)
            print(f"    {band:6} n={len(br):5d}  top pick landed {hit * 100:5.1f}%")

    section("4. GOAL MARKETS")
    for label, get_p, happened, idx in (
        ("Over 2.5 goals", lambda r: r.over25, lambda r: r.goals > 2, 0),
        ("Both teams to score", lambda r: r.btts_yes, lambda r: r.btts, 1),
    ):
        gr = [r for r in rows if get_p(r) is not None]
        if not gr:
            continue
        model_ll = statistics.mean(binary_log_loss(get_p(r), happened(r)) for r in gr)
        base_ll = statistics.mean(binary_log_loss(goal_rates[r.league][idx], happened(r)) for r in gr)
        acc = sum(1 for r in gr if (get_p(r) >= 0.5) == happened(r)) / len(gr)
        flag = "  <-- worse than base rate" if model_ll > base_ll else ""
        print(f"  {label:20} n={len(gr):5d}  accuracy {acc * 100:5.1f}%  LL {model_ll:.4f}  base-rate LL {base_ll:.4f}{flag}")

    section("5. AI GENERATION: ARE ITS LEGS AS SAFE AS THEY CLAIM?")
    print(f"  Every selection in AI Generation's markets, by what the site claimed (floor is {DEFAULT_MIN_PROBABILITY:.0%}):")
    by_market: dict[str, list[tuple[float, bool]]] = defaultdict(list)
    for r in rows:
        for market, _sel, p, landed in r.ai_legs:
            if p >= DEFAULT_MIN_PROBABILITY:
                by_market[market].append((p, landed))
    print(f"    {'market':22} {'n':>6} {'claimed':>8} {'landed':>7} {'gap':>6}")
    for market in DEFAULT_MARKETS:
        legs = by_market.get(market)
        if not legs:
            continue
        said = statistics.mean(p for p, _ in legs)
        landed = sum(1 for _, h in legs if h) / len(legs)
        flag = "  <-- overconfident" if landed - said < -0.03 and len(legs) >= 40 else ""
        print(f"    {market:22} {len(legs):6d} {said * 100:7.1f}% {landed * 100:6.1f}% {(landed - said) * 100:+5.1f}{flag}")
    # What AI Generation actually does: the single safest qualifying leg per match.
    top = []
    for r in rows:
        qualifying = [(p, landed, m) for m, _s, p, landed in r.ai_legs if p >= DEFAULT_MIN_PROBABILITY]
        if qualifying:
            top.append(max(qualifying))
    if top:
        print(f"  Safest qualifying leg per match (what AI Generation picks first), n={len(top)}: "
              f"claimed {statistics.mean(p for p, _, _ in top) * 100:.1f}%, landed {sum(1 for _, h, _ in top if h) / len(top) * 100:.1f}%")
        for line in calibration_table([(p, h) for p, h, _ in top], edges=(0.65, 0.7, 0.75, 0.8, 0.85, 0.9, 1.01)):
            print(line)
        a_slip = statistics.mean(p for p, _, _ in top) ** 5
        print(f"  A 5-leg slip of such legs claims about {a_slip * 100:.0f}% to land; at the landed rate it is about "
              f"{(sum(1 for _, h, _ in top if h) / len(top)) ** 5 * 100:.0f}%.")

    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["match_id", "league", "kickoff", "home", "away", "result", "p_home", "p_draw", "p_away",
                        "elo_h", "elo_d", "elo_a", "pois_h", "pois_d", "pois_a", "ml_h", "ml_d", "ml_a",
                        "market_h", "market_d", "market_a", "over25", "goals", "btts_yes", "btts",
                        "headline_market", "headline_selection", "headline_prob", "headline_hit", "confidence", "lead_hours"])
            for r in rows:
                def trio(p):
                    return [f"{p[k]:.4f}" for k in OUTCOMES] if p else ["", "", ""]
                w.writerow([r.match_id, r.league, r.kickoff.isoformat(), r.home, r.away, r.outcome, *trio(r.final),
                            *trio(r.elo), *trio(r.poisson), *trio(r.ml), *trio(r.market),
                            r.over25 if r.over25 is not None else "", r.goals, r.btts_yes if r.btts_yes is not None else "",
                            int(r.btts), r.headline_market, r.headline_selection, f"{r.headline_prob:.4f}",
                            "" if r.headline_hit is None else int(r.headline_hit), r.confidence, f"{r.lead_hours:.1f}"])
        print(f"\nWrote {len(rows)} rows to {args.csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
