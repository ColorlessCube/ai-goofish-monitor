"""Authenticated admin + subscription policy. No network or saved user credentials."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from src.api.auth import ApiAuthorizationMiddleware, SESSION_COOKIE, issue_admin_session
from src.api.routes import settings
from src.services import chatgpt_auth as auth
from src.services import chatgpt_inference as infer
from src.services import chatgpt_policy as policy

URL = "/api/settings/chatgpt"
MODEL = "fixture-model"
TARGET = {"provider": "chatgpt", "model": MODEL, "daily_limit": 10}


@pytest.fixture
def panel(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CHATGPT_AUTH_DIR", str(tmp_path / "private"))
    monkeypatch.setenv("APP_DATABASE_FILE", str(tmp_path / "data" / "test.sqlite3"))
    monkeypatch.setenv("GOOFISH_SESSION_SECRET", "fixture-session")
    monkeypatch.setenv("GOOFISH_MCP_READ_TOKEN", "fixture-read")
    monkeypatch.setenv("SKIP_AI_ANALYSIS", "false")
    monkeypatch.setattr(settings.env_manager, "get_value", lambda key, default=None: default)
    monkeypatch.setattr(auth, "status", lambda: {"authorized": True, "expires_at": 1234, "access_token": "HIDDEN"})
    monkeypatch.setattr(auth, "registration_id", lambda: "first")
    monkeypatch.setattr(infer, "_call", Mock(return_value='{"color": "red"}'))
    app = FastAPI()
    app.add_middleware(ApiAuthorizationMiddleware)
    app.include_router(settings.router)
    with TestClient(app, base_url="https://fixture.test") as client:
        client.cookies.set(SESSION_COOKIE, issue_admin_session("admin"))
        yield client


def test_permissions_and_no_secret_in_status(panel):
    res = panel.get(URL)
    assert res.status_code == 200 and "HIDDEN" not in res.text
    assert res.json() == dict(provider="api", model="", daily_limit=50, used_today=0,
                              authorized=True, expires_at=1234, blocked_until=None, needs_rebind=False)
    assert not infer._call.called
    panel.cookies.clear()
    for method, path in [("GET", ""), ("PUT", ""), ("POST", "/test"), ("POST", "/disconnect"), ("GET", "/models")]:
        assert panel.request(method, URL + path).status_code == 401
        assert panel.request(method, URL + path, headers={"Authorization": "Bearer fixture-read"}).status_code == 403
    assert not infer._call.called


def test_activation_is_explicit_bound_and_does_not_reset_limits(panel, monkeypatch):
    assert panel.put(URL, json=TARGET).status_code == 409
    assert panel.post(URL + "/test", json={"model": MODEL}).json() == {"ok": True}
    assert not policy.enabled()
    assert panel.put(URL, json=TARGET).json()["used_today"] == 1
    assert policy.current_model() == MODEL
    assert panel.put(URL, json=TARGET | {"daily_limit": 11}).status_code == 200
    assert panel.put(URL, json=TARGET | {"model": "other"}).status_code == 409
    action = {"X-Goofish-Action": "disconnect"}
    assert panel.post(URL + "/disconnect").status_code == 403
    assert panel.post(URL + "/disconnect", headers=action).status_code == 409
    monkeypatch.setattr(auth, "registration_id", lambda: "second")
    assert panel.get(URL).json()["needs_rebind"] is True
    with pytest.raises(policy.PlanError):
        policy.current_model()
    assert panel.put(URL, json=TARGET).status_code == 409
    assert panel.post(URL + "/test", json={"model": MODEL}).status_code == 200
    assert panel.put(URL, json=TARGET).json()["used_today"] == 2
    assert panel.put(URL, json=TARGET | {"provider": "api"}).status_code == 200
    monkeypatch.setattr(auth, "disconnect", lambda: False)
    assert panel.post(URL + "/disconnect", headers=action).json() == {"revoked": False}
    assert panel.put(URL, json=TARGET).status_code == 409


def test_skip_cannot_bypass_model(panel, monkeypatch):
    monkeypatch.setenv("SKIP_AI_ANALYSIS", "true")
    policy.verify("first", MODEL)
    assert panel.put(URL, json=TARGET).status_code == 409
    monkeypatch.setenv("SKIP_AI_ANALYSIS", "false")
    assert panel.put(URL, json=TARGET).status_code == 200
    assert panel.put("/api/settings/ai", json={"SKIP_AI_ANALYSIS": True}).status_code == 409


def test_auth_failure_is_not_admin_logout(panel, monkeypatch):
    monkeypatch.setattr(infer, "_call", Mock(side_effect=auth.ChatGPTAuthError("chatgpt_auth_required")))
    assert panel.post(URL + "/test", json={"model": MODEL}).status_code == 409
    assert panel.get(URL).status_code == 200
    monkeypatch.setattr(infer, "_call", Mock(side_effect=ValueError("PRIVATE")))
    res = panel.get(URL + "/models")
    assert res.status_code == 502 and "PRIVATE" not in res.text


def test_quota_atomic_and_daily_reset(panel):
    policy.verify("first", MODEL)
    policy.configure("chatgpt", MODEL, 3)

    def consume(_):
        try:
            policy.reserve(MODEL, "first")
        except policy.PlanError as error:
            return str(error)
        return "ok"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(consume, range(12)))
    assert results.count("ok") == 3 and results.count("plan_daily_limit") == 9
    assert panel.post(URL + "/test", json={"model": MODEL}).status_code == 429
    assert not infer._call.called
    p = Path(os.environ["APP_DATABASE_FILE"]).parent / "chatgpt-plan.json"
    assert p.stat().st_mode & 0o777 == 0o600
    p.write_text(json.dumps(json.loads(p.read_text()) | {"day": "2000-01-01"}))
    assert policy.status()["used_today"] == 0
    assert consume(None) == "ok"
    assert policy.notify_due() and not policy.notify_due()
    p.write_text("invalid config")
    with pytest.raises(policy.PlanError):
        policy.enabled()


@pytest.mark.parametrize("body", [
    {"daily_limit": 0}, {"daily_limit": 1001}, {"daily_limit": True}, {"provider": "hidden"},
    {"base_url": "https://example.invalid"}, {"access_token": "must-not-save"},
])
def test_unknown_destinations_and_fields_rejected(panel, body):
    assert panel.put(URL, json=TARGET | body).status_code == 422
    assert not policy.enabled()
    assert not infer._call.called


def test_subscription_never_calls_compatible_api(panel, monkeypatch):
    import asyncio
    from src import ai_handler
    monkeypatch.setattr(ai_handler, "client", None)
    policy.verify("first", MODEL)
    policy.configure("chatgpt", MODEL, 5)
    result = dict(prompt_version="v1", is_recommended=False, reason="fixture", risk_tags=[],
                  criteria_analysis={"seller_type": "individual"})
    infer._call.return_value = json.dumps(result)
    ans = asyncio.run(ai_handler.get_ai_analysis({"商品信息": {}}, [], "fixture"))
    assert ans["model_provider"] == "chatgpt" and ans["model"] == MODEL
    policy.configure("api", "", 5)
    with pytest.raises(policy.PlanError):
        asyncio.run(ai_handler.get_ai_analysis({}, [], "fixture", require_chatgpt=True))
    assert infer._call.call_count == 1
