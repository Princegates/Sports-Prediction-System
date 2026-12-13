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
import threading
import time
from dataclasses import dataclass, field, replace as dc_replace
from functools import lru_cache
from types import SimpleNamespace

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app import app_settings
from app.assistant import llm
from app.assistant.engine import LLM_USAGE_KIND, is_superadmin, llm_quota_left
from app.db.models import AssistantUsage, Match, Team
from app.outcomes.registry import outcomes_from_prediction
from app.timeutil import utcnow

logger = logging.getLogger(__name__)

MAX_REQUEST_LENGTH = 400
MAX_LEGS = 30
MIN_TARGET_ODDS, MAX_TARGET_ODDS = 1.5, 1000.0
MIN_FLOOR, MAX_FLOOR = 0.50, 0.95
MAX_DAYS_AHEAD = 14
MAX_MARKETS = 12
MAX_PER_KIND = 10  # "no market more than N times"


@lru_cache(maxsize=1)
def _catalog_outcomes() -> list:
    """Outcomes of a synthetic prediction, expanded the way the Markets page's own catalog is: every market the
    system prices and the selections each offers."""

    synthetic = SimpleNamespace(
        home_win=0.45, draw=0.28, away_win=0.27,
        over_probabilities={"0.5": 0.95, "1.5": 0.78, "2.5": 0.52, "3.5": 0.28, "4.5": 0.12},
        btts_yes=0.55, btts_no=0.45, correct_score_probabilities={"1-0": 0.11, "1-1": 0.09},
        data_quality_score=1.0,
        model_breakdown={"poisson": {"lambda_home": 1.6, "lambda_away": 1.1, "lambda_home_ht": 0.7,
                                    "lambda_away_ht": 0.5, "lambda_home_corners": 6.0, "lambda_away_corners": 4.5,
                                    "lambda_home_shots": 13.0, "lambda_away_shots": 10.5,
                                    "lambda_home_sot": 4.6, "lambda_away_sot": 3.6}},
    )
    return list(outcomes_from_prediction(synthetic))


def market_names() -> tuple[str, ...]:
    """Every market the system prices (the names the form's picker offers)."""

    return tuple(sorted({o.market for o in _catalog_outcomes()}))


def selections_by_market() -> dict[str, tuple[str, ...]]:
    out: dict[str, list[str]] = {}
    for o in _catalog_outcomes():
        out.setdefault(o.market, [])
        if o.selection not in out[o.market]:
            out[o.market].append(o.selection)
    return {m: tuple(s) for m, s in out.items()}


MAX_AVOID = 12


def _clean_avoid(items: object, notes: list[str] | None = None) -> list[dict]:
    """Picks to leave out, as {"market", "selection"} (selection None = the whole market). Every name is checked
    against what the system prices; one that isn't is dropped (and said, when ``notes`` is given)."""

    if not isinstance(items, list):
        return []
    by_market = selections_by_market()
    out: list[dict] = []
    for item in items[: MAX_AVOID * 2]:
        if not isinstance(item, dict):
            continue
        market = _match_name(item.get("market"), tuple(by_market))
        if market is None:
            if notes is not None:
                notes.append(f"Skipped something to leave out that we don't price: {str(item.get('market'))[:40]}.")
            continue
        raw_selection = item.get("selection")
        selection = None
        if raw_selection not in (None, ""):
            selection = _match_name(raw_selection, by_market[market])
            if selection is None:
                if notes is not None:
                    notes.append(f"Skipped {str(raw_selection)[:30]}: {market} has no such pick.")
                continue
        entry = {"market": market, "selection": selection}
        if entry not in out:
            out.append(entry)
    return out[:MAX_AVOID]


# How far back a match's competition still counts as one we have (a cup between seasons stays known).
LEAGUE_LOOKBACK = dt.timedelta(days=400)


def league_names(db: Session) -> list[str]:
    """Every competition a slip can be built from: the clubs' own leagues, and every competition a recent or
    upcoming match is in. The second matters for the European cups: a Champions League club's own league is its
    domestic one, so the clubs alone never named the Champions League, and asking for it was answered "we don't
    have that league"."""

    clubs = {lg for lg in db.execute(select(Team.league).distinct()).scalars() if lg}
    since = utcnow() - LEAGUE_LOOKBACK
    played = {lg for lg in db.execute(select(Match.league).where(Match.date >= since).distinct()).scalars() if lg}
    return sorted(clubs | played)


INTENTS = ("build", "refine", "again", "question", "other")
# Words people use for teams, expanded before matching; the model is asked for full names, this catches what slips by.
_TEAM_WORDS = {"man": "manchester", "utd": "united", "spurs": "tottenham", "wolves": "wolverhampton", "city": "city"}
_TEAM_NOISE = {"fc", "afc", "cf", "sc", "the"}
TEAM_WINDOW_DAYS = 14
MAX_TEAMS = 8


@dataclass
class SlipRequest:
    criteria: dict
    summary: str
    notes: list[str] = field(default_factory=list)
    # build | refine | again | question | other -- see SlipRequestOut. A question or "other" builds nothing.
    intent: str = "build"
    reply: str | None = None
    # "Add 3 more games": keep the games on screen and find this many new ones to put with them. Only ever with
    # intent "refine", and only when adding games is the whole change.
    add_games: int | None = None
    # Which provider read it ("gemini", "claude", or "cache" for a repeat of a recent identical request) and how
    # long that took -- recorded in the Activity Log so the provider order is a measured choice.
    provider: str | None = None
    ms: int | None = None


