"""What members do with the product, recorded for admins (Admin -> Activity Log).

The audit log already held account, access, payment and admin events. This adds the
member's own use of the product -- an AI Generation search, a slip the assistant
read, a pick explained, a question asked in chat, a match opened, a selection
saved -- into the same append-only log, so one page shows everything a member did.

Two rules keep it proportionate:

* what was *done* is recorded, never what was *said*: no typed slip request, no chat
  message, no free text -- counts, names of markets and matches, and outcomes;
* it is best-effort. A failure to write the entry is logged and swallowed; it must
  never fail the search, the answer or the page the member asked for.

An account's usage entries are deleted with the account (app.account_deletion); the
other audit entries are only detached from it, as before.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.db.models import AuditLog, User

logger = logging.getLogger(__name__)

# The actions that are a member using the product (as opposed to account, payment, access or admin events).
USAGE_ACTIONS = frozenset({
    "ai_generation.search",
    "ai_generation.random",
    "slip_assistant.request",
    "pick.explained",
    "chat.asked",
    "match.viewed",
    "selection.saved",
    "betcode.shared",
    "booking_code.generated",
})

# Admin Activity Log filter: a category is a set of action prefixes / exact actions.
_CATEGORY_PREFIXES: dict[str, tuple[str, ...]] = {
    "accounts": ("account.",),
    "payments": ("payment.", "access_code.", "access_grant.", "access.", "referral."),
}
CATEGORIES = ("accounts", "usage", "payments", "admin")


MAX_LOGGED_GAMES = 30


def games(legs) -> list[dict[str, Any]]:
    """The games on a slip a member built or booked, for the admin's Activity Log: which match, the bet, our
    chance and (on a price slip) the price -- names and numbers only, like everything else recorded here."""

    out: list[dict[str, Any]] = []
    for leg in list(legs)[:MAX_LOGGED_GAMES]:
        kickoff = getattr(leg, "kickoff", None)
        game: dict[str, Any] = {
            "match": f"{leg.home_team} vs {leg.away_team}",
            "league": leg.league,
            "kickoff": kickoff.isoformat() if kickoff is not None else None,
            "market": leg.market,
            "selection": leg.selection,
            "chance": round(float(leg.model_probability), 3),
        }
        if getattr(leg, "decimal_odds", None):
            game["odds"] = leg.decimal_odds
        out.append(game)
    return out


def record(db: Session, user: User, action: str, detail: dict[str, Any] | None = None) -> None:
    """Append one usage entry for ``user``. Never raises."""

    try:
        db.add(AuditLog(actor_user_id=user.id, actor_email=user.email, action=action, detail=detail or None))
        db.commit()
    except Exception:  # noqa: BLE001 -- logging activity must never break what the member asked for
        db.rollback()
        logger.warning("Couldn't record activity %s for user %s", action, getattr(user, "id", None), exc_info=True)


def category_condition(category: str):
    """The SQL condition selecting audit rows in ``category`` (accounts | usage | payments | admin)."""

    if category == "usage":
        return AuditLog.action.in_(sorted(USAGE_ACTIONS))
    if category in _CATEGORY_PREFIXES:
        return or_(*(AuditLog.action.like(f"{p}%") for p in _CATEGORY_PREFIXES[category]))
    if category == "admin":
        others = [category_condition(c) for c in ("accounts", "usage", "payments")]
        return ~or_(*others)
    raise ValueError(f"category must be one of {CATEGORIES}")
