"""One place that turns slip settings into a slip -- what POST /api/betcodes/suggest does, and what the scoring run
(scripts/eval_slip_assistant.py) does to check the slips the assistant's settings actually produce. Both call this,
so the slip checked is the slip a member gets.

``settings`` is the shape of SuggestCriteriaIn (a dict): dates may be ``datetime.date`` or ISO strings, ``avoid`` a
list of {"market", "selection"}, ``exclude_legs`` a list of {"match_id", "market"}.
"""

from __future__ import annotations

import datetime as dt
import math
import time

from sqlalchemy.orm import Session

from app.betcode.selection import (
    ACCUMULATOR_MARKETS,
    AI_PICKS_LEAGUES,
    ConfidencePick,
    select_legs_accumulator,
    select_legs_by_confidence,
    select_legs_featuring_every_market,
    select_legs_near_odds,
    select_value_legs,
)

DEFAULT_FLOOR = 0.65
DEFAULT_LEGS = 8


def _date(value: object) -> dt.date | None:
    if value is None or value == "":
        return None
    if isinstance(value, dt.date):
        return value
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _get(item: object, key: str):
    return item.get(key) if isinstance(item, dict) else getattr(item, key, None)


def is_priced(settings: dict) -> bool:
    return bool(settings.get("target_odds") or settings.get("prefer_value"))


FLOOR_OFFERS = (0.80, 0.75, 0.70, 0.65, 0.60, 0.55, 0.50)
LONGEST_WINDOW = 14
# Each alternative is a whole new build; past this many seconds the member gets the ones found so far rather than
# a slip that takes too long to arrive at all.
ALTERNATIVES_TIME_BUDGET_SECONDS = 5.0


def build(db: Session, settings: dict, *, user_salt: int | None = None) -> ConfidencePick:
    """The slip for these settings. An ordinary slip that comes out shorter than asked also carries
    ``alternatives``: what would reach the count -- a longer window when no dates were set, or the highest lower
    chance floor that has enough games -- for the member to choose (nothing is loosened for them)."""

    pick = _build(db, settings, user_salt=user_salt)
    wanted = settings.get("max_legs") or DEFAULT_LEGS
    if not is_priced(settings) and len(pick.legs) < wanted:
        pick.alternatives = _reach_the_count(db, settings, wanted, len(pick.legs), user_salt)
    return pick


def _reach_the_count(db: Session, settings: dict, wanted: int, have: int, user_salt: int | None) -> list[dict]:
    out: list[dict] = []
    started = time.monotonic()
    if not settings.get("date_from") and (settings.get("days_ahead") or 7) < LONGEST_WINDOW:
        longer = len(_build(db, {**settings, "days_ahead": LONGEST_WINDOW}, user_salt=user_salt).legs)
        if longer > have:
            out.append({"label": f"Look {LONGEST_WINDOW} days ahead ({longer} games)",
                        "changes": {"days_ahead": LONGEST_WINDOW}})
    floor = settings.get("min_probability")
    floor = DEFAULT_FLOOR if floor is None else floor
    best = None
    for lower in FLOOR_OFFERS:
        if lower >= floor - 1e-9:
            continue
        if time.monotonic() - started > ALTERNATIVES_TIME_BUDGET_SECONDS:
            break
        got = len(_build(db, {**settings, "min_probability": lower}, user_salt=user_salt).legs)
        if got > have:
            best = (lower, got)
            if got >= wanted:
                break
    if best is not None:
        out.append({"label": f"Allow {best[0]:.0%}+ games ({best[1]} games)", "changes": {"min_probability": best[0]}})
    return out