def _examples() -> str:
    """Worked examples shown to the model: what people really type, and the JSON that reads it. Dates are
    written relative to an example Wednesday and only show the shape -- the model works from today's date."""

    return """Examples (each message, then the JSON reply):

"12 safe goals games from the premier league on saturday"
{"intent":"build","max_legs":12,"min_probability":0.85,"markets":["Total Goals 1.5","Both Teams To Score"],"leagues":["English Premier League"],"date_from":"<the coming Saturday>","date_to":"<the coming Saturday>","summary":"12 safe goals games from the Premier League on Saturday"}

"gimme like 20 games for the weekend, mix it up, high chance"
{"intent":"build","max_legs":20,"min_probability":0.75,"style":"accumulator","date_from":"<Saturday>","date_to":"<Sunday>","summary":"A 20-game mixed slip for the weekend, likelier games"}

"arsenal and chelsea matches this week double chance"
{"intent":"build","teams":["Arsenal","Chelsea"],"markets":["Double Chance"],"days_ahead":7,"summary":"Double chance on Arsenal and Chelsea games this week"}

"bet pa me 5 games tmrw la liga bt both teams score" (Pidgin/slang, typos)
{"intent":"build","max_legs":5,"leagues":["Spanish La Liga"],"markets":["Both Teams To Score"],"date_from":"<tomorrow>","date_to":"<tomorrow>","summary":"5 Both Teams To Score games from La Liga tomorrow"}

"quelques matchs de la Ligue 1 ce soir, pas trop risqué" (French)
{"intent":"build","leagues":["French Ligue 1"],"min_probability":0.75,"date_from":"<today>","date_to":"<today>","summary":"Fairly safe Ligue 1 games tonight"}

(current settings are on screen) "make it safer"
{"intent":"refine","min_probability":0.85,"summary":"Raised the chance floor to 85%"}

"100 games" / "give me 50 matches" (more than a slip can hold: still build it -- the builder caps it at the limit and tells them)
{"intent":"build","max_legs":30,"summary":"30 games, the most one slip can hold"}

"5 value bets for the weekend" / "best value slip"
{"intent":"build","max_legs":5,"value":true,"date_from":"<the coming Saturday>","date_to":"<the coming Sunday>","summary":"5 value picks for the weekend"}

"10 games but no draws and no under 4.5"
{"intent":"build","max_legs":10,"avoid":[{"market":"Match Result","selection":"Draw"},{"market":"Total Goals 4.5","selection":"Under 4.5"}],"summary":"10 games, leaving out draws and Under 4.5 goals"}

"don't use one market more than twice" / "max 2 of each bet type" / "mix the markets"
{"intent":"refine","max_per_market":2,"summary":"No kind of bet used more than twice"}

(current settings are on screen) "exclude under 4.5 goals"
{"intent":"refine","avoid":[{"market":"Total Goals 4.5","selection":"Under 4.5"}],"summary":"Leaving out Under 4.5 goals"}

(current settings are on screen) "add 3 more games" / "3 more please" / "one more game"
{"intent":"refine","add_games":3,"summary":"Adding 3 more games to the slip"}

(current settings are on screen) "add 3 more games and drop man city"
{"intent":"refine","max_legs":<current + 3>,"teams":[],"summary":"3 more games, without Manchester City"}

"another one" / "different games please" (current settings on screen)
{"intent":"again","summary":"Same settings, different games"}

"man united" (could be any United)
{"intent":"question","reply":"Did you mean Manchester United or Newcastle United?"}

"hello" / "who will win the world cup" / "thanks!"
{"intent":"other","reply":"I build slips from our model's numbers. Try: \"10 likely goals games from the Premier League on Saturday\"."}

"20 odds slip" / "give me a 20x slip" / "odds of about 20"
{"intent":"build","target_odds":20,"summary":"A slip priced at about 20 odds, from the likeliest games"}

"a 50 odds slip from the premier league on saturday"
{"intent":"build","target_odds":50,"leagues":["English Premier League"],"date_from":"<the coming Saturday>","date_to":"<the coming Saturday>","summary":"A slip at about 50 odds from the Premier League on Saturday"}

"make it 10 odds" (current settings on screen)
{"intent":"refine","target_odds":10,"summary":"Now aimed at about 10 odds"}

"guarantee me a win with 5 odds"
{"intent":"build","target_odds":5,"summary":"A slip at about 5 odds (no win is guaranteed: every game is a model estimate)","ignored":["a guaranteed win"]}"""


def _system_prompt(db: Session, today: dt.date, current: dict | None = None) -> str:
    """The whole prompt as one text (for providers without prompt caching)."""

    static, dynamic = _prompt_parts(db, today, current)
    return f"{static}\n\n{dynamic}"


def _prompt_parts(db: Session, today: dt.date, current: dict | None = None) -> tuple[str, str]:
    """The prompt in two parts: what never changes between requests (the rules, examples and the market and league
    lists -- cached by Claude, so it isn't paid for in full on every request), and what does (today's date and the
    slip on screen), which must come after it so the cached part stays byte-for-byte the same."""

    on_screen = (
        f"The member's current slip settings (on screen now): {json.dumps(current, ensure_ascii=False, sort_keys=True)}"
        if current else "There is no slip on screen yet, so this is a new request (never \"refine\" or \"again\")."
    )
    dynamic = (
        f"Today is {today.strftime('%A')} {today.isoformat()} (UTC). Games are only available from today to "
        f"{(today + dt.timedelta(days=MAX_DAYS_AHEAD)).isoformat()}.\n{on_screen}"
    )
    return _static_prompt(db), dynamic


