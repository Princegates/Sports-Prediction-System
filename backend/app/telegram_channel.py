"""The Telegram channel bot: posts the home page's free picks to a channel when a new set goes up, and how they
did once all their games are over -- each with a link back to the site. Admin -> Settings -> Telegram channel.

Only the free picks every visitor can already see on the home page are posted (routes_public.free_picks), so the
channel gives nothing away that members pay for. Each set is announced once and its results posted once
(models.TelegramPost), and the results are worked out from the set's own record -- so a visitor loading the home
page, which swaps in the next set once the last one is over, can't make a result post go missing.

Sending is best-effort: a failure is logged and tried again on the next run, and it never touches the site. The
token is part of the Telegram API's address, so errors are logged without it.
"""

from __future__ import annotations

import datetime as dt
import html
import logging
from dataclasses import dataclass

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app import app_settings
from app.db.models import Match, PublicFreePickSet, TelegramPost
from app.timeutil import utcnow

logger = logging.getLogger(__name__)

API_BASE = "https://api.telegram.org"
RUN_INTERVAL_SECONDS = 600  # every 10 minutes: a new set or a finished one is posted within that
SEND_TIMEOUT_SECONDS = 15.0
DEFAULT_SITE = "https://soccaintel.com"
# Sets older than this are never announced or settled late (a bot switched on today doesn't post last month).
LOOK_BACK = dt.timedelta(days=4)

_STATUS_MARK = {"won": "✅", "lost": "❌", "void": "➖"}


@dataclass(frozen=True)
class Config:
    token: str
    channel: str
    site: str


class TelegramError(RuntimeError):
    """Telegram said no (a wrong token, a channel the bot can't post in), in words safe to show an admin."""


def config(db: Session) -> Config | None:
    """The saved bot settings, or None when the bot is off or not set up."""

    token = str(app_settings.get_value(db, "telegram_bot_token") or "").strip()
    channel = str(app_settings.get_value(db, "telegram_channel") or "").strip()
    if not (token and channel):
        return None
    site = str(app_settings.get_value(db, "public_site_url") or "").strip().rstrip("/") or DEFAULT_SITE
    return Config(token=token, channel=channel, site=site)


def is_enabled(db: Session) -> bool:
    return bool(app_settings.get_value(db, "telegram_enabled"))


