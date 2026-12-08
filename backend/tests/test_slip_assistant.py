"""The slip assistant reads a typed request into form settings. The model
never picks a game, so these tests are about what it is allowed to set."""

from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from app import app_settings
from app.assistant import llm, slip_request
from app.db.models import AssistantUsage, Team
from app.main import app
from app.timeutil import utcnow

client = TestClient(app)
TODAY = dt.date(2026, 12, 1)


@pytest.fixture()
def auth_user(user_no_access):
    return user_no_access


@pytest.fixture()
def leagues(db_session):
    db_session.add_all([Team(name="Arsenal", league="English Premier League"),
                        Team(name="Roma", league="Italian Serie A")])
    db_session.commit()


def _gemini(db):
    app_settings.set_values(db, {"assistant_llm_enabled": True, "assistant_llm_api_key": "g-test"})


def _claude(db):
    app_settings.set_values(db, {"assistant_agent_enabled": True, "assistant_agent_api_key": "sk-ant-test"})


def test_sanitise_keeps_only_what_the_form_allows(db_session, leagues):
    out = slip_request.sanitise({
        "max_legs": 99, "min_probability": 70, "markets": ["both teams to score", "Made Up Market"],
        "leagues": ["english premier league", "Narnia League"], "date": "2026-11-01", "days_ahead": 3,
        "style": "accumulator", "summary": "x", "ignored": ["Arsenal only"], "pick": "Arsenal to win",
    }, db_session, TODAY)
    assert out.criteria == {
        "max_legs": 30, "min_probability": 0.7, "markets": ["Both Teams To Score"],
        "leagues": ["English Premier League"], "date_from": "2026-12-01", "date_to": "2026-12-01", "style": "accumulator",
    }
    joined = " ".join(out.notes)
    assert "Made Up Market" in joined and "Narnia League" in joined and "Arsenal only" in joined


def test_sanitise_clamps_floor_and_span_and_rejects_far_dates(db_session):
    out = slip_request.sanitise({"min_probability": 0.2, "date": "2027-03-01", "days_ahead": 40}, db_session, TODAY)
    assert out.criteria == {"min_probability": 0.5, "days_ahead": 14}
    assert any("next 14 days" in n for n in out.notes)


def test_sanitise_survives_garbage_types(db_session):
    out = slip_request.sanitise({"max_legs": "lots", "markets": "BTTS", "leagues": 5, "ignored": "x"}, db_session, TODAY)
    assert out.criteria == {}


def test_parse_json_tolerates_fences_and_chatter():
    assert slip_request._parse_json('```json\n{"max_legs": 5}\n```') == {"max_legs": 5}
    assert slip_request._parse_json('Sure! {"max_legs": 5} done') == {"max_legs": 5}
    assert slip_request._parse_json("no json here") is None
    assert slip_request._parse_json("[1, 2]") is None


def test_unavailable_when_nothing_is_configured(db_session):
    assert slip_request.is_available(db_session) is False
    assert slip_request.understand(db_session, "5 games", user_id=1) is None


def test_gemini_is_tried_first_and_claude_is_not_called_when_it_works(db_session, auth_user, monkeypatch):
    _gemini(db_session); _claude(db_session)
    monkeypatch.setattr(llm, "ask_json", lambda *a, **k: '{"max_legs": 6, "summary": "six games"}')
    monkeypatch.setattr(slip_request, "_ask_claude", lambda *a, **k: pytest.fail("Claude should not be called"))
    out = slip_request.understand(db_session, "six games", user_id=auth_user.id)
    assert out and out.criteria == {"max_legs": 6} and out.summary == "six games"


def test_claude_is_the_fallback_when_gemini_fails(db_session, auth_user, monkeypatch):
    _gemini(db_session); _claude(db_session)
    monkeypatch.setattr(llm, "ask_json", lambda *a, **k: None)
    monkeypatch.setattr(slip_request, "_ask_claude", lambda *a, **k: '{"max_legs": 4}')
    out = slip_request.understand(db_session, "four games", user_id=auth_user.id)
    assert out and out.criteria == {"max_legs": 4}