def _static_prompt(db: Session) -> str:
    return f"""You are the slip assistant on a football prediction platform. Members type what bet slip they want in their own words, and you turn it into settings for the slip builder. You NEVER pick matches, teams to back, scores or probabilities -- the builder does that from the platform's own data. You only read the request.

Be generous and smart about how people write: typos, slang, texting short-hand, emojis, mixed or non-English languages (French, Spanish, Portuguese, Twi, Pidgin...), half-sentences, odd word order. Work out what they mean and act on it. When there is enough to build a slip, build it with sensible defaults; don't ask questions you don't need.

Today's date and the slip on screen (if any) are given at the very end.

Reply with ONE JSON object and nothing else. Keys (omit one, or use null, when the request doesn't say):
- "intent": "build" (a new slip), "refine" (change the slip on screen: safer, riskier, more or fewer games, another league, add or drop a team, another day...), "again" (the same settings but different games: "another one", "refresh", "new slip"), "question" (you can't build yet and ONE short question would settle it, e.g. which of several teams they mean), or "other" (not about building a slip: greetings, thanks, off-topic, or something this can't do -- answer in one friendly sentence and steer them to an example).
- "reply": the sentence to show when intent is "question" or "other" (at most 200 characters, plain text, no markdown). Never for build/refine/again.
- "max_legs": integer 1-{MAX_LEGS}, how many games.
- "add_games": integer 1-{MAX_LEGS}, ONLY for "refine" when the whole change is adding that many MORE games to the slip on screen ("add 3 more games"). The builder keeps the games already on the slip and finds that many new ones. If they also change anything else in the same message (drop a team, another league, safer...), don't use it: return the full new settings with "max_legs" instead.
- "min_probability": number 0.5-0.95, the lowest model chance for a game. "safe"/"banker"/"very likely"/"sure" -> 0.85; "likely"/"good chance"/"fairly safe" -> 0.75; "balanced" -> 0.65; "risky"/"long shots"/"high reward" -> 0.5-0.6. Make a slip "safer" by raising it about 0.1, "riskier" by lowering it about 0.1.
- "markets": market names taken EXACTLY from the list below, only when the person names or clearly means a type of bet. Synonyms: goals/overs -> the Total Goals names; BTTS/GG/both score -> Both Teams To Score; no BTTS/NG -> Both Teams To Score (No); DC/1X/X2/12 -> Double Chance; 1X2/winner/win -> Match Result; DNB -> Draw No Bet; HT/first half -> the "HT" names; second half -> the "2H" names; handicap lines; corners; shots/shots on target -> the "Shots" names. Leave empty to let the builder mix bet types.
- "leagues": league names taken EXACTLY from the league list below ("EPL"/"prem" -> English Premier League, "UCL" -> the Champions League name, etc.).
- "teams": up to {MAX_TEAMS} team names in their common full English form ("Man U" -> "Manchester United", "Spurs" -> "Tottenham Hotspur", "Barca" -> "Barcelona"). The builder keeps only games involving these teams. Only when they ask for specific teams.
- "date_from" and "date_to": "YYYY-MM-DD", a single day (both the same) or a span. Today up to {MAX_DAYS_AHEAD} days ahead only. "today"/"tonight" -> today; "tomorrow"; "Saturday"; "this weekend" -> the coming Saturday to Sunday; "midweek" -> Tuesday to Thursday; "next week" -> next Monday to Sunday; "next 3 days" -> today to today+2.
- "days_ahead": integer 1-{MAX_DAYS_AHEAD}, only for a loose span from now ("this week" -> 7) when dates would be false precision.
- "target_odds": number 1.5-1000, the TOTAL price of the whole slip they want ("20 odds slip", "20x", "odds of 50", "something that pays 10 times"). The builder then chooses as many of the likeliest games as it takes to land near it, so do NOT set "max_legs" unless they also say how many games. Never for a single game's price.
- "avoid": a list of picks the slip must NOT use, each {{"market": <name from the market list>, "selection": <the pick's own name>}}; omit "selection" to avoid a whole market. "no under 4.5 goals" -> {{"market":"Total Goals 4.5","selection":"Under 4.5"}}; "no draws" -> {{"market":"Match Result","selection":"Draw"}}; "no corners" -> the corners markets with no selection. This is different from "markets", which only lists the bet types to include. For "refine" return the whole list that should now apply (the on-screen list plus the new ones; an empty list clears it).
- "max_per_market": integer 1-10, the most games any one kind of bet may be used on ("no market more than twice" -> 2, "every game a different market" -> 1, "mix the markets more" -> 2). All goal over/under lines count as one kind. The builder keeps this limit even if the slip comes out shorter. Use 0 on "refine" to remove the limit. Omit when they don't mention repeats.
- "value": true when they want value picks: "best value", "value bets", "good odds for the chance", "where the bookies are wrong". The builder then only uses picks our model rates better than their bookmaker price. Use false on "refine" to turn it off.
- "style": "accumulator" for a long mixed slip of many short, likely legs ("acca", "accumulator", "mixed", "many games", 12 or more games), else omit.
- "summary": one short sentence saying what you set ("12 games from the Premier League on Saturday, goals markets"). For "refine", say what changed.
- "ignored": short strings for anything asked that this can't do (a stake, a guaranteed win, a named player, a price for one single game). Never promise a win; every game is a model estimate.

For "refine": return the FULL settings that should now apply -- start from the current settings and apply the change. Use an empty list to clear markets, leagues or teams.
Only these settings exist. If a message is a mix (a question plus a request), do the request.

{_examples()}

Market names:
{", ".join(market_names())}

League names:
{", ".join(league_names(db)) or "(none loaded)"}"""


