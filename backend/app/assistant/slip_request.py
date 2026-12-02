"""The slip assistant: a member types what they want ("12 games, mostly goals,
Premier League this weekend") and the model turns it into the AI Generation
form's settings.

The model is only ever a reader of the request. It does not choose a match, a
selection or a probability -- it fills in the same few settings the form has
(how many games, the chance floor, which markets and leagues, which day, the
accumulator style), and ``select_legs_*`` still builds the slip from the
database exactly as if the member had tapped the form themselves. So the
assistant cannot make the slip any less accurate than the form does, and
whatever the model says is checked before it is used:

* markets must be names the system actually prices, leagues must be ones it
  tracks (a near-miss is matched, anything else is dropped and reported);
* numbers are clamped to the ranges the form allows;
* anything the model says that isn't one of those fields is ignored.

It uses the same Gemini/OpenAI-compatible connection as the rest of the chat
assistant (``assistant_llm_*`` settings) and the same per-user daily allowance
(``assistant_llm_daily_per_user``), and fails safe: not configured, over the
allowance, a slow or garbled reply all return ``None`` and the form keeps
working on its own.
"""

from __future__ import annotations

import datetime as dt
import difflib
import json
import logging
import re
from dataclasses import dataclass, field
from functools import lru_cache
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import app_settings
from app.assistant import llm
from app.assistant.engine import LLM_USAGE_KIND, llm_quota_left
from app.db.models import AssistantUsage, Team
from app.outcomes.registry import outcomes_from_prediction
from app.timeutil import utcnow

logger = logging.getLogger(__name__)

MAX_REQUEST_LENGTH = 400
MAX_LEGS = 30
MIN_FLOOR, MAX_FLOOR = 0.50, 0.95
MAX_DAYS_AHEAD = 14
MAX_MARKETS = 12


@lru_cache(maxsize=1)
def market_names() -> tuple[str, ...]:
    """Every market the system prices (the names the form's picker offers),
    expanded from a synthetic prediction the same way the Markets page's own
    catalog is."""

    synthetic = SimpleNamespace(
        home_win=0.45, draw=0.28, away_win=0.27,
        over_probabilities={"0.5": 0.95, "1.5": 0.78, "2.5": 0.52, "3.5": 0.28, "4.5": 0.12},
        btts_yes=0.55, btts_no=0.45, correct_score_probabilities={"1-0": 0.11, "1-1": 0.09},
        data_quality_score=1.0,
        model_breakdown={"poisson": {"lambda_home": 1.6, "lambda_away": 1.1, "lambda_home_ht": 0.7,
                                    "lambda_away_ht": 0.5, "lambda_home_corners": 6.0, "lambda_away_corners": 4.5}},
    )
    return tuple(sorted({o.market for o in outcomes_from_prediction(synthetic)}))


def league_names(db: Session) -> list[str]:
    return sorted({lg for lg in db.execute(select(Team.league).distinct()).scalars() if lg})


@dataclass
class SlipRequest:
    criteria: dict
    summary: str
    notes: list[str] = field(default_factory=list)


