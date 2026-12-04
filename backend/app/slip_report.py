"""How the slip assistant is doing, from what members actually do -- for the super admin.

Everything comes from rows the site already keeps (the Activity Log and booking-code slips), and nothing here
reads what anyone typed (the log never stores it):

* **Reading:** how many requests, how many were understood, which provider read them and how fast.
* **Satisfaction signals:** of the slips built from a request, how often the member changed it straight away
  ("make it safer", "different games" -- a refine or "again" within ten minutes, a sign the first slip missed),
  and how often they went on to make a booking code within half an hour (a sign it was right).
* **Results:** settled booking-code slips by length -- how often they won against how often our numbers said they
  would. If slips of a length win far less often than predicted, the chances are too generous there.
"""

from __future__ import annotations

import bisect
import datetime as dt
import statistics
from collections import Counter, defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import AuditLog, BookingSlip
from app.timeutil import utcnow

CHANGED_WITHIN = dt.timedelta(minutes=10)
BOOKED_WITHIN = dt.timedelta(minutes=30)
LENGTH_BUCKETS = ((1, 3), (4, 6), (7, 10), (11, 15), (16, 30))


def report(db: Session, days: int = 30, now: dt.datetime | None = None) -> dict:
    now = now or utcnow()
    since = now - dt.timedelta(days=days)
    rows = db.execute(
        select(AuditLog.actor_user_id, AuditLog.created_at, AuditLog.detail)
        .where(AuditLog.action == "slip_assistant.request", AuditLog.created_at >= since)
        .order_by(AuditLog.created_at.asc())
    ).all()

    total = len(rows)
    understood = 0
    intents: Counter[str] = Counter()
    providers: Counter[str] = Counter()
    times: dict[str, list[int]] = defaultdict(list)
    by_user: dict[int, list[tuple[dt.datetime, str]]] = defaultdict(list)
    for user_id, created_at, detail in rows:
        detail = detail or {}
        if detail.get("understood"):
            understood += 1
        intent = detail.get("intent") or "not understood"
        intents[intent] += 1
        provider = detail.get("provider")
        if provider:
            providers[provider] += 1
            if isinstance(detail.get("ms"), int) and provider != "cache":
                times[provider].append(detail["ms"])
        if user_id is not None:
            by_user[user_id].append((created_at, intent))

    # Booking codes by member, in time order, to find one made soon after a build.
    booked: dict[int, list[dt.datetime]] = defaultdict(list)
    for user_id, created_at in db.execute(
        select(BookingSlip.user_id, BookingSlip.created_at).where(BookingSlip.created_at >= since)
    ).all():
        booked[user_id].append(created_at)
    for stamps in booked.values():
        stamps.sort()

    builds = changed = codes = 0
    for user_id, events in by_user.items():
        stamps = booked.get(user_id, [])
        for i, (at, intent) in enumerate(events):
            if intent not in ("build", "refine"):
                continue
            builds += 1
            follow = next((e for e in events[i + 1:] if e[0] - at <= CHANGED_WITHIN), None)
            if follow is not None and follow[1] in ("refine", "again"):
                changed += 1
            j = bisect.bisect_left(stamps, at)
            if j < len(stamps) and stamps[j] - at <= BOOKED_WITHIN:
                codes += 1

    settled = db.execute(
        select(BookingSlip.legs, BookingSlip.result, BookingSlip.combined_probability)
        .where(BookingSlip.settled_at >= since, BookingSlip.result.in_(("won", "lost")))
    ).all()
    lengths = []
    for low, high in LENGTH_BUCKETS:
        inside = [(r, p) for legs, r, p in settled if low <= len(legs or []) <= high]
        if not inside:
            continue
        won = sum(1 for r, _ in inside if r == "won")
        lengths.append({
            "games": f"{low}-{high}", "slips": len(inside), "won_pct": round(100 * won / len(inside), 1),
            "predicted_pct": round(100 * statistics.fmean(p for _, p in inside), 1),
        })

    def pct(part: int, whole: int) -> float | None:
        return round(100 * part / whole, 1) if whole else None

    return {
        "days": days,
        "requests": total,
        "understood_pct": pct(understood, total),
        "intents": dict(intents.most_common()),
        "providers": dict(providers.most_common()),
        "median_ms": {p: int(statistics.median(v)) for p, v in times.items() if v},
        "slips_built": builds,
        "changed_right_after_pct": pct(changed, builds),
        "code_made_after_pct": pct(codes, builds),
        "results_by_length": lengths,
    }