def _norm_team(text: str) -> str:
    words = [w for w in re.sub(r"[^a-z0-9 ]+", " ", text.lower()).split() if w not in _TEAM_NOISE]
    return " ".join(_TEAM_WORDS.get(w, w) for w in words)


def _team_index(db: Session, today: dt.date) -> tuple[dict[str, str], set[str]]:
    """``(every name and alias -> the team's name, the names of teams with a scheduled game in the next two
    weeks)``, both keyed on the normalised form."""

    index: dict[str, str] = {}
    for name, aliases in db.execute(select(Team.name, Team.aliases)).all():
        index[_norm_team(name)] = name
        for alias in aliases or []:
            index.setdefault(_norm_team(str(alias)), name)
    start = dt.datetime.combine(today, dt.time.min)
    end = start + dt.timedelta(days=TEAM_WINDOW_DAYS + 1)
    playing = {
        n for (n,) in db.execute(
            select(Team.name).join(Match, or_(Match.home_team_id == Team.id, Match.away_team_id == Team.id))
            .where(Match.status == "SCHEDULED", Match.date >= start, Match.date < end).distinct()
        ).all()
    }
    return index, playing


def resolve_teams(db: Session, names: list, today: dt.date) -> tuple[list[str], list[str], str | None]:
    """Match what the model heard against the real teams: ``(teams with a game coming up, notes for the
    member, a question to ask if a name could be several teams)``. Matches by name, alias, a close spelling,
    or a distinctive part of a name ("Newcastle")."""

    index, playing = _team_index(db, today)
    playing_norm = {_norm_team(n) for n in playing}
    resolved: list[str] = []
    notes: list[str] = []
    for raw in names[: MAX_TEAMS * 2]:
        text = str(raw or "").strip()
        if not text:
            continue
        key = _norm_team(text)
        found = index.get(key)
        if found is None:
            close = difflib.get_close_matches(key, list(index), n=1, cutoff=0.82)
            found = index[close[0]] if close else None
        if found is None and len(key) >= 4:
            part = sorted({index[k] for k in index if key in k.split() or (len(key) >= 5 and key in k)})
            if len(part) > 1:
                # More than one team fits: only the ones playing soon count; still several means ask.
                soon = [n for n in part if _norm_team(n) in playing_norm]
                part = soon or part
            if len(part) == 1:
                found = part[0]
            elif len(part) > 1:
                return [], notes, "Which team do you mean by \"%s\": %s?" % (text[:30], ", ".join(part[:4]))
        if found is None:
            notes.append(f"I couldn't find a team called {text[:40]}.")
            continue
        if _norm_team(found) not in playing_norm:
            notes.append(f"{found} has no games in the next {TEAM_WINDOW_DAYS} days.")
            continue
        if found not in resolved:
            resolved.append(found)
    return resolved[:MAX_TEAMS], notes, None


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


def _day(value: object) -> dt.date | None:
    if not isinstance(value, str):
        return None
    try:
        return dt.date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def _dates(raw: dict, today: dt.date, notes: list[str]) -> dict:
    """A single day, a span, or a loose number of days -- clamped to the days games exist for."""

    last = today + dt.timedelta(days=MAX_DAYS_AHEAD)
    start = _day(raw.get("date_from")) or _day(raw.get("date"))
    end = _day(raw.get("date_to")) or start
    if start is not None and end is not None:
        if end < start:
            start, end = end, start
        if end < today:
            notes.append("That date has passed; showing games from today.")
            start = end = today
        start, end = max(start, today), max(end, today)
        if start > last:
            notes.append(f"Only games in the next {MAX_DAYS_AHEAD} days are available.")
        else:
            if end > last:
                notes.append(f"Only games in the next {MAX_DAYS_AHEAD} days are available.")
                end = last
            return {"date_from": start.isoformat(), "date_to": end.isoformat()}
    span = _num(raw.get("days_ahead"))
    if span is not None:
        return {"days_ahead": max(1, min(MAX_DAYS_AHEAD, int(round(span))))}
    return {}