def _system_prompt(db: Session, today: dt.date) -> str:
    return f"""You read a football bettor's request and turn it into settings for a slip builder. You never pick matches, teams, scores or probabilities -- the builder does that from its own data. You only fill in these settings.

Today is {today.strftime('%A')} {today.isoformat()} (UTC).

Reply with ONE JSON object and nothing else, using only these keys (omit a key, or use null, when the request doesn't say):
- "max_legs": integer 1-{MAX_LEGS}, how many games.
- "min_probability": number 0.5-0.95, the lowest model chance for a game ("safe", "very likely" -> 0.85; "likely" -> 0.7; "risky"/"long shots" -> 0.5-0.6).
- "markets": list of market names, taken EXACTLY from the list below. Only when the person names or clearly means a type of bet ("goals" -> the Total Goals / Both Teams To Score names, "double chance", "BTTS", "over 1.5"). Leave empty to let the builder mix types.
- "leagues": list of league names, taken EXACTLY from the league list below.
- "date": "YYYY-MM-DD" for one specific day ("today", "tomorrow", "Saturday"). Never earlier than today.
- "days_ahead": integer 1-{MAX_DAYS_AHEAD}, for a span ("this week" -> 7, "next few days" -> 3). Use "date" instead for a single day.
- "style": "accumulator" when they want a long slip of many short, likely legs (an "accumulator", "acca", "many games", 12 or more games, "mixed"), else omit.
- "summary": one short sentence, in plain words, saying what you set ("12 games from the Premier League on Saturday, goals markets").
- "ignored": list of short strings for anything asked that these settings can't do (a named team, a price/odds target, a guaranteed win, a stake). Never promise a win.

Market names:
{", ".join(market_names())}

League names:
{", ".join(league_names(db)) or "(none loaded)"}"""


def _match_name(value: object, names: list[str] | tuple[str, ...]) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    lowered = {n.lower(): n for n in names}
    if text.lower() in lowered:
        return lowered[text.lower()]
    close = difflib.get_close_matches(text.lower(), list(lowered), n=1, cutoff=0.88)
    return lowered[close[0]] if close else None


def _num(value: object) -> float | None:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def sanitise(raw: dict, db: Session, today: dt.date) -> SlipRequest:
    """Turn whatever the model returned into settings the form accepts. Every
    field is optional; anything outside what the form allows is dropped."""

    notes: list[str] = []
    criteria: dict = {}

    legs = _num(raw.get("max_legs"))
    if legs is not None:
        criteria["max_legs"] = max(1, min(MAX_LEGS, int(round(legs))))
        if int(round(legs)) > MAX_LEGS:
            notes.append(f"Slips are limited to {MAX_LEGS} games.")

    floor = _num(raw.get("min_probability"))
    if floor is not None:
        floor = floor / 100 if floor > 1 else floor
        criteria["min_probability"] = round(max(MIN_FLOOR, min(MAX_FLOOR, floor)), 2)

    markets: list[str] = []
    for item in (raw.get("markets") or [])[:MAX_MARKETS * 2] if isinstance(raw.get("markets"), list) else []:
        name = _match_name(item, market_names())
        if name and name not in markets:
            markets.append(name)
        elif not name:
            notes.append(f"Skipped a bet type we don't price: {str(item)[:40]}.")
    if markets:
        criteria["markets"] = markets[:MAX_MARKETS]

    leagues: list[str] = []
    known = league_names(db)
    for item in (raw.get("leagues") or []) if isinstance(raw.get("leagues"), list) else []:
        name = _match_name(item, known)
        if name and name not in leagues:
            leagues.append(name)
        elif not name:
            notes.append(f"We don't have the league {str(item)[:40]}.")
    if leagues:
        criteria["leagues"] = leagues

    day = None
    if isinstance(raw.get("date"), str):
        try:
            day = dt.date.fromisoformat(raw["date"].strip()[:10])
        except ValueError:
            day = None
    if day is not None:
        if day < today:
            day = today
        if day > today + dt.timedelta(days=MAX_DAYS_AHEAD):
            notes.append(f"Only games in the next {MAX_DAYS_AHEAD} days are available.")
            day = None
    if day is not None:
        criteria["date"] = day.isoformat()
    else:
        span = _num(raw.get("days_ahead"))
        if span is not None:
            criteria["days_ahead"] = max(1, min(MAX_DAYS_AHEAD, int(round(span))))

    if raw.get("style") == "accumulator":
        criteria["style"] = "accumulator"

    for item in (raw.get("ignored") or []) if isinstance(raw.get("ignored"), list) else []:
        text = re.sub(r"\s+", " ", str(item)).strip()[:120]
        if text:
            notes.append(f"Can't do: {text}")

    summary = re.sub(r"\s+", " ", str(raw.get("summary") or "")).strip()[:200]
    return SlipRequest(criteria=criteria, summary=summary, notes=notes[:6])