def test_unreadable_gemini_reply_falls_back_to_claude(db_session, auth_user, monkeypatch):
    _gemini(db_session); _claude(db_session)
    monkeypatch.setattr(llm, "ask_json", lambda *a, **k: "I think you want some games")
    monkeypatch.setattr(slip_request, "_ask_claude", lambda *a, **k: '{"max_legs": 4}')
    assert slip_request.understand(db_session, "x", user_id=auth_user.id).criteria == {"max_legs": 4}


def test_provider_setting_changes_the_order_and_can_pin_one(db_session, auth_user, monkeypatch):
    _gemini(db_session); _claude(db_session)
    monkeypatch.setattr(llm, "ask_json", lambda *a, **k: '{"max_legs": 1}')
    monkeypatch.setattr(slip_request, "_ask_claude", lambda *a, **k: '{"max_legs": 2}')
    app_settings.set_values(db_session, {"slip_assistant_provider": "claude_then_gemini"})
    assert slip_request.understand(db_session, "x", user_id=auth_user.id).criteria == {"max_legs": 2}
    app_settings.set_values(db_session, {"slip_assistant_provider": "gemini_only"})
    assert slip_request.understand(db_session, "x", user_id=auth_user.id).criteria == {"max_legs": 1}


def test_works_with_only_claude_configured(db_session, auth_user, monkeypatch):
    _claude(db_session)
    monkeypatch.setattr(slip_request, "_ask_claude", lambda *a, **k: '{"max_legs": 3}')
    assert slip_request.is_available(db_session)
    assert slip_request.understand(db_session, "x", user_id=auth_user.id).criteria == {"max_legs": 3}


def test_a_gemini_call_is_counted_before_it_is_made(db_session, auth_user, monkeypatch):
    _gemini(db_session)
    seen = {}
    def fake(db, *a, **k):
        seen["rows"] = db.query(AssistantUsage).filter_by(user_id=auth_user.id, kind="llm").count()
        return None
    monkeypatch.setattr(llm, "ask_json", fake)
    slip_request.understand(db_session, "x", user_id=auth_user.id)
    assert seen["rows"] == 1


def test_over_the_daily_allowance_gets_nothing(db_session, auth_user, monkeypatch):
    _gemini(db_session)
    app_settings.set_values(db_session, {"assistant_llm_daily_per_user": 1})
    db_session.add(AssistantUsage(user_id=auth_user.id, kind="llm", created_at=utcnow()))
    db_session.commit()
    monkeypatch.setattr(llm, "ask_json", lambda *a, **k: pytest.fail("must not be called"))
    assert slip_request.understand(db_session, "x", user_id=auth_user.id) is None


# --- routes ---------------------------------------------------------------------


def test_status_and_route_require_login():
    assert client.get("/api/betcodes/assistant/status").status_code == 401
    assert client.post("/api/betcodes/assistant", json={"text": "x"}).status_code == 401


def test_status_reports_availability(db_session, auth_headers):
    assert client.get("/api/betcodes/assistant/status", headers=auth_headers).json() == {"available": False}
    _gemini(db_session)
    assert client.get("/api/betcodes/assistant/status", headers=auth_headers).json() == {"available": True}


def test_route_when_not_configured_is_503(auth_headers):
    r = client.post("/api/betcodes/assistant", json={"text": "5 games"}, headers=auth_headers)
    assert r.status_code == 503