def _clean_text(value: object, limit: int) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def sanitise(raw: dict, db: Session, today: dt.date, current: dict | None = None) -> SlipRequest:
    """Turn whatever the model returned into settings the form accepts. Every field is optional; anything
    outside what the form allows is dropped, names are matched against real markets, leagues and teams, and a
    request that can't become a slip is turned into a question or a plain reply instead of an empty search."""

    notes: list[str] = []
    criteria: dict = {}
    intent = str(raw.get("intent") or "").strip().lower()
    if intent not in INTENTS:
        intent = ""
    reply = _clean_text(raw.get("reply"), 240) or None
    summary = _clean_text(raw.get("summary"), 200)

    # A follow-up works from what is on screen (checked like everything else), changed by what was said.
    base = _clean_current(current, db, today) if current else {}
    if not base and intent in ("refine", "again"):
        intent = "build" if intent == "refine" else "question"
        if intent == "question":
            reply = reply or "There's no slip yet to repeat. Tell me what you'd like, e.g. \"10 likely games from the Premier League\"."

    def present(key: str) -> bool:
        return raw.get(key) is not None

    if intent == "again":
        return SlipRequest(criteria=base, summary=summary or "Same settings, different games.", intent="again")
    extra = _num(raw.get("add_games"))
    if intent == "refine" and base and extra is not None and extra >= 1:
        n = max(1, min(MAX_LEGS, int(round(extra))))
        return SlipRequest(criteria=base, summary=summary or f"Adding {n} more game{'s' if n != 1 else ''}.",
                           intent="refine", add_games=n)
    if intent in ("question", "other"):
        for item in (raw.get("ignored") or []) if isinstance(raw.get("ignored"), list) else []:
            if _clean_text(item, 120):
                notes.append(f"Can't do: {_clean_text(item, 120)}")
        return SlipRequest(
            criteria={}, summary="", notes=notes[:4], intent=intent,
            reply=reply or "I can build a slip for you. Tell me how many games, which leagues or teams, and which day.",
        )

    carry = base if intent == "refine" else {}
    criteria.update({k: v for k, v in carry.items()})

    if present("max_legs"):
        legs = _num(raw.get("max_legs"))
        if legs is not None:
            criteria["max_legs"] = max(1, min(MAX_LEGS, int(round(legs))))
            if int(round(legs)) > MAX_LEGS:
                notes.append(f"Slips are limited to {MAX_LEGS} games.")

    if present("min_probability"):
        floor = _num(raw.get("min_probability"))
        if floor is not None:
            floor = floor / 100 if floor > 1 else floor
            criteria["min_probability"] = round(max(MIN_FLOOR, min(MAX_FLOOR, floor)), 2)

    if present("target_odds"):
        odds = _num(raw.get("target_odds"))
        if odds is not None and odds >= MIN_TARGET_ODDS:
            criteria["target_odds"] = round(min(odds, MAX_TARGET_ODDS), 2)
            if odds > MAX_TARGET_ODDS:
                notes.append(f"Slips are limited to {MAX_TARGET_ODDS:g} odds.")
        else:
            criteria.pop("target_odds", None)  # "refine" with no target, or one too small to mean a slip price

    if raw.get("value") is True or str(raw.get("value")).lower() == "true":
        criteria["prefer_value"] = True
    elif intent == "refine" and raw.get("value") is not None:
        criteria.pop("prefer_value", None)

    if present("max_per_market"):
        limit = _num(raw.get("max_per_market"))
        if limit is not None and limit >= 1:
            criteria["max_per_kind"] = max(1, min(MAX_PER_KIND, int(round(limit))))
        elif limit is not None:
            criteria.pop("max_per_kind", None)  # 0 clears the limit

    if "avoid" in raw and isinstance(raw.get("avoid"), list):
        avoid = _clean_avoid(raw["avoid"], notes)
        if avoid:
            criteria["avoid"] = avoid
        else:
            criteria.pop("avoid", None)  # an empty list clears them

    if "markets" in raw and isinstance(raw.get("markets"), list):
        markets: list[str] = []
        for item in raw["markets"][: MAX_MARKETS * 2]:
            name = _match_name(item, market_names())
            if name and name not in markets:
                markets.append(name)
            elif not name:
                notes.append(f"Skipped a bet type we don't price: {str(item)[:40]}.")
        if markets:
            criteria["markets"] = markets[:MAX_MARKETS]
        else:
            criteria.pop("markets", None)

    if "leagues" in raw and isinstance(raw.get("leagues"), list):
        leagues: list[str] = []
        known = league_names(db)
        for item in raw["leagues"]:
            name = _match_name(item, known)
            if name and name not in leagues:
                leagues.append(name)
            elif not name:
                notes.append(f"We don't have the league {str(item)[:40]}.")
        if leagues:
            criteria["leagues"] = leagues
        else:
            criteria.pop("leagues", None)

    if "teams" in raw and isinstance(raw.get("teams"), list):
        teams, team_notes, question = resolve_teams(db, raw["teams"], today)
        notes.extend(team_notes)
        if question:
            return SlipRequest(criteria={}, summary="", notes=notes[:4], intent="question", reply=question)
        if teams:
            criteria["teams"] = teams
        else:
            criteria.pop("teams", None)
            if raw["teams"] and team_notes and intent != "refine":
                return SlipRequest(
                    criteria={}, summary="", notes=notes[:4], intent="question",
                    reply="I couldn't find upcoming games for those teams. Try another team, or ask for a league and day instead.",
                )

    if any(present(k) for k in ("date_from", "date_to", "date", "days_ahead")):
        when = _dates(raw, today, notes)
        if when:
            for k in ("date_from", "date_to", "days_ahead"):
                criteria.pop(k, None)
            criteria.update(when)

    if raw.get("style") == "accumulator":
        criteria["style"] = "accumulator"
    elif intent == "refine" and "style" in raw:
        criteria.pop("style", None)  # the person moved away from a mixed accumulator

    for item in (raw.get("ignored") or []) if isinstance(raw.get("ignored"), list) else []:
        text = _clean_text(item, 120)
        if text:
            notes.append(f"Can't do: {text}")

    if not criteria:
        # Nothing usable was read out of it: ask instead of running an empty search.
        return SlipRequest(
            criteria={}, summary="", notes=notes[:4], intent="question",
            reply=reply or "I'm not sure what slip you want. Tell me how many games, which leagues or teams, and which day.",
        )
    return SlipRequest(criteria=criteria, summary=summary, notes=notes[:6], intent=intent or "build")


