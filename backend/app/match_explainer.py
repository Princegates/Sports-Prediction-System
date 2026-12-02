"""The match explainer: a plain-English reason, in two sentences, for one pick.

Everything it says comes from this system's own data, handed to the AI as a
small fact sheet -- the pick's model probability, the model's own list of
factors for the match, both teams' recent form and their last meetings. The AI
only phrases them. Three things keep that honest:

* the answer is checked before it is used: every percentage, and every decimal
  number, has to appear in the fact sheet, and words that promise a result
  ("safe", "guaranteed", "banker", ...) or tell someone what to bet are
  refused;
* anything that fails the check, or any AI that is off, slow or over the
  member's allowance, falls back to a short built-in sentence made from the
  same facts -- so a reason is always shown, and the page says which kind it is;
* AI-written texts are cached per prediction (``PickExplanation``), so a pick
  is written once however many people open it, and only that first write costs
  a call.

The same providers as the slip assistant are used, in the same admin-chosen
order (Gemini, then Claude by default).
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.assistant import llm, retrieval, slip_request
from app.assistant.agent import _PERCENT, _numbers, unverified_percentages
from app.assistant.engine import LLM_USAGE_KIND, llm_quota_left
from app.betcode import selection as pick_selection
from app.db.models import AssistantUsage, Match, PickExplanation, Prediction
from app.outcomes.registry import outcomes_from_prediction
from app.timeutil import utcnow

logger = logging.getLogger(__name__)

MAX_WORDS = 70
MAX_FACTORS = 4
H2H_MEETINGS = 3

# A reason may not promise a result or tell someone what to do with their money.
_FORBIDDEN = re.compile(
    r"\b(safe|safest|sure|surely|certain|certainly|guarantee[sd]?|banker|lock|can'?t (lose|miss|fail)|"
    r"you should|should bet|bet on|stake|odds|price|value bet|free money)\b",
    re.IGNORECASE,
)
_DECIMAL = re.compile(r"(?<![\d.])(\d+\.\d+)(?![\d.])")

SYSTEM_PROMPT = """You explain one football prediction to a member of a prediction platform, in plain English.