def test_route_returns_checked_settings_and_does_not_spend_a_generation_run(db_session, auth_headers, leagues, monkeypatch):
    _gemini(db_session)
    monkeypatch.setattr(llm, "ask_json", lambda *a, **k: (
        '{"max_legs": 12, "markets": ["Total Goals 1.5"], "leagues": ["Italian Serie A"], '
        '"style": "accumulator", "summary": "12 goals legs from Serie A"}'))
    r = client.post("/api/betcodes/assistant", json={"text": "12 goals games serie a"}, headers=auth_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["summary"] == "12 goals legs from Serie A"
    assert body["criteria"]["max_legs"] == 12 and body["criteria"]["leagues"] == ["Italian Serie A"]
    assert body["criteria"]["style"] == "accumulator"
    from app.db.models import AIGenerationLog
    assert db_session.query(AIGenerationLog).count() == 0


def test_route_502_when_the_model_replies_with_nothing_usable(db_session, auth_headers, monkeypatch):
    _gemini(db_session)
    monkeypatch.setattr(llm, "ask_json", lambda *a, **k: None)
    assert client.post("/api/betcodes/assistant", json={"text": "x"}, headers=auth_headers).status_code == 502


def test_route_rejects_an_overlong_request(db_session, auth_headers):
    _gemini(db_session)
    assert client.post("/api/betcodes/assistant", json={"text": "a" * 401}, headers=auth_headers).status_code == 422


def _only_a_key(db):
    """Claude set up the way an admin who only wants it for slips would: a key, and Guda's smart mode left OFF."""
    app_settings.set_values(db, {"assistant_agent_api_key": "sk-ant-test"})
    assert not app_settings.get_value(db, "assistant_agent_enabled")


def _fake_claude(monkeypatch, reply='{"max_legs": 7}'):
    from types import SimpleNamespace
    from app.assistant import agent

    sent = {}

    class FakeMessages:
        def create(self, **kw):
            kw.pop("betas", None)
            kw.pop("fallbacks", None)  # Sonnet 5.5 / Opus 5.5 go through the beta endpoint with refusal fallbacks
            sent.update(kw)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=reply)])

    fake = FakeMessages()
    monkeypatch.setattr(agent, "_client", lambda values: SimpleNamespace(messages=fake, beta=SimpleNamespace(messages=fake)))
    return sent


def test_claude_works_with_just_a_key_without_turning_on_gudas_smart_mode(db_session, auth_user, monkeypatch):
    _only_a_key(db_session)
    sent = _fake_claude(monkeypatch)
    assert slip_request.is_available(db_session)
    out = slip_request.understand(db_session, "seven games", user_id=auth_user.id)
    assert out.criteria == {"max_legs": 7}
    system_text = "".join(b["text"] for b in sent["system"]) if isinstance(sent["system"], list) else sent["system"]
    assert sent["messages"] == [{"role": "user", "content": "seven games"}] and "Market names" in system_text
    # Counted under its own kind, not Guda's smart-mode counter.
    assert db_session.query(AssistantUsage).filter_by(user_id=auth_user.id, kind="slip").count() == 1
    assert db_session.query(AssistantUsage).filter_by(kind="agent").count() == 0


def test_the_claude_model_is_its_own_setting_then_smart_modes_then_haiku(db_session, auth_user, monkeypatch):
    _only_a_key(db_session)
    sent = _fake_claude(monkeypatch)
    slip_request.understand(db_session, "x", user_id=auth_user.id)
    assert sent["model"] == "claude-haiku-5-5"

    app_settings.set_values(db_session, {"assistant_agent_model": "claude-sonnet-5-5"})
    slip_request.understand(db_session, "x", user_id=auth_user.id)
    assert sent["model"] == "claude-sonnet-5-5"

    app_settings.set_values(db_session, {"slip_assistant_claude_model": "claude-opus-5-5"})
    slip_request.understand(db_session, "x", user_id=auth_user.id)
    assert sent["model"] == "claude-opus-5-5"


def test_the_members_own_claude_allowance_is_separate_from_gudas_chat_allowance(db_session, auth_user, monkeypatch):
    _only_a_key(db_session)
    _fake_claude(monkeypatch)
    app_settings.set_values(db_session, {"slip_assistant_claude_daily_per_user": 2, "assistant_agent_daily_per_user": 1})
    # Guda's smart-mode allowance (1 a day) is already used up -- it must not stop slip requests.
    db_session.add(AssistantUsage(user_id=auth_user.id, kind="agent", created_at=utcnow()))
    db_session.commit()
    assert slip_request.understand(db_session, "a", user_id=auth_user.id) is not None
    assert slip_request.understand(db_session, "b", user_id=auth_user.id) is not None
    # ...but the slip allowance itself (2) now is.
    assert slip_request.understand(db_session, "c", user_id=auth_user.id) is None


