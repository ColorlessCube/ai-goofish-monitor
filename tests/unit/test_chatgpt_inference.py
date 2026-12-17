"""Exercise the real ChatGPT Responses transport against local fixtures only."""
import base64
import io
import json
from types import SimpleNamespace

import dotenv
import httpx
import pytest
from PIL import Image

from src.services import chatgpt_inference as plan
from src.services import chatgpt_policy as policy
from src.services.chatgpt_policy import PlanError


_MODEL = "vision-test"
_ACCOUNT = "test-registration"
_PRODUCT = {"商品信息": {"商品标题": "测试样本", "商品ID": "123"}}
_RESULT = {
    "prompt_version": "1", "is_recommended": False, "reason": "不符合条件",
    "risk_tags": [], "criteria_analysis": {"seller_type": "personal"},
}


def _sse(*events):
    body = "".join("data: " + json.dumps(event) + "\n\n" for event in events)
    return httpx.Response(200, text=body + "data: [DONE]\n\n",
                          headers={"Content-Type": "text/event-stream"})


def _completed(text):
    return {"type": "response.completed", "response": {"status": "completed", "output": [
        {"type": "message", "content": [{"type": "output_text", "text": text}]},
    ]}}


@pytest.fixture
def wire(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APP_DATABASE_FILE", str(tmp_path / "app.sqlite3"))
    monkeypatch.setenv("CHATGPT_AUTH_DIR", str(tmp_path / "auth"))
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: False)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://legacy.invalid/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "unused-legacy-key")
    monkeypatch.setenv("OPENAI_MODEL_NAME", "legacy-test")
    monkeypatch.setenv("SKIP_AI_ANALYSIS", "false")
    monkeypatch.delenv("PROXY_URL", raising=False)
    from src.infrastructure.config.env_manager import env_manager
    monkeypatch.setattr(env_manager, "get_value", lambda key, default=None: default)
    state = SimpleNamespace(requests=[], responses=[], rejected=[])

    def access_token(*, rejected=None):
        state.rejected.append(rejected)
        return "initial" if rejected is None else "renewed"

    def respond(request):
        assert request.url.host == "api.openai.com" and request.url.scheme == "https"
        assert request.url.path in {"/v1/responses", "/v1/models"}
        assert request.headers["authorization"] in ("Bearer initial", "Bearer renewed")
        state.requests.append(request)
        assert state.responses, "Unplanned inference or retry"
        response = state.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    real_client = httpx.Client

    def client(**options):
        assert options["trust_env"] is False and options["follow_redirects"] is False
        return real_client(transport=httpx.MockTransport(respond), **options)

    monkeypatch.setattr(plan.auth, "access_token", access_token)
    monkeypatch.setattr(plan.auth, "registration_id", lambda: _ACCOUNT)
    monkeypatch.setattr(plan.auth, "status", lambda: {"authorized": True, "expires_at": 9999999999})
    monkeypatch.setattr(httpx, "Client", client)
    return state


def _activate():
    policy.verify(_ACCOUNT, _MODEL)
    policy.configure("chatgpt", _MODEL, 10)


def test_unauthorized_refreshes_once_with_same_payload_and_reservation(wire):
    wire.responses.extend([
        httpx.Response(401, json={"detail": "not accepted"}),
        _sse({"type": "response.output_text.delta", "delta": '{"color":'},
             {"type": "response.output_text.delta", "delta": '"red"}'},
             {"type": "response.completed", "response": {"status": "completed"}}),
    ])
    plan.probe(_MODEL)
    assert wire.rejected == [None, "initial"]
    request, retried = wire.requests
    assert request.content == retried.content
    assert retried.headers["authorization"] == "Bearer renewed"
    assert policy.status()["used_today"] == 1
    assert policy.configure("chatgpt", _MODEL, 10)["model"] == _MODEL


def test_repeated_401_never_falls_back(wire):
    wire.responses.extend([httpx.Response(401), httpx.Response(401)])
    with pytest.raises(PlanError, match="chatgpt_auth_required"):
        plan.probe(_MODEL)
    assert wire.rejected == [None, "initial"] and len(wire.requests) == 2


@pytest.mark.parametrize("status, reason", [
    (403, "plan_denied"), (307, "plan_rejected"), (400, "plan_rejected"),
    (429, "plan_limit"), (503, "plan_unavailable"),
])
def test_failure_and_redirect_do_not_forward_or_retry(wire, status, reason):
    wire.responses.append(httpx.Response(status, headers={"location": "https://legacy.invalid/"},
                                         json={"detail": "PRIVATE_BODY"}))
    with pytest.raises(PlanError, match=reason) as failure:
        plan.probe(_MODEL)
    assert "PRIVATE_BODY" not in str(failure.value)
    assert wire.rejected == [None] and len(wire.requests) == 1
    if status in {429, 503}:
        with pytest.raises(PlanError, match="plan_paused"):
            plan.probe(_MODEL)
        assert policy.status()["used_today"] == 1