def _clean_current(current: dict | None, db: Session, today: dt.date) -> dict:
    """The settings the member has on screen, in the shape the builder takes. Anything unrecognised is dropped;
    this is data from the browser, so it is checked like the model's reply."""

    if not isinstance(current, dict):
        return {}
    out: dict = {}
    legs = _num(current.get("max_legs"))
    if legs is not None:
        out["max_legs"] = max(1, min(MAX_LEGS, int(round(legs))))
    floor = _num(current.get("min_probability"))
    if floor is not None:
        out["min_probability"] = round(max(MIN_FLOOR, min(MAX_FLOOR, floor)), 2)
    odds = _num(current.get("target_odds"))
    if odds is not None and odds >= MIN_TARGET_ODDS:
        out["target_odds"] = round(min(odds, MAX_TARGET_ODDS), 2)
    markets = [m for m in (_match_name(x, market_names()) for x in (current.get("markets") or [])) if m]
    if markets:
        out["markets"] = list(dict.fromkeys(markets))[:MAX_MARKETS]
    known = league_names(db)
    leagues = [m for m in (_match_name(x, known) for x in (current.get("leagues") or [])) if m]
    if leagues:
        out["leagues"] = list(dict.fromkeys(leagues))
    index, _ = _team_index(db, today)
    teams = [index[k] for k in (_norm_team(str(x)) for x in (current.get("teams") or [])) if k in index]
    if teams:
        out["teams"] = list(dict.fromkeys(teams))[:MAX_TEAMS]
    when = _dates(
        {"date_from": str(current.get("date_from") or ""), "date_to": str(current.get("date_to") or ""),
         "days_ahead": current.get("days_ahead")}, today, [],
    )
    out.update(when)
    avoid = _clean_avoid(current.get("avoid"))
    if avoid:
        out["avoid"] = avoid
    if current.get("prefer_value") is True:
        out["prefer_value"] = True
    limit = _num(current.get("max_per_kind"))
    if limit is not None and limit >= 1:
        out["max_per_kind"] = max(1, min(MAX_PER_KIND, int(round(limit))))
    if current.get("style") == "accumulator":
        out["style"] = "accumulator"
    return out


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
# Claude calls made for the slip assistant and the pick explainer are counted under their own kind, so they have
# their own per-user limit and don't use up Guda's smart-mode allowance; the site-wide ceiling
# (assistant_agent_daily_total) still counts both together, so the day's Claude bill has one cap.
CLAUDE_USAGE_KIND = "slip"
SMART_MODE_USAGE_KIND = "agent"
CLAUDE_MAX_TOKENS = 2000  # room for low-effort thinking plus the full reply shape; only used tokens are billed


def _nullable(schema: dict) -> dict:
    return {"anyOf": [schema, {"type": "null"}]}


_STRINGS = {"type": "array", "items": {"type": "string"}}
# The shape every reply must have, enforced by Claude's structured outputs (a reply that doesn't fit can't come
# back). Every key is present; null means "the request doesn't say" -- exactly how sanitise() reads a missing key.
# Values are still checked by sanitise(): the schema guarantees the shape, not that a market or team is real.
SLIP_REPLY_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "intent": {"type": "string", "enum": list(INTENTS)},
        "reply": _nullable({"type": "string"}),
        "max_legs": _nullable({"type": "integer"}),
        "add_games": _nullable({"type": "integer"}),
        "min_probability": _nullable({"type": "number"}),
        "target_odds": _nullable({"type": "number"}),
        "value": _nullable({"type": "boolean"}),
        "max_per_market": _nullable({"type": "integer"}),
        "markets": _nullable(_STRINGS),
        "leagues": _nullable(_STRINGS),
        "teams": _nullable(_STRINGS),
        "avoid": _nullable({"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "properties": {"market": {"type": "string"}, "selection": _nullable({"type": "string"})},
            "required": ["market", "selection"],
        }}),
        "date_from": _nullable({"type": "string"}),
        "date_to": _nullable({"type": "string"}),
        "days_ahead": _nullable({"type": "integer"}),
        "style": _nullable({"type": "string", "enum": ["accumulator"]}),
        "summary": {"type": "string"},
        "ignored": _nullable(_STRINGS),
    },
    "required": ["intent", "reply", "max_legs", "add_games", "min_probability", "target_odds", "value",
                 "max_per_market", "markets", "leagues", "teams", "avoid", "date_from", "date_to", "days_ahead", "style", "summary", "ignored"],
}

# A repeat of a recent identical request (same words, same slip on screen, same day) is answered from memory: the
# example chips especially are tapped by many members, and each reading costs a call.
REQUEST_CACHE_SECONDS = 600
REQUEST_CACHE_SIZE = 512
_recent: dict[tuple[str, ...], tuple[float, "SlipRequest"]] = {}
_recent_lock = threading.Lock()


