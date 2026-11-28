#!/usr/bin/env python3
"""Fit how often each market's legs really land, and store it if it helps.

Reads graded history only -- the last prediction before each finished match,
scored against the result -- and spends no API requests. See
app/leg_calibration.py for what the correction is and the guards on it.

    python scripts/fit_leg_calibration.py            # report only, stores nothing
    python scripts/fit_leg_calibration.py --save     # store if it improves held-out legs
    python scripts/fit_leg_calibration.py --save --force   # store regardless (not recommended)

It fits on the older matches, scores on the most recent ones it never saw,
and stores the correction (refitted on everything) only when the recent legs'
log loss improves. Until something is stored, AI Generation is unchanged.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.betcode.selection import AI_PICKS_LEAGUES, DEFAULT_MARKETS
from app.db.session import SessionLocal
from app.leg_calibration import LegCalibration, graded_legs, mean_log_loss
from app.timeutil import utcnow


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--days", type=int, default=540, help="How much graded history to use (default 540)")
    parser.add_argument("--holdout", type=float, default=0.3, help="Most recent share of matches held out (default 0.3)")
    parser.add_argument("--all-leagues", action="store_true",
                        help="Fit on every league, not just AI Generation's own league pool")
    parser.add_argument("--save", action="store_true", help="Store it if it improves the held-out legs")
    parser.add_argument("--force", action="store_true", help="With --save, store even if it does not")
    args = parser.parse_args()

    leagues = None if args.all_leagues else AI_PICKS_LEAGUES
    with SessionLocal() as db:
        legs = graded_legs(db, since=utcnow() - dt.timedelta(days=args.days), leagues=leagues)
        if not legs:
            print("No graded predictions yet: nothing to fit.")
            return 1
        kickoffs = sorted({l.kickoff for l in legs})
        cut = kickoffs[int(len(kickoffs) * (1 - args.holdout))]
        train = [l for l in legs if l.kickoff < cut]
        test = [l for l in legs if l.kickoff >= cut]
        print(f"{len(legs)} graded legs (>= 50%) from {len(kickoffs)} kickoff times; "
              f"fitting on {len(train)} before {cut:%Y-%m-%d}, testing on {len(test)} after.")
        print(f"Leagues: {'all' if leagues is None else ', '.join(leagues)}")

        held = LegCalibration.fit(train)
        raw_ll, cal_ll = mean_log_loss(test), mean_log_loss(test, held)
        print(f"\nHeld-out log loss (lower is better): model as is {raw_ll:.4f}  ->  corrected {cal_ll:.4f}  "
              f"({'better' if cal_ll < raw_ll else 'NOT better'})")

        by_market = defaultdict(list)
        for l in test:
            by_market[l.market].append(l)
        print(f"\n  {'AI Generation market':22} {'n':>6} {'claimed':>8} {'landed':>7} {'corrected':>10}")
        for market in DEFAULT_MARKETS:
            ms = by_market.get(market)
            if not ms:
                continue
            claimed = sum(l.probability for l in ms) / len(ms)
            landed = sum(1 for l in ms if l.landed) / len(ms)
            corrected = sum(held.apply(l.market, l.probability) for l in ms) / len(ms)
            print(f"  {market:22} {len(ms):6d} {claimed * 100:7.1f}% {landed * 100:6.1f}% {corrected * 100:9.1f}%")

        if not args.save:
            print("\nReport only. Run with --save to store it if it validated.")
            return 0
        if cal_ll >= raw_ll and not args.force:
            print("\nNot stored: it did not improve the held-out legs.")
            return 0
        final = LegCalibration.fit(legs)
        final.validation = {"raw_log_loss": round(raw_ll, 5), "corrected_log_loss": round(cal_ll, 5),
                            "test_legs": len(test)}
        final.save(db)
        print(f"\nStored: {len(final.curves)} market curves from {final.legs} legs.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
