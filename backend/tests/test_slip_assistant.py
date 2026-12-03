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


def test_claude_path_counts_against_smart_mode_and_reads_the_text(db_session, auth_user, monkeypatch):
    from types import SimpleNamespace
    from app.assistant import agent

    _claude(db_session)
    sent = {}

    class FakeMessages:
        def create(self, **kw):
            sent.update(kw)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text='{"max_legs": 7}')])

    monkeypatch.setattr(agent, "_client", lambda values: SimpleNamespace(messages=FakeMessages()))
    out = slip_request.understand(db_session, "seven games", user_id=auth_user.id)
    assert out.criteria == {"max_legs": 7}
    assert sent["messages"] == [{"role": "user", "content": "seven games"}] and "Market names" in sent["system"]
    assert db_session.query(AssistantUsage).filter_by(user_id=auth_user.id, kind="agent").count() == 1


def test_claude_is_skipped_once_smart_mode_is_over_its_daily_cap(db_session, auth_user, monkeypatch):
    from app.assistant import agent

    _claude(db_session)
    app_settings.set_values(db_session, {"assistant_agent_daily_per_user": 1})
    db_session.add(AssistantUsage(user_id=auth_user.id, kind="agent", created_at=utcnow()))
    db_session.commit()
    monkeypatch.setattr(agent, "_client", lambda values: pytest.fail("must not be called"))
    assert slip_request.understand(db_session, "x", user_id=auth_user.id) is None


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