def test_the_site_wide_claude_ceiling_counts_slips_and_guda_together(db_session, auth_user, monkeypatch):
    from app.db.models import User

    _only_a_key(db_session)
    _fake_claude(monkeypatch)
    other = User(email="other@example.com", name="O", password_hash="x", role="user", status="active")
    db_session.add(other)
    db_session.commit()
    app_settings.set_values(db_session, {"assistant_agent_daily_total": 2})
    db_session.add_all([AssistantUsage(user_id=other.id, kind="agent", created_at=utcnow()),
                        AssistantUsage(user_id=other.id, kind="slip", created_at=utcnow())])
    db_session.commit()
    assert slip_request.understand(db_session, "x", user_id=auth_user.id) is None   # 2 of 2 used between them


def _person(db, role):
    from app.db.models import User

    u = User(email=f"{role}@example.com", name=role, password_hash="x", role=role, status="active")
    db.add(u)
    db.commit()
    return u


def test_only_the_super_admin_has_unlimited_ai_requests(db_session, monkeypatch):
    from app.assistant import agent
    from app.assistant.engine import llm_quota_left

    _only_a_key(db_session)
    _fake_claude(monkeypatch)
    app_settings.set_values(db_session, {
        "slip_assistant_claude_daily_per_user": 1, "assistant_llm_daily_per_user": 1,
        "assistant_agent_daily_per_user": 1, "assistant_agent_daily_total": 3,
    })
    boss, admin, member = (_person(db_session, r) for r in ("superadmin", "admin", "user"))
    now = utcnow()
    for u in (boss, admin, member):  # everyone has used their one request of each kind, and the site is at its ceiling
        db_session.add_all([AssistantUsage(user_id=u.id, kind=k, created_at=now) for k in ("slip", "llm", "agent")])
    db_session.commit()

    for u, unlimited in ((boss, True), (admin, False), (member, False)):
        assert llm_quota_left(db_session, u.id) is unlimited
        assert slip_request.claude_within_limits(db_session, u.id, now) is unlimited
        assert agent.within_limits(db_session, u.id, now) is unlimited
        assert slip_request.has_allowance(db_session, u.id, now) is unlimited
    # ...and their requests still go through and are still counted.
    before = db_session.query(AssistantUsage).filter_by(user_id=boss.id, kind="slip").count()
    assert slip_request.understand(db_session, "five games", user_id=boss.id) is not None
    assert db_session.query(AssistantUsage).filter_by(user_id=boss.id, kind="slip").count() == before + 1
    assert slip_request.understand(db_session, "five games", user_id=admin.id) is None


def test_claude_is_not_offered_without_a_key_whatever_smart_mode_says(db_session):
    app_settings.set_values(db_session, {"assistant_agent_enabled": True})
    assert slip_request.is_available(db_session) is False


# --- why a call failed, and surviving a provider that rejects JSON mode -----------


class _Resp:
    def __init__(self, status=200, body=None, text=""):
        self.status_code, self._body, self.text = status, body, text

    def raise_for_status(self):
        import requests
        if self.status_code >= 400:
            err = requests.HTTPError(f"{self.status_code} error")
            err.response = self
            raise err

    def json(self):
        return self._body


def _values(**kw):
    return {"assistant_llm_base_url": "https://x.test/v1", "assistant_llm_api_key": "k",
            "assistant_llm_model": "m", "assistant_llm_timeout": 20.0, **kw}


def _ok(text, finish="stop"):
    return _Resp(200, {"choices": [{"message": {"content": text}, "finish_reason": finish}]})


def test_json_mode_rejected_is_retried_without_it(monkeypatch):
    sent = []

    def fake_post(url, json, headers, timeout):
        sent.append(dict(json))
        return _Resp(400, text="response_format unsupported") if "response_format" in json else _ok('{"max_legs": 3}')

    monkeypatch.setattr(llm.requests, "post", fake_post)
    text, why = llm._call(_values(), "s", "u", max_tokens=100, json_mode=True)
    assert text == '{"max_legs": 3}' and why is None
    assert "response_format" in sent[0] and "response_format" not in sent[1]