You are given a fact sheet as JSON. Write exactly two sentences, at most 60 words in all:
- Sentence 1: why the model rates this pick as it does, using the one or two facts that matter most for THIS market. If "usual_for_any_match_pct" is given, say how far above (or below) an ordinary match this is -- that gap is what these two teams add.
- Sentence 2: what works against it (a factor or the other side's form that points the other way), or, if nothing does, how sure the model is (its confidence and data quality).

Rules:
- Use only facts from the sheet. Every number you write must appear in it, written the same way; give probabilities as percentages exactly as given. Do not add any other number, score, injury, tactic or claim.
- "favouring_home" / "favouring_away" are the model's factors judged from the home side's view; use one only where it bears on this market, and never as if it were about a different market.
- Never say a pick is safe, sure, certain, guaranteed or a banker, never mention odds or prices, and never tell the reader to bet or how much. This is a model estimate, not a promise.
- Plain words, no jargon (say "rating", not "Elo"). Reply with the two sentences only: no heading, bullets, quotes or markdown."""


@dataclass
class Explanation:
    text: str
    source: str  # "ai" or "built-in"


class UnknownPick(Exception):
    """The match has no prediction, or the market and selection aren't one of its outcomes."""


def _pct(x: float | None) -> float | None:
    return None if x is None else round(x * 100, 1)


def _form_facts(db: Session, team, as_of: dt.datetime) -> dict | None:
    try:
        f = retrieval.team_form(db, team, as_of)
    except Exception:  # noqa: BLE001 -- form is colour for the reason, never a reason to fail
        return None
    if not f.matches_played:
        return None
    return {
        "matches_played": f.matches_played,
        "points_per_game": round(f.points_per_game, 2),
        "goals_scored_per_game": round(f.goals_scored_avg, 2),
        "goals_conceded_per_game": round(f.goals_conceded_avg, 2),
        "clean_sheets_pct": _pct(f.clean_sheet_rate),
        "last_results_oldest_to_newest": "".join(f.recent_results[-5:]),
    }


def facts_for(db: Session, match: Match, prediction: Prediction, market: str, selection: str) -> dict:
    """The fact sheet: everything the explainer may say, and nothing else.
    Raises ``UnknownPick`` when the market and selection aren't among the
    prediction's outcomes."""

    outcome = next(
        (o for o in outcomes_from_prediction(prediction) if o.market == market and o.selection == selection), None
    )
    if outcome is None:
        raise UnknownPick(f"{market}: {selection} isn't an outcome we have for this match.")

    as_of = min(utcnow(), match.date)
    explanation = prediction.explanation or {}
    usual = pick_selection.typical_rates(db).get((market, selection))
    facts: dict = {
        "match": {
            "home_team": match.home_team.name, "away_team": match.away_team.name,
            "league": match.league, "date": match.date.date().isoformat(),
        },
        "pick": {
            "market": market, "selection": selection, "model_probability_pct": _pct(outcome.probability),
            # What this bet is for an ordinary match: the gap is what the teams add (or take away).
            **({"usual_for_any_match_pct": _pct(usual)} if usual is not None else {}),
        },
        "model": {
            "confidence": prediction.confidence,
            "data_quality_pct": _pct(prediction.data_quality_score),
            "models_agreement_pct": _pct(prediction.model_agreement_score),
        },
        "favouring_home": list(explanation.get("positive") or [])[:MAX_FACTORS],
        "favouring_away": list(explanation.get("negative") or [])[:MAX_FACTORS],
    }
    home_form = _form_facts(db, match.home_team, as_of)
    away_form = _form_facts(db, match.away_team, as_of)
    if home_form or away_form:
        facts["recent_form"] = {k: v for k, v in (("home_team", home_form), ("away_team", away_form)) if v}
    try:
        meetings = [
            {"date": c.kickoff.date().isoformat(), "home_team": c.home_team, "away_team": c.away_team,
             "score": f"{c.home_score}-{c.away_score}"}
            for c in retrieval.head_to_head(db, match.home_team, match.away_team, limit=H2H_MEETINGS)
            if c.kickoff < match.date
        ]
    except Exception:  # noqa: BLE001
        meetings = []
    if meetings:
        facts["last_meetings_newest_first"] = meetings
    return facts


# --- checking what the AI wrote --------------------------------------------------


def _evidence(facts: dict) -> list[float]:
    out: list[float] = []
    _numbers(facts, out)
    return out


def problems_with(text: str, facts: dict) -> list[str]:
    """Why ``text`` can't be shown (empty when it can)."""

    evidence = _evidence(facts)
    problems: list[str] = []
    if not text.strip():
        return ["empty"]
    if len(text.split()) > MAX_WORDS:
        problems.append("too long")
    if _FORBIDDEN.search(text):
        problems.append("promises a result or gives betting advice")
    bad = unverified_percentages(text, evidence)
    if bad:
        problems.append(f"percentages not in the facts: {', '.join(bad)}")
    # Decimals ("2.10 points a game") must come from the sheet too; the percent figures were checked above.
    without_percent = _PERCENT.sub(" ", text)
    for m in _DECIMAL.finditer(without_percent):
        value = float(m.group(1))
        if not any(abs(value - e) <= 0.051 for e in evidence):
            problems.append(f"number not in the facts: {m.group(1)}")
    return problems


def _clean(text: str) -> str:
    text = re.sub(r"[*_`#>]+", "", text)
    return re.sub(r"\s+", " ", text).strip().strip('"').strip()


# --- the built-in sentence ------------------------------------------------------------


def built_in(facts: dict) -> str:
    """A short, plain explanation made only from the fact sheet -- shown when the AI can't be used."""

    pick, match = facts["pick"], facts["match"]
    first = (
        f"Our model gives {pick['market']}: {pick['selection']} a {pick['model_probability_pct']:g}% chance "
        f"in {match['home_team']} vs {match['away_team']}."
    )
    parts: list[str] = []
    form = facts.get("recent_form") or {}
    for key, name in (("home_team", match["home_team"]), ("away_team", match["away_team"])):
        f = form.get(key)
        if f:
            parts.append(
                f"{name} are scoring {f['goals_scored_per_game']:g} and conceding "
                f"{f['goals_conceded_per_game']:g} a game recently"
            )
    model = facts["model"]
    if parts:
        second = "; ".join(parts) + "."
    else:
        second = f"The model's confidence here is {str(model['confidence']).lower()}."
    if str(model["confidence"]).upper() == "LOW" or (model["data_quality_pct"] or 100) < 50:
        second += " Data on these teams is thin, so treat it with extra caution."
    return f"{first} {second}"


# --- asking the AI -------------------------------------------------------------------------


def _ask(db: Session, user_id: int, facts: dict, now: dt.datetime, errors: list[str]) -> tuple[str, str] | None:
    """``(text, provider)`` from the first provider that is set up and gives a
    text that passes the check, or ``None``. Gemini calls are counted before
    they are made (a slow or failed one has been paid for) and held to the
    member's daily allowance; Claude calls count against smart mode's caps."""

    import json

    payload = json.dumps(facts, ensure_ascii=False, default=str)
    for provider in slip_request._order(db):
        if not slip_request._ready(db, provider):
            continue
        if provider == "gemini":
            if not llm_quota_left(db, user_id, now):
                errors.append("gemini: over the member's daily allowance")
                continue
            db.add(AssistantUsage(user_id=user_id, kind=LLM_USAGE_KIND, created_at=now))
            db.commit()
            reply = llm.ask_text(db, SYSTEM_PROMPT, payload, errors=errors)
        else:
            reply = slip_request._ask_claude(db, SYSTEM_PROMPT, payload, user_id, now, errors)
        if not reply:
            continue
        text = _clean(reply)
        problems = problems_with(text, facts)
        if not problems:
            return text, provider
        logger.warning("match explainer: %s's text refused (%s): %.160s", provider, "; ".join(problems), text)
        errors.append(f"{provider}: text refused ({'; '.join(problems)})")
    return None


def explain(
    db: Session, match_id: int, market: str, selection: str, *, user_id: int,
    now: dt.datetime | None = None, errors: list[str] | None = None,
) -> Explanation:
    """The reason for one pick: a cached AI text if there is one, else a new AI
    text (checked, then cached), else the built-in sentence. Raises
    ``UnknownPick`` for a match with no prediction or a pick that isn't one of
    its outcomes."""

    now = now or utcnow()
    errors = errors if errors is not None else []
    match = db.get(Match, match_id)
    prediction = retrieval.latest_prediction(db, match_id) if match is not None else None
    if match is None or prediction is None:
        raise UnknownPick("There's no prediction for that match yet.")
    facts = facts_for(db, match, prediction, market, selection)

    cached = db.execute(
        select(PickExplanation).where(
            PickExplanation.prediction_id == prediction.id,
            PickExplanation.market == market, PickExplanation.selection == selection,
        )
    ).scalar_one_or_none()
    if cached is not None:
        return Explanation(cached.text, "ai")

    if slip_request.is_available(db):
        got = _ask(db, user_id, facts, now, errors)
        if got is not None:
            text, provider = got
            db.add(PickExplanation(
                match_id=match.id, prediction_id=prediction.id, market=market, selection=selection,
                text=text, provider=provider, created_at=now,
            ))
            try:
                db.commit()
            except IntegrityError:  # someone else wrote the same reason a moment ago: theirs stands
                db.rollback()
            return Explanation(text, "ai")
    return Explanation(built_in(facts), "built-in")