def send(cfg: Config, text: str) -> int | None:
    """Post ``text`` (Telegram HTML) to the channel. Returns the message id. Raises TelegramError, never with the
    token in it."""

    try:
        response = httpx.post(
            f"{API_BASE}/bot{cfg.token}/sendMessage",
            json={"chat_id": cfg.channel, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=SEND_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        # The exception's own text carries the request URL, and with it the token: name the kind only.
        raise TelegramError(f"Couldn't reach Telegram ({type(exc).__name__}).") from None
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code != 200 or not body.get("ok"):
        description = str(body.get("description") or f"HTTP {response.status_code}")
        if response.status_code == 401:
            description = "The bot token was rejected. Copy it again from @BotFather."
        elif "chat not found" in description.lower():
            description = "Channel not found. Check the @username, and that the bot has been added to it."
        elif "not enough rights" in description.lower() or response.status_code == 403:
            description = "The bot can't post in this channel. Make it an admin of the channel with permission to post."
        raise TelegramError(description)
    return (body.get("result") or {}).get("message_id")


# --- the posts -----------------------------------------------------------------------------------------------------


def _kickoff(value: str | dt.datetime) -> str:
    when = value if isinstance(value, dt.datetime) else dt.datetime.fromisoformat(str(value))
    return when.strftime("%a %d %b, %H:%M GMT")


def _matches(db: Session, picks: list[dict]) -> dict[int, Match]:
    ids = [p["match_id"] for p in picks]
    return {
        m.id: m
        for m in db.execute(
            select(Match).where(Match.id.in_(ids)).options(selectinload(Match.home_team), selectinload(Match.away_team))
        ).scalars()
    }


def _title(match: Match | None) -> str:
    if match is None:
        return "?"
    return f"{match.home_team.name} vs {match.away_team.name}"


def picks_message(picks: list[dict], matches: dict[int, Match], site: str) -> str:
    e = html.escape
    lines = ["⚽ <b>Free picks from Socca Intelligence</b>", ""]
    for i, pick in enumerate(picks, 1):
        match = matches.get(pick["match_id"])
        league = f" · {e(match.league)}" if match is not None and match.league else ""
        lines.append(f"{i}. <b>{e(_title(match))}</b>{league}")
        lines.append(f"   {_kickoff(pick['kickoff'])}")
        lines.append(f"   👉 {e(pick['label'])} · {round(float(pick['probability']) * 100)}% likely")
        lines.append("")
    lines.append("Our model's chances, not a promise -- every call is graded against the real score, wins and "
                 "losses alike.")
    lines.append(f"More picks and AI-built slips: {e(site)}")
    lines.append("18+ · Play responsibly.")
    return "\n".join(lines)


def results_message(picks: list[dict], matches: dict[int, Match], states: list[str], site: str) -> str:
    e = html.escape
    lines = ["📊 <b>How our free picks did</b>", ""]
    for pick, status in zip(picks, states):
        match = matches.get(pick["match_id"])
        score = ""
        if match is not None and match.home_score is not None and match.away_score is not None:
            score = f" {match.home_score}-{match.away_score}"
        note = " (not played)" if status == "void" else ""
        lines.append(f"{_STATUS_MARK.get(status, '•')} {e(_title(match))}{score} -- {e(pick['label'])}{note}")
    graded = [s for s in states if s in ("won", "lost")]
    won = sum(1 for s in graded if s == "won")
    lines.append("")
    if graded:
        lines.append(f"<b>{won} of {len(graded)} won.</b>")
    lines.append(f"The next free picks are on {e(site)} now.")
    lines.append("18+ · Play responsibly.")
    return "\n".join(lines)


# --- the loop ------------------------------------------------------------------------------------------------------


def _posted(db: Session, kind: str, ref_id: int) -> bool:
    return db.execute(
        select(TelegramPost.id).where(TelegramPost.kind == kind, TelegramPost.ref_id == ref_id)
    ).first() is not None


def _record(db: Session, kind: str, ref_id: int, message_id: int | None) -> None:
    db.add(TelegramPost(kind=kind, ref_id=ref_id, message_id=message_id))
    try:
        db.commit()
    except IntegrityError:  # another process recorded the same post first
        db.rollback()


def run_once(db: Session, *, now: dt.datetime | None = None) -> list[str]:
    """Post whatever is due: the results of every announced set whose games are all over, then the current set if
    it hasn't been announced and has a game still to play. Returns what was posted ("results:<id>",
    "free_picks:<id>"). Nothing when the bot is off or not set up."""

    from app.api.routes_public import _free_pick_state, free_picks  # the home page's own picks and grading

    if not is_enabled(db):
        return []
    cfg = config(db)
    if cfg is None:
        return []
    now = now or utcnow()
    done: list[str] = []

    # Results first, for every announced set still waiting on them (normally just the last one).
    announced = db.execute(
        select(PublicFreePickSet)
        .join(TelegramPost, (TelegramPost.ref_id == PublicFreePickSet.id) & (TelegramPost.kind == "free_picks"))
        .where(PublicFreePickSet.created_at >= now - LOOK_BACK)
        .order_by(PublicFreePickSet.id)
    ).scalars().all()
    for pick_set in announced:
        if _posted(db, "results", pick_set.id) or not pick_set.picks:
            continue
        matches = _matches(db, pick_set.picks)
        states = [_free_pick_state(p, matches.get(p["match_id"]), now) for p in pick_set.picks]
        if not all(over for _, over in states):
            continue
        message_id = send(cfg, results_message(pick_set.picks, matches, [s for s, _ in states], cfg.site))
        _record(db, "results", pick_set.id, message_id)
        done.append(f"results:{pick_set.id}")

    # Then the current set (reading it is what swaps in a fresh one once the last is over).
    free_picks(db, now=now)
    current = db.execute(
        select(PublicFreePickSet).order_by(PublicFreePickSet.created_at.desc(), PublicFreePickSet.id.desc()).limit(1)
    ).scalars().first()
    if current is None or not current.picks or current.created_at < now - LOOK_BACK:
        return done
    if _posted(db, "free_picks", current.id):
        return done
    matches = _matches(db, current.picks)
    states = [_free_pick_state(p, matches.get(p["match_id"]), now) for p in current.picks]
    if not all(status == "upcoming" for status, _ in states):
        # A game has already started: too late to post the set as picks (a bot switched on mid-set waits for
        # the next one). New sets are chosen from games still to play, so they go out as soon as they appear.
        return done
    message_id = send(cfg, picks_message(current.picks, matches, cfg.site))
    _record(db, "free_picks", current.id, message_id)
    done.append(f"free_picks:{current.id}")
    return done


def run_safely(db: Session) -> float:
    """The background loop's step: post what is due, log rather than raise, and say when to look again."""

    try:
        posted = run_once(db)
        if posted:
            logger.info("Telegram channel: posted %s", ", ".join(posted))
    except TelegramError as exc:
        db.rollback()
        logger.warning("Telegram channel: not posted -- %s", exc)
    except Exception:  # noqa: BLE001 -- the channel must never take the loop (or the site) down
        db.rollback()
        logger.warning("Telegram channel: run failed", exc_info=True)
    return RUN_INTERVAL_SECONDS


def send_test(db: Session) -> tuple[bool, str]:
    """For the Settings page's test button: one short message to the saved channel."""

    cfg = config(db)
    if cfg is None:
        return False, "Enter the bot token and the channel, and save, first."
    try:
        send(cfg, f"✅ Socca Intelligence is connected to this channel. Free picks will be posted here.\n{cfg.site}")
    except TelegramError as exc:
        return False, str(exc)
    return True, f"Sent to {cfg.channel}."
