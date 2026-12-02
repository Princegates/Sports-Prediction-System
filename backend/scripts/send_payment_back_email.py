#!/usr/bin/env python3
"""Emails members that online payment is working again -- a one-time broadcast, sent by
hand once a checkout can really be started (see app.payment_back_email for the safeguards).

Dry run by default: reports who would be emailed and shows the message, sends nothing.
Add --send to actually send. Re-running never emails anyone twice; a long list is sent
in batches (--limit per run).

    python scripts/send_payment_back_email.py                      # dry run, every active member
    python scripts/send_payment_back_email.py --audience tried     # dry run, only failed attempts
    python scripts/send_payment_back_email.py --audience tried --send
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse

from app import payment_back_email
from app.db.migrate import init_db
from app.db.session import SessionLocal, engine


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--audience", choices=payment_back_email.AUDIENCES, default="all")
    parser.add_argument("--limit", type=int, default=payment_back_email.DEFAULT_LIMIT, help="Most emails this run.")
    parser.add_argument("--send", action="store_true", help="Actually send. Without it, a dry run.")
    args = parser.parse_args()

    sys.stdout.reconfigure(line_buffering=True)
    init_db(engine)
    db = SessionLocal()
    try:
        result = payment_back_email.send(db, audience=args.audience, limit=args.limit, dry_run=not args.send)
        if result.refused:
            print(f"Nothing sent: {result.refused}")
            raise SystemExit(1)
        print(f"Subject: {result.subject}\n\n{result.body}")
        print(f"Audience '{result.audience}': {result.total} member(s) not yet emailed; this run covers {len(result.batch)}.")
        if not args.send:
            print("Dry run -- nothing sent. Would email:")
            for email in result.batch:
                print(f"    {email}")
            return
        print(f"Sent {result.sent}, failed {result.failed}. {result.remaining} still to go (run again for the next batch).")
        if result.failed and not result.sent:
            raise SystemExit(1)  # almost certainly a bad mail setting, not many bad addresses
    finally:
        db.close()


if __name__ == "__main__":
    main()
