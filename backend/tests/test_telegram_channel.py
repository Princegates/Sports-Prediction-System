"""The Telegram channel bot (app.telegram_channel): the home page's free picks posted once when a set goes up, its
results once every game is over, nothing when it is off -- and never the token in an error."""

from __future__ import annotations

import datetime as dt

import httpx
import pytest
from fastapi.testclient import TestClient

from app import app_settings, telegram_channel
from app.db.models import PublicFreePickSet, TelegramPost
from app.main import app
from app.timeutil import utcnow
from tests.test_admin_hardening import _headers, _make_user
from tests.test_public_pages_api import _match, _predict, _team

client = TestClient(app)
TOKEN = "123456:secret-token-value"


class FakeTelegram:
    """Stands in for api.telegram.org: records what was sent and answers like Telegram does."""

    def __init__(self, status=200, body=None, error=None):
        self.sent: list[dict] = []
        self.urls: list[str] = []
        self.status, self.body, self.error = status, body, error

    def __call__(self, url, json=None, timeout=None):
        self.urls.append(url)
        if self.error is not None:
            raise self.error
        self.sent.append(json)
        body = self.body if self.body is not None else {"ok": True, "result": {"message_id": 100 + len(self.sent)}}
        return httpx.Response(self.status, json=body, request=httpx.Request("POST", url))


@pytest.fixture()
def telegram(monkeypatch):
    fake = FakeTelegram()
    monkeypatch.setattr(telegram_channel.httpx, "post", fake)
    return fake


@pytest.fixture()
def bot_on(db_session):
    app_settings.set_values(db_session, {
        "telegram_enabled": True, "telegram_bot_token": TOKEN, "telegram_channel": "@soccaintel",
        "public_site_url": "https://soccaintel.com",
    })


@pytest.fixture()
def three_games(db_session):
    a, b, c, d, e, f = (_team(db_session, n) for n in ("Arsenal", "Chelsea", "Everton", "Fulham", "Leeds", "Burnley"))
    games = [_match(db_session, a, b, hours=2), _match(db_session, c, d, hours=4), _match(db_session, e, f, hours=6)]
    for m in games:
        _predict(db_session, m, confidence="HIGH", prob=0.7, over15=0.8)
    return games


def _finish(db, games, score=(2, 0)):
    for m in games:
        m.status, (m.home_score, m.away_score) = "FINISHED", score
        m.date = utcnow() - dt.timedelta(hours=2)
    db.commit()


def test_a_new_set_of_free_picks_is_posted_once(db_session, bot_on, three_games, telegram):
    assert telegram_channel.run_once(db_session) == [f"free_picks:{db_session.query(PublicFreePickSet).one().id}"]
    (message,) = telegram.sent
    assert message["chat_id"] == "@soccaintel" and message["parse_mode"] == "HTML"
    text = message["text"]
    assert "Free picks" in text and "Arsenal vs Chelsea" in text and "Everton vs Fulham" in text
    assert "70% likely" in text or "80% likely" in text
    assert "https://soccaintel.com" in text and "18+" in text
    assert telegram.urls[0] == f"https://api.telegram.org/bot{TOKEN}/sendMessage"

    # Running again (every 10 minutes) posts nothing new.
    assert telegram_channel.run_once(db_session) == []
    assert len(telegram.sent) == 1


def test_results_are_posted_once_every_game_is_over_then_the_next_set(db_session, bot_on, three_games, telegram):
    telegram_channel.run_once(db_session)
    first_set = db_session.query(PublicFreePickSet).one().id

    # Two over, one still to play: no results yet.
    _finish(db_session, three_games[:2])
    assert telegram_channel.run_once(db_session) == []

    # A new game for the next set, and the last game finishes.
    g, h = _team(db_session, "Wolves"), _team(db_session, "Spurs")
    _predict(db_session, _match(db_session, g, h, hours=10), confidence="HIGH", prob=0.75, over15=0.85)
    _finish(db_session, three_games[2:], score=(0, 0))
    posted = telegram_channel.run_once(db_session)
    assert posted[0] == f"results:{first_set}" and posted[1].startswith("free_picks:")
    results = telegram.sent[1]["text"]
    assert "How our free picks did" in results and "Arsenal vs Chelsea 2-0" in results
    assert "✅" in results and " won.</b>" in results

    # Each post once.
    assert telegram_channel.run_once(db_session) == []
    kinds = sorted(p.kind for p in db_session.query(TelegramPost).all())
    assert kinds == ["free_picks", "free_picks", "results"]