def test_call_explains_each_kind_of_failure(monkeypatch):
    monkeypatch.setattr(llm.requests, "post", lambda *a, **k: _Resp(404, text='{"error": "model not found"}'))
    assert "HTTP 404" in llm._call(_values(), "s", "u", max_tokens=10)[1]

    def boom(*a, **k):
        raise llm.requests.Timeout()
    monkeypatch.setattr(llm.requests, "post", boom)
    assert "timed out after 20s" in llm._call(_values(), "s", "u", max_tokens=10)[1]

    monkeypatch.setattr(llm.requests, "post", lambda *a, **k: _ok("", finish="length"))
    why = llm._call(_values(), "s", "u", max_tokens=10)[1]
    assert "empty reply" in why and "ran out of output tokens" in why


def test_ask_json_reports_the_reason_when_asked(db_session, monkeypatch):
    _gemini(db_session)
    monkeypatch.setattr(llm.requests, "post", lambda *a, **k: _Resp(403, text="API key invalid"))
    errors: list[str] = []
    assert llm.ask_json(db_session, "s", "u", errors=errors) is None
    assert len(errors) == 1 and "HTTP 403" in errors[0] and "API key invalid" in errors[0]


def test_only_an_admin_is_told_why_it_failed(db_session, auth_headers, monkeypatch):
    from app.db.models import User
    _gemini(db_session)
    monkeypatch.setattr(llm.requests, "post", lambda *a, **k: _Resp(404, text="model not found"))
    member = client.post("/api/betcodes/assistant", json={"text": "x"}, headers=auth_headers)
    assert member.status_code == 502 and "Admin" not in member.json()["detail"]

    db_session.query(User).update({"role": "superadmin"})
    db_session.commit()
    admin = client.post("/api/betcodes/assistant", json={"text": "y"}, headers=auth_headers)
    assert admin.status_code == 502
    assert "[Admin:" in admin.json()["detail"] and "HTTP 404" in admin.json()["detail"]


# --- a failure always says why, and each provider has its own allowance -----------------------------------------


def test_every_refusal_carries_its_reason(db_session, auth_user):
    why: list[str] = []
    assert slip_request.understand(db_session, "5 games", user_id=auth_user.id, errors=why) is None
    assert any("no AI provider is set up" in w for w in why)

    why = []
    _gemini(db_session)
    assert slip_request.understand(db_session, "   ", user_id=auth_user.id, errors=why) is None
    assert why == ["the request was empty"]


def test_an_exhausted_gemini_allowance_is_named_not_silent(db_session, auth_user):
    _gemini(db_session)
    app_settings.set_values(db_session, {"assistant_llm_daily_per_user": 1})
    db_session.add(AssistantUsage(user_id=auth_user.id, kind="llm", created_at=utcnow()))
    db_session.commit()
    why: list[str] = []
    assert slip_request.understand(db_session, "x", user_id=auth_user.id, errors=why) is None
    assert any("Gemini" in w and "allowance is used up" in w for w in why)


def test_claude_refusals_name_the_missing_key_and_each_limit(db_session, auth_user, monkeypatch):
    _only_a_key(db_session)
    _fake_claude(monkeypatch)
    app_settings.set_values(db_session, {"slip_assistant_claude_daily_per_user": 1})
    db_session.add(AssistantUsage(user_id=auth_user.id, kind="slip", created_at=utcnow()))
    db_session.commit()
    why: list[str] = []
    assert slip_request.understand(db_session, "x", user_id=auth_user.id, errors=why) is None
    assert any("Claude" in w and "daily allowance is used up" in w for w in why)

    app_settings.set_values(db_session, {"slip_assistant_claude_daily_per_user": 99, "assistant_agent_daily_total": 1})
    why = []
    assert slip_request.understand(db_session, "x", user_id=auth_user.id, errors=why) is None
    assert any("site-wide daily ceiling" in w for w in why)