@pytest.mark.parametrize("event, reason", [
    ({"type": "response.failed", "response": {
        "error": {"code": "subscription_sharing_usage_limit_exceeded"}}}, "plan_limit"),
    ({"type": "error", "code": "subscription_sharing_user_not_eligible"}, "plan_denied"),
    ({"type": "response.refusal.delta", "delta": "no"}, "plan_incomplete"),
    ({"type": "response.incomplete"}, "plan_incomplete"),
    ({"type": "response.completed"}, "plan_incomplete"),
    ({"type": "response.completed", "response": {"status": "incomplete"}}, "plan_incomplete"),
    ({"type": "response.completed", "response": {
        "status": "completed", "output": [{"type": "message", "content": [{"type": "refusal"}]}],
    }}, "plan_incomplete"),
    ({"type": "response.output_text.done"}, "plan_interrupted"),
])
def test_valid_delta_is_never_sufficient_for_success(wire, event, reason):
    wire.responses.append(_sse({"type": "response.output_text.delta", "delta": '{"color":"red"}'}, event))
    with pytest.raises(PlanError, match=reason):
        plan.probe(_MODEL)
    if reason == "plan_limit":
        assert policy.status()["blocked_until"]
    with pytest.raises(PlanError, match="plan_test_first"):
        policy.configure("chatgpt", _MODEL, 10)


def test_transport_failure_discards_private_exception_and_pauses(wire):
    wire.responses.append(httpx.ReadError("PRIVATE_TRANSPORT_DETAIL"))
    with pytest.raises(PlanError, match="plan_unavailable") as failure:
        plan.probe(_MODEL)
    assert "PRIVATE" not in str(failure.value)
    assert policy.status()["blocked_until"]


def test_model_catalog_is_filtered_and_not_a_verification(wire):
    wire.responses.append(httpx.Response(200, json={"models": [
        {"slug": "hidden", "visibility": "hide"}, {"slug": "bad/model", "visibility": "list"},
        {"slug": _MODEL, "visibility": "list", "display_name": "Test Vision"},
        {"slug": "other", "visibility": "list"}, None,
    ]}))
    assert plan.models() == [{"slug": _MODEL, "display_name": "Test Vision"},
                             {"slug": "other", "display_name": "other"}]
    req, = wire.requests
    assert req.method == "GET" and req.url.path == "/v1/models"
    assert policy.status()["used_today"] == 0
    with pytest.raises(PlanError, match="plan_test_first"):
        policy.configure("chatgpt", _MODEL, 10)


@pytest.mark.parametrize("text", ['{"color":"green"}', "not-json", "[]"])
def test_probe_requires_matching_visual_answer(wire, text):
    wire.responses.append(_sse(_completed(text)))
    with pytest.raises(PlanError, match="plan_invalid_result"):
        plan.probe(_MODEL)
    with pytest.raises(PlanError, match="plan_test_first"):
        policy.configure("chatgpt", _MODEL, 10)


@pytest.mark.parametrize("num_images", [0, 1, 4])
def test_text_and_image_payload_and_completed_message(wire, tmp_path, num_images):
    _activate()
    image = tmp_path / "private-name.png"
    Image.new("RGBA", (1280, 360), "blue").save(image)
    wire.responses.append(_sse(
        {"type": "response.output_text.delta", "delta": "discard draft"},
        _completed(json.dumps(dict(_RESULT, pending=True, model_provider="forged"))),
    ))
    result = plan.analyze(_PRODUCT, [image] * num_images, "任务要求")
    assert result == dict(_RESULT, model_provider="chatgpt", model=_MODEL, analysis_source="ai")
    req, = wire.requests
    assert req.method == "POST" and req.url.path == "/v1/responses"
    payload = json.loads(req.content)
    assert set(payload) == {"model", "store", "stream", "instructions", "input"}
    assert payload["store"] is False and payload["stream"] is True and payload["model"] == _MODEL
    assert "任务要求" in payload["instructions"] and image.name not in str(payload)
    message, = payload["input"]
    assert message["role"] == "user"
    text, *images = message["content"]
    assert text["type"] == "input_text" and json.loads(text["text"]) == _PRODUCT
    assert len(images) == min(num_images, 3)
    for part in images:
        assert part["type"] == "input_image"
        mime, encoded = part["image_url"].split(",", 1)
        assert mime == "data:image/jpeg;base64"
        with Image.open(io.BytesIO(base64.b64decode(encoded))) as uploaded:
            assert uploaded.format == "JPEG" and max(uploaded.size) <= 1024


@pytest.mark.parametrize("text", [
    "malformed", "[]", "{}", json.dumps(dict(_RESULT, is_recommended="yes")),
    json.dumps(dict(_RESULT, criteria_analysis={"other": "value"})),
    json.dumps(dict(_RESULT, reason=False)), json.dumps(dict(_RESULT, error="unaccepted")),
])
def test_invalid_analysis_is_not_a_negative_recommendation(wire, text):
    _activate()
    wire.responses.append(_sse(_completed(text)))
    with pytest.raises(PlanError, match="plan_invalid_result"):
        plan.analyze(_PRODUCT, [], "任务要求")
    assert len(wire.requests) == 1