def test_results_still_go_out_when_a_visitor_already_swapped_in_the_next_set(db_session, bot_on, three_games, telegram):
    telegram_channel.run_once(db_session)
    first_set = db_session.query(PublicFreePickSet).one().id
    g, h = _team(db_session, "Wolves"), _team(db_session, "Spurs")
    _predict(db_session, _match(db_session, g, h, hours=10), confidence="HIGH", prob=0.75, over15=0.85)
    _finish(db_session, three_games)
    client.get("/api/public/free-picks")  # the home page chooses the next set first
    assert db_session.query(PublicFreePickSet).count() == 2

    posted = telegram_channel.run_once(db_session)
    assert f"results:{first_set}" in posted


def test_a_set_whose_games_have_started_is_not_posted_as_picks(db_session, bot_on, three_games, telegram):
    client.get("/api/public/free-picks")  # chosen before the bot was switched on
    three_games[0].status, three_games[0].date = "LIVE", utcnow() - dt.timedelta(minutes=10)
    db_session.commit()
    assert telegram_channel.run_once(db_session) == []
    assert telegram.sent == []


def test_nothing_is_posted_when_the_bot_is_off_or_not_set_up(db_session, three_games, telegram):
    assert telegram_channel.run_once(db_session) == []
    app_settings.set_values(db_session, {"telegram_enabled": True})
    assert telegram_channel.run_once(db_session) == []  # no token or channel yet
    assert telegram.sent == []


def test_a_failure_says_why_in_plain_words_and_never_shows_the_token(db_session, bot_on, three_games, monkeypatch):
    fake = FakeTelegram(status=400, body={"ok": False, "description": "Bad Request: chat not found"})
    monkeypatch.setattr(telegram_channel.httpx, "post", fake)
    ok, detail = telegram_channel.send_test(db_session)
    assert not ok and "Channel not found" in detail and TOKEN not in detail

    down = FakeTelegram(error=httpx.ConnectError(f"failed to reach https://api.telegram.org/bot{TOKEN}/sendMessage"))
    monkeypatch.setattr(telegram_channel.httpx, "post", down)
    ok, detail = telegram_channel.send_test(db_session)
    assert not ok and TOKEN not in detail and "Couldn't reach Telegram" in detail

    # The loop logs and carries on; nothing is recorded as posted, so it is tried again next time.
    assert telegram_channel.run_safely(db_session) == telegram_channel.RUN_INTERVAL_SECONDS
    assert db_session.query(TelegramPost).count() == 0


def test_the_settings_test_button_is_for_the_superadmin_only(db_session, bot_on, telegram):
    admin = _make_user(db_session, "boss@example.com", role="superadmin")
    member = _make_user(db_session, "member@example.com")
    response = client.post("/api/admin/settings/test-telegram", headers=_headers(admin))
    assert response.status_code == 200 and response.json() == {"ok": True, "detail": "Sent to @soccaintel."}
    assert "connected to this channel" in telegram.sent[0]["text"]
    assert client.post("/api/admin/settings/test-telegram", headers=_headers(member)).status_code == 403
    # The token is a secret: written, never read back.
    values = client.get("/api/admin/settings", headers=_headers(admin)).json()["values"]
    assert values.get("telegram_bot_token") != TOKEN


@pytest.mark.parametrize("saved, link", [
    ("@soccaintel", "https://t.me/soccaintel"),
    ("soccaintel", "https://t.me/soccaintel"),
    ("https://t.me/Socca_Intel/", "https://t.me/Socca_Intel"),
    ("-1001234567890", ""),  # a private channel's id has no public link
    ("", ""),
])
def test_the_site_links_to_the_channel_the_bot_posts_in(db_session, saved, link):
    """The "Join our Telegram channel" buttons read the channel saved for the bot -- no second setting to keep in
    step -- and show nothing for a private channel."""

    app_settings.set_values(db_session, {"telegram_channel": saved})
    assert client.get("/api/public/branding").json()["telegram_channel_url"] == link