def test_a_claude_only_setup_is_not_blocked_by_an_exhausted_gemini_allowance(db_session, auth_user, monkeypatch):
    _gemini(db_session)
    _only_a_key(db_session)
    _fake_claude(monkeypatch)
    app_settings.set_values(db_session, {"slip_assistant_provider": "claude_only", "assistant_llm_daily_per_user": 1})
    db_session.add(AssistantUsage(user_id=auth_user.id, kind="llm", created_at=utcnow()))   # Gemini's allowance gone
    db_session.commit()
    assert slip_request.has_allowance(db_session, auth_user.id)
    assert slip_request.understand(db_session, "x", user_id=auth_user.id).criteria == {"max_legs": 7}


def test_the_route_is_refused_only_when_no_provider_has_an_allowance_left(db_session, auth_headers, monkeypatch):
    _gemini(db_session)
    app_settings.set_values(db_session, {"assistant_llm_daily_per_user": 1})
    from app.db.models import User

    uid = db_session.query(User).filter_by(email="test-user@example.com").one().id
    db_session.add(AssistantUsage(user_id=uid, kind="llm", created_at=utcnow()))
    db_session.commit()
    assert client.post("/api/betcodes/assistant", json={"text": "x"}, headers=auth_headers).status_code == 429


def test_a_scoring_run_skips_the_per_member_limits_but_still_counts_and_keeps_the_site_ceiling(
    db_session, auth_user, monkeypatch
):
    _only_a_key(db_session)
    _fake_claude(monkeypatch)
    app_settings.set_values(db_session, {"slip_assistant_claude_daily_per_user": 1})
    for _ in range(3):   # three calls with a one-a-day allowance
        assert slip_request.understand(db_session, "x", user_id=auth_user.id, enforce_limits=False) is not None
    assert db_session.query(AssistantUsage).filter_by(user_id=auth_user.id, kind="slip").count() == 3

    app_settings.set_values(db_session, {"assistant_agent_daily_total": 3})
    why: list[str] = []
    assert slip_request.understand(db_session, "x", user_id=auth_user.id, enforce_limits=False, errors=why) is None
    assert any("site-wide daily ceiling" in w for w in why)


# --- the Claude call: schema, caching, fallbacks, and the request cache ---------------------------------------------


def test_claude_gets_a_fixed_reply_shape_low_effort_and_a_cacheable_prompt(db_session, auth_user, monkeypatch):
    _only_a_key(db_session)
    sent = _fake_claude(monkeypatch)
    now = utcnow()
    slip_request.understand(db_session, "seven games", user_id=auth_user.id, now=now)
    assert sent["output_config"]["effort"] == "low"
    assert sent["output_config"]["format"] == {"type": "json_schema", "schema": slip_request.SLIP_REPLY_SCHEMA}
    static, dynamic = sent["system"]
    assert static["cache_control"] == {"type": "ephemeral"} and "Market names" in static["text"]
    # Nothing that changes between requests sits in the cached part, so it stays byte-for-byte the same.
    assert now.date().isoformat() not in static["text"] and now.date().isoformat() in dynamic["text"]
    assert "cache_control" not in dynamic


def test_the_reply_schema_covers_every_key_the_reader_uses():
    schema = slip_request.SLIP_REPLY_SCHEMA
    assert set(schema["required"]) == set(schema["properties"])
    for key in ("intent", "max_legs", "add_games", "min_probability", "target_odds", "value", "markets", "leagues",
                "teams", "avoid", "date_from", "date_to", "days_ahead", "style", "summary", "reply", "ignored"):
        assert key in schema["properties"], key


def test_a_reply_in_the_schema_shape_reads_the_same_as_before(db_session):
    full = {k: None for k in slip_request.SLIP_REPLY_SCHEMA["required"]}
    full.update({"intent": "build", "max_legs": 6, "summary": "six games"})
    out = slip_request.sanitise(full, db_session, TODAY)
    assert out.criteria == {"max_legs": 6} and out.intent == "build"