def _build(db: Session, settings: dict, *, user_salt: int | None = None) -> ConfidencePick:
    markets = tuple(settings.get("markets") or ())
    floor = settings.get("min_probability")
    legs = settings.get("max_legs")
    common = dict(
        min_probability=floor if floor is not None else DEFAULT_FLOOR,
        max_legs=legs if legs is not None else DEFAULT_LEGS,
        # Nothing asked for: the curated big leagues, not an accidental all-leagues search.
        leagues=tuple(settings.get("leagues") or ()) or AI_PICKS_LEAGUES,
        teams=tuple(settings.get("teams") or ()),
        avoid=frozenset((_get(a, "market"), _get(a, "selection")) for a in settings.get("avoid") or ()),
        days_ahead=settings.get("days_ahead") or 7,
        date_from=_date(settings.get("date_from")),
        date_to=_date(settings.get("date_to")),
        exclude_match_ids=frozenset(settings.get("exclude_match_ids") or ()),
        exclude_legs=frozenset((_get(l, "match_id"), _get(l, "market")) for l in settings.get("exclude_legs") or ()),
        user_salt=user_salt,
        # "No market more than twice": a hard limit every kind of slip keeps, even if it comes out shorter.
        max_per_kind=settings.get("max_per_kind") or None,
    )
    if is_priced(settings):
        odds_args = {k: v for k, v in common.items() if k != "max_legs"}
        if legs is not None:
            odds_args["max_legs"] = legs
        if settings.get("target_odds"):
            return select_legs_near_odds(
                db, target_odds=settings["target_odds"], markets=markets, whole_catalog=not markets,
                prefer_value=bool(settings.get("prefer_value")), **odds_args,
            )
        return select_value_legs(db, markets=markets, whole_catalog=not markets, **odds_args)
    if settings.get("style") == "accumulator":
        accumulator = {k: v for k, v in common.items() if k != "min_probability"}
        return select_legs_accumulator(
            db, markets=markets or ACCUMULATOR_MARKETS,
            **({"min_probability": floor} if floor is not None else {}),
            **accumulator,
        )
    if markets:
        engine = select_legs_featuring_every_market if settings.get("feature_all_markets") else select_legs_by_confidence
        return engine(db, markets=markets, **common)
    # No market chosen: the whole catalog, a different kind of bet on each game, sure bets left out.
    return select_legs_by_confidence(db, markets=(), whole_catalog=True, **common)


# --- "Generate again" from a code in the history ----------------------------------------------------------------

# Settings a fresh slip can be built from. Dates and exclusions belong to the moment the slip was made, so they
# are dropped: a slip made "for Saturday" generates again over the coming days instead.
_KEPT = ("max_legs", "min_probability", "target_odds", "prefer_value", "max_per_kind", "markets", "leagues", "teams", "avoid",
         "days_ahead", "feature_all_markets", "style")


def keepable_settings(settings: dict) -> dict:
    kept = {k: settings[k] for k in _KEPT if settings.get(k) not in (None, [], "", False)}
    if settings.get("date_from") and not kept.get("days_ahead"):
        kept["days_ahead"] = 7
    return kept


def regenerate_settings(criteria: dict, legs: list[dict]) -> dict:
    """{"settings", "settings_saved"} for a code in the history: the settings it was made with when they were kept,
    else ones read off the slip -- the same number of games, its leagues, a chance floor just under its least likely
    game and, when every game was priced, its total price."""

    saved = criteria.get("settings") if isinstance(criteria, dict) else None
    if isinstance(saved, dict) and saved:
        return {"settings": saved, "settings_saved": True}
    if not legs:
        return {"settings": None, "settings_saved": False}
    chances = [float(l.get("model_probability") or 0) for l in legs]
    floor = max(0.5, min(0.95, math.floor(min(chances) * 20) / 20)) if chances else DEFAULT_FLOOR
    settings: dict = {
        "max_legs": len(legs),
        "min_probability": round(floor, 2),
        "leagues": sorted({str(l.get("league")) for l in legs if l.get("league")}),
    }
    prices = [l.get("decimal_odds") for l in legs]
    if prices and all(isinstance(p, (int, float)) and p > 1 for p in prices):
        settings["target_odds"] = round(math.prod(prices), 1)
    return {"settings": settings, "settings_saved": False}