def _parse_json(text: str) -> dict | None:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
    try:
        value = json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            value = json.loads(text[start : end + 1])
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


PROVIDER_ORDERS = {
    "gemini_then_claude": ("gemini", "claude"),
    "claude_then_gemini": ("claude", "gemini"),
    "gemini_only": ("gemini",),
    "claude_only": ("claude",),
}
CLAUDE_USAGE_KIND = "agent"  # same counter as Guda's smart mode, so the site-wide spend cap covers it
CLAUDE_MAX_TOKENS = 700


def _order(db: Session) -> tuple[str, ...]:
    return PROVIDER_ORDERS.get(str(app_settings.get_value(db, "slip_assistant_provider") or ""),
                               PROVIDER_ORDERS["gemini_then_claude"])


def _claude_ready(db: Session) -> bool:
    from app.assistant import agent

    return agent.is_enabled(db)


def _ready(db: Session, provider: str) -> bool:
    return llm.is_enabled(db) if provider == "gemini" else _claude_ready(db)


def is_available(db: Session) -> bool:
    return any(_ready(db, p) for p in _order(db))


def has_allowance(db: Session, user_id: int) -> bool:
    return llm_quota_left(db, user_id)


def _ask_claude(
    db: Session, system_prompt: str, text: str, user_id: int, now: dt.datetime, errors: list[str] | None = None
) -> str | None:
    """Claude's reading of the request, or ``None``. Honors smart mode's own
    per-user and site-wide daily caps and counts the call against them."""

    from app.assistant import agent

    if not agent.is_enabled(db) or not agent.within_limits(db, user_id, now):
        return None
    db.add(AssistantUsage(user_id=user_id, kind=CLAUDE_USAGE_KIND, created_at=now))
    db.commit()
    values = app_settings.all_values(db)
    try:
        response = agent._client(values).messages.create(
            model=str(values.get("assistant_agent_model") or "claude-haiku-5-5"),
            max_tokens=CLAUDE_MAX_TOKENS,
            system=system_prompt,
            messages=[{"role": "user", "content": text}],
        )
    except Exception as exc:  # noqa: BLE001 -- the assistant must never take the page down
        logger.warning("slip assistant: Claude call failed (%s: %s)", type(exc).__name__, exc)
        if errors is not None:
            errors.append(f"Claude ({values.get('assistant_agent_model') or 'claude-haiku-5-5'}): {type(exc).__name__}: {str(exc)[:160]}")
        return None
    return agent._text_of(response.content) or None


def understand(
    db: Session, text: str, *, user_id: int, now: dt.datetime | None = None, errors: list[str] | None = None
) -> SlipRequest | None:
    """The settings a request asks for, or ``None`` when no configured
    provider could read it (off, over a daily allowance, a slow or garbled
    reply). Providers are tried in the admin's order; the first reply that
    parses wins. Each call is counted before it is made: a slow or failed one
    has been paid for."""

    text = (text or "").strip()[:MAX_REQUEST_LENGTH]
    if not text or not is_available(db) or not llm_quota_left(db, user_id):
        return None
    now = now or utcnow()
    system_prompt = _system_prompt(db, now.date())
    for provider in _order(db):
        if not _ready(db, provider):
            continue
        if provider == "gemini":
            db.add(AssistantUsage(user_id=user_id, kind=LLM_USAGE_KIND, created_at=now))
            db.commit()
            reply = llm.ask_json(db, system_prompt, text, errors=errors)
        else:
            reply = _ask_claude(db, system_prompt, text, user_id, now, errors)
        raw = _parse_json(reply) if reply else None
        if raw is not None:
            return sanitise(raw, db, now.date())
        logger.warning("slip assistant: %s gave no usable reply (%.120s)", provider, reply or "")
        if reply and errors is not None:
            errors.append(f"{provider}: replied, but not with JSON settings: {reply[:120]!r}")
    return None
