#!/usr/bin/env python3
"""Scores the slip assistant on realistic messages (app/assistant/slip_eval_cases.py) with the REAL model.

Sends each message through exactly the path a member's request takes -- the admin-chosen provider (Gemini
and/or Claude), the real prompt, the real checking -- and says whether it was read correctly. Use it to see how
smart the assistant really is, and to compare a prompt or model change before you ship it.

It makes one model call per message (about 40), counted against the usage tables like a member's would be, so run
it on purpose, not in a loop. The per-member daily limits are skipped for this run (about 40 calls would exceed
them); the site-wide ceiling still applies. Needs the same settings the live site has (a provider configured), so run it on the
server or with DATABASE_URL pointing at the real database.

    python scripts/eval_slip_assistant.py                 # every case
    python scripts/eval_slip_assistant.py --only teams    # cases whose text or note contains "teams"
    python scripts/eval_slip_assistant.py --verbose       # show what came back for every case
    python scripts/eval_slip_assistant.py --min-pass 0.85 # exit 1 below this score (for CI or a gate)
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse

from sqlalchemy import select

from app.assistant import slip_eval, slip_request
from app.betcode import slip_builder
from app.assistant.slip_eval_cases import CASES
from app.db.migrate import init_db
from app.db.models import User
from app.db.session import SessionLocal, engine
from app.timeutil import utcnow


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", help="Only cases whose message or note contains this text.")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--min-pass", type=float, default=0.0, help="Exit 1 if the score is below this (0-1).")
    args = parser.parse_args()
    sys.stdout.reconfigure(line_buffering=True)

    init_db(engine)
    db = SessionLocal()
    try:
        if not slip_request.is_available(db):
            print("No AI provider is set up for the slip assistant (Settings -> AI assistant) -- nothing to score.")
            raise SystemExit(1)
        admin = db.execute(select(User).where(User.role == "superadmin").order_by(User.id)).scalars().first()
        if admin is None:
            print("No superadmin account to run the calls as.")
            raise SystemExit(1)

        cases = [c for c in CASES if not args.only or args.only.lower() in (c.text + " " + c.note).lower()]
        today = utcnow().date()
        results = []
        slips = {"kept": 0, "broke": 0, "empty": 0}
        for i, case in enumerate(cases, 1):
            why: list[str] = []
            got = slip_request.understand(
                db, case.text, user_id=admin.id, errors=why, current=case.current, enforce_limits=False
            )
            outcome = slip_eval.check(case, got, db, today)
            results.append(outcome)
            mark = {"pass": "PASS", "fail": "FAIL", "skip": "skip"}[outcome.status]
            print(f"[{i:>2}/{len(cases)}] {mark}  {case.text[:70]!r}" + (f"  ({case.note})" if case.note else ""))
            if outcome.status == "fail" or args.verbose:
                for problem in outcome.problems:
                    print(f"          - {problem}")
                if got is not None and (args.verbose or outcome.status == "fail"):
                    print(f"          got: intent={got.intent} {got.criteria} reply={got.reply!r}")
                if got is None:
                    print(f"          the model gave nothing usable: {' | '.join(why) or 'unknown'}")
            # Then build the slip those settings produce, exactly as the page would, and check it keeps to them.
            if got is not None and got.intent in ("build", "refine") and not got.add_games:
                pick = slip_builder.build(db, got.criteria)
                broken = slip_eval.check_slip(got.criteria, pick)
                if not pick.legs:
                    slips["empty"] += 1
                    print("          slip: none (no games fit these settings right now)")
                elif broken:
                    slips["broke"] += 1
                    print(f"          slip: {len(pick.legs)} games, BREAKS the request:")
                    for problem in broken:
                        print(f"            - {problem}")
                else:
                    slips["kept"] += 1
                    if args.verbose:
                        odds = f", {pick.combined_odds:.2f} odds" if pick.combined_odds else ""
                        print(f"          slip: {len(pick.legs)} games{odds}, keeps to the request")

        scored = [r for r in results if r.status != "skip"]
        passed = sum(1 for r in scored if r.status == "pass")
        score = passed / len(scored) if scored else 0.0
        print(f"\nRead correctly: {passed} of {len(scored)} ({score:.0%}); {len(results) - len(scored)} skipped "
              "(a team or league the database doesn't have).")
        built = slips["kept"] + slips["broke"]
        print(f"Slips built from those settings: {built}; keep to the request: {slips['kept']} of {built}"
              + (f" ({slips['kept'] / built:.0%})" if built else "")
              + f"; {slips['empty']} empty (no games fit right now).")
        if score < args.min_pass or slips["broke"]:
            raise SystemExit(1)
    finally:
        db.close()


if __name__ == "__main__":
    main()