def test_a_model_or_sdk_without_the_new_options_gets_the_plain_request(db_session, auth_user, monkeypatch):
    from types import SimpleNamespace
    from app.assistant import agent

    _only_a_key(db_session)
    calls = []

    class Picky:
        def create(self, **kw):
            calls.append(sorted(kw))
            if "output_config" in kw:
                raise TypeError("unexpected keyword argument 'output_config'")
            return SimpleNamespace(content=[SimpleNamespace(type="text", text='{"max_legs": 4}')], stop_reason="end_turn")

    picky = Picky()
    monkeypatch.setattr(agent, "_client", lambda values: SimpleNamespace(messages=picky, beta=SimpleNamespace(messages=picky)))
    out = slip_request.understand(db_session, "four", user_id=auth_user.id)
    assert out is not None and out.criteria == {"max_legs": 4}
    assert len(calls) == 2 and "output_config" in calls[0] and "output_config" not in calls[1]


def test_a_declined_request_is_named_not_parsed(db_session, auth_user, monkeypatch):
    from types import SimpleNamespace
    from app.assistant import agent

    _only_a_key(db_session)

    class Declines:
        def create(self, **kw):
            return SimpleNamespace(content=[], stop_reason="refusal")

    d = Declines()
    monkeypatch.setattr(agent, "_client", lambda values: SimpleNamespace(messages=d, beta=SimpleNamespace(messages=d)))
    why: list[str] = []
    assert slip_request.understand(db_session, "x", user_id=auth_user.id, errors=why) is None
    assert any("declined" in w for w in why)


def test_a_repeat_of_a_recent_identical_request_is_answered_from_memory(db_session, auth_user, monkeypatch):
    _only_a_key(db_session)
    sent = _fake_claude(monkeypatch, reply='{"intent": "build", "max_legs": 7}')
    first = slip_request.understand(db_session, "Seven  games", user_id=auth_user.id)
    assert first.provider == "claude" and first.ms is not None
    used = db_session.query(AssistantUsage).filter_by(user_id=auth_user.id, kind="slip").count()
    sent.clear()
    again = slip_request.understand(db_session, "seven games", user_id=auth_user.id)  # case and spacing differ
    assert again.provider == "cache" and again.criteria == first.criteria and sent == {}
    assert db_session.query(AssistantUsage).filter_by(user_id=auth_user.id, kind="slip").count() == used
    # A different slip on screen, or a different model, is never answered from before.
    other = slip_request.understand(db_session, "seven games", user_id=auth_user.id, current={"max_legs": 3})
    assert other.provider == "claude"
    app_settings.set_values(db_session, {"slip_assistant_claude_model": "claude-opus-5-5"})
    assert slip_request.understand(db_session, "seven games", user_id=auth_user.id).provider == "claude"


def test_a_european_cup_is_a_league_the_assistant_knows(db_session):
    """Champions League clubs belong to their domestic leagues, so the clubs alone never named the cup: asking
    for "Champions League games today" was answered "We don't have the league UEFA Champions League"."""

    import datetime as dt

    from app.assistant import slip_request
    from app.db.models import Match, Team
    from app.timeutil import utcnow

    home = Team(name="Arsenal", league="English Premier League", aliases=[])
    away = Team(name="Bayern Munich", league="German Bundesliga", aliases=[])
    db_session.add_all([home, away])
    db_session.commit()
    db_session.add(Match(league="UEFA Champions League", season="2026", date=utcnow() + dt.timedelta(hours=5),
                         home_team_id=home.id, away_team_id=away.id, status="SCHEDULED"))
    db_session.commit()

    assert "UEFA Champions League" in slip_request.league_names(db_session)
    out = slip_request.sanitise(
        {"intent": "build", "leagues": ["UEFA Champions League"], "summary": "Champions League today"},
        db_session, dt.date.today(),
    )
    assert out.criteria["leagues"] == ["UEFA Champions League"]
    assert not any("don't have" in n for n in out.notes)