def _cache_key(db: Session, text: str, current: dict | None, today: dt.date) -> tuple[str, ...]:
    """Same words, same slip on screen, same day -- and the same providers and models, so a settings change is
    never answered from before it."""
    values = app_settings.all_values(db)
    setup = json.dumps([list(_order(db)), _claude_model(db), str(values.get("assistant_llm_model") or "")])
    return (" ".join(text.lower().split()), json.dumps(current or {}, sort_keys=True, default=str), today.isoformat(),
            setup)


def _cached(key: tuple[str, ...]) -> "SlipRequest | None":
    with _recent_lock:
        hit = _recent.get(key)
        if hit is None:
            return None
        if hit[0] < time.monotonic():
            _recent.pop(key, None)
            return None
        return hit[1]


def _remember(key: tuple[str, ...], result: "SlipRequest") -> None:
    with _recent_lock:
        if len(_recent) >= REQUEST_CACHE_SIZE:
            for old in sorted(_recent, key=lambda k: _recent[k][0])[: REQUEST_CACHE_SIZE // 4]:
                _recent.pop(old, None)
        _recent[key] = (time.monotonic() + REQUEST_CACHE_SECONDS, result)


def clear_request_cache() -> None:
    with _recent_lock:
        _recent.clear()
DEFAULT_CLAUDE_MODEL = "claude-haiku-5-5"


def _order(db: Session) -> tuple[str, ...]:
    return PROVIDER_ORDERS.get(str(app_settings.get_value(db, "slip_assistant_provider") or ""),
                               PROVIDER_ORDERS["gemini_then_claude"])


def _claude_ready(db: Session) -> bool:
    """Claude is usable once an Anthropic key is saved. Guda's "Smart mode" does NOT have to be on: that switch
    makes Claude answer every chat question, which is a separate (and much larger) spend."""

    from app.assistant import agent

    return agent.anthropic is not None and bool(app_settings.get_value(db, "assistant_agent_api_key"))


def _claude_model(db: Session) -> str:
    return str(
        app_settings.get_value(db, "slip_assistant_claude_model")
        or app_settings.get_value(db, "assistant_agent_model")
        or DEFAULT_CLAUDE_MODEL
    )


def _usage_count(db: Session, *where) -> int:
    return db.execute(select(func.count(AssistantUsage.id)).where(*where)).scalar_one()


def claude_user_allowance_left(db: Session, user_id: int, now: dt.datetime) -> bool:
    """This member's own daily allowance for Claude-read requests (Settings: "Slip assistant: Claude requests per
    user per day"), counted from AssistantUsage over 24 hours."""

    if is_superadmin(db, user_id):
        return True
    per_user = int(app_settings.get_value(db, "slip_assistant_claude_daily_per_user") or 0)
    return _usage_count(db, AssistantUsage.user_id == user_id, AssistantUsage.kind == CLAUDE_USAGE_KIND,
                        AssistantUsage.created_at >= now - dt.timedelta(hours=24)) < per_user


def claude_site_ceiling_ok(db: Session, now: dt.datetime) -> bool:
    """The site-wide ceiling, shared with Guda's smart mode so there is one cap on the day's Claude calls."""

    site_cap = int(app_settings.get_value(db, "assistant_agent_daily_total") or 0)
    both = (CLAUDE_USAGE_KIND, SMART_MODE_USAGE_KIND)
    return _usage_count(db, AssistantUsage.kind.in_(both), AssistantUsage.created_at >= now - dt.timedelta(hours=24)) < site_cap


def claude_within_limits(db: Session, user_id: int, now: dt.datetime) -> bool:
    if is_superadmin(db, user_id):
        return True
    return claude_user_allowance_left(db, user_id, now) and claude_site_ceiling_ok(db, now)


def _ready(db: Session, provider: str) -> bool:
    return llm.is_enabled(db) if provider == "gemini" else _claude_ready(db)


def is_available(db: Session) -> bool:
    return any(_ready(db, p) for p in _order(db))


def has_allowance(db: Session, user_id: int, now: dt.datetime | None = None) -> bool:
    """Whether at least one provider that is set up still has an allowance for this member. Each provider has
    its own: Gemini's is the chat AI allowance, Claude's is the slip assistant's own."""

    now = now or utcnow()
    for provider in _order(db):
        if not _ready(db, provider):
            continue
        if provider == "gemini" and llm_quota_left(db, user_id):
            return True
        if provider == "claude" and claude_within_limits(db, user_id, now):
            return True
    return False


def _ask_claude(
    db: Session, system_prompt: str | tuple[str, str], text: str, user_id: int, now: dt.datetime,
    errors: list[str] | None = None, enforce_limits: bool = True, *, schema: dict | None = None,
) -> str | None:
    """Claude's reading of the request, or ``None``. Held to the member's own Claude allowance for these requests
    and the shared site-wide ceiling, and counted before the call is made.

    ``system_prompt`` as (static, dynamic) caches the static part (prompt caching: the rules, examples and lists
    cost about a tenth after the first request in five minutes). With ``schema`` the reply is constrained to that
    JSON shape (structured outputs). Effort is low: reading a request is a light job. A model or SDK that rejects
    any of these gets the same request without them, so an admin's model choice can never break the assistant."""

    from app.assistant import agent

    def refuse(why: str) -> None:
        if errors is not None:
            errors.append(f"Claude: {why}")
        return None

    if not _claude_ready(db):
        return refuse("no Anthropic key is saved (Settings -> AI assistant -> Anthropic API key).")
    if enforce_limits and not claude_user_allowance_left(db, user_id, now):
        return refuse("this member's daily allowance is used up (Settings -> 'Slip assistant: Claude requests per user per day').")
    if not is_superadmin(db, user_id) and not claude_site_ceiling_ok(db, now):
        return refuse("the site-wide daily ceiling is reached (Settings -> 'Smart-mode questions per day, whole site').")
    db.add(AssistantUsage(user_id=user_id, kind=CLAUDE_USAGE_KIND, created_at=now))
    db.commit()
    values = app_settings.all_values(db)
    model = _claude_model(db)
    if isinstance(system_prompt, tuple):
        static, dynamic = system_prompt
        system: str | list[dict] = [
            {"type": "text", "text": static, "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": dynamic},
        ]
    else:
        system = system_prompt
    base = dict(model=model, max_tokens=CLAUDE_MAX_TOKENS, system=system, messages=[{"role": "user", "content": text}])
    output_config: dict = {"effort": "low"}
    if schema is not None:
        output_config["format"] = {"type": "json_schema", "schema": schema}
    rejected = (TypeError,) + ((agent.anthropic.BadRequestError,) if agent.anthropic is not None else ())
    try:
        client = agent._client(values)
        try:
            response = agent._create(client, **base, output_config=output_config)
        except rejected as exc:
            # An older model or SDK without effort / structured outputs: the same request, plainly.
            logger.warning("slip assistant: Claude rejected output_config (%s); retrying without it", exc)
            response = agent._create(client, **base)
    except Exception as exc:  # noqa: BLE001 -- the assistant must never take the page down
        logger.warning("slip assistant: Claude call failed (%s: %s)", type(exc).__name__, exc)
        if errors is not None:
            errors.append(f"Claude ({model}): {type(exc).__name__}: {str(exc)[:160]}")
        return None
    if getattr(response, "stop_reason", None) == "refusal":
        if errors is not None:
            errors.append(f"Claude ({model}): declined the request")
        return None
    usage = getattr(response, "usage", None)
    if usage is not None:
        logger.info("slip assistant: Claude %s cache_read=%s cache_write=%s input=%s", model,
                    getattr(usage, "cache_read_input_tokens", None), getattr(usage, "cache_creation_input_tokens", None),
                    getattr(usage, "input_tokens", None))
    return agent._text_of(response.content) or None


def understand(
    db: Session, text: str, *, user_id: int, now: dt.datetime | None = None, errors: list[str] | None = None,
    current: dict | None = None, enforce_limits: bool = True,
) -> SlipRequest | None:
    """The settings a request asks for, or ``None`` when no configured
    provider could read it (off, over a daily allowance, a slow or garbled
    reply). Providers are tried in the admin's order; the first reply that
    parses wins. Each call is counted before it is made: a slow or failed one
    has been paid for.

    ``current`` is the slip on the member's screen, when there is one, so a
    follow-up ("make it safer", "drop Arsenal", "another one") can change it.
    ``enforce_limits=False`` skips the per-member daily allowances (for the
    admin's own scoring run); usage is still counted and the site-wide ceiling
    still applies. Every ``None`` comes with its reason in ``errors``."""

    def refuse(why: str) -> None:
        if errors is not None:
            errors.append(why)
        return None

    text = (text or "").strip()[:MAX_REQUEST_LENGTH]
    if not text:
        return refuse("the request was empty")
    if not is_available(db):
        return refuse("no AI provider is set up for the slip assistant (Settings -> AI assistant)")
    now = now or utcnow()
    current = _clean_current(current, db, now.date()) or None
    key = _cache_key(db, text, current, now.date())
    # A scoring run (enforce_limits=False) always asks the model: it is measuring the model, not the cache.
    if enforce_limits and has_allowance(db, user_id, now):
        hit = _cached(key)
        if hit is not None:
            return dc_replace(hit, provider="cache", ms=0)
    parts = _prompt_parts(db, now.date(), current)
    system_prompt = f"{parts[0]}\n\n{parts[1]}"
    for provider in _order(db):
        if not _ready(db, provider):
            continue
        started = time.monotonic()
        if provider == "gemini":
            if enforce_limits and not llm_quota_left(db, user_id):
                if errors is not None:
                    errors.append("Gemini: this member's daily allowance is used up (Settings -> 'AI replies per user per day').")
                continue
            db.add(AssistantUsage(user_id=user_id, kind=LLM_USAGE_KIND, created_at=now))
            db.commit()
            reply = llm.ask_json(db, system_prompt, text, errors=errors)
        else:
            reply = _ask_claude(db, parts, text, user_id, now, errors, enforce_limits, schema=SLIP_REPLY_SCHEMA)
        raw = _parse_json(reply) if reply else None
        if raw is not None:
            result = sanitise(raw, db, now.date(), current)
            result.provider, result.ms = provider, int((time.monotonic() - started) * 1000)
            if enforce_limits and result.intent in ("build", "refine", "again"):
                _remember(key, result)
            return result
        logger.warning("slip assistant: %s gave no usable reply (%.120s)", provider, reply or "")
        if reply and errors is not None:
            errors.append(f"{provider}: replied, but not with JSON settings: {reply[:120]!r}")
    return None
