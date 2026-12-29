import pytest

from src.services.ai_request_compat import (
    CHAT_COMPLETIONS_API_MODE,
    RESPONSES_API_MODE,
    build_ai_request_params,
    is_json_output_unsupported_error,
    is_responses_api_unsupported_error,
    is_temperature_unsupported_error,
    remove_temperature_param,
)


def test_is_temperature_unsupported_error_detects_unsupported_message():
    err = Exception("temperature is not supported by this gateway")
    assert is_temperature_unsupported_error(err) is True


def test_remove_temperature_param_removes_only_temperature():
    params = {"model": "x", "temperature": 0.5, "max_output_tokens": 128}
    result = remove_temperature_param(params)

    assert "temperature" not in result
    assert result["model"] == "x"
    assert result["max_output_tokens"] == 128


def test_is_responses_api_unsupported_error_detects_gemini_plain_404():
    class _Resp:
        text = ""

    class _Err(Exception):
        status_code = 404
        body = ""
        response = _Resp()

        def __str__(self):
            return "Error code: 404"

    assert is_responses_api_unsupported_error(_Err()) is True


# -- is_json_output_unsupported_error tests --


def test_json_output_error_detected_via_body_param_response_format():
    """Vercel AI Gateway returns 400 with param='response_format'."""

    class _Err(Exception):
        body = {
            "message": "Invalid input",
            "type": "invalid_request_error",
            "param": "response_format",
            "code": "invalid_request_error",
        }

    assert is_json_output_unsupported_error(_Err()) is True


def test_json_output_error_detected_via_body_param_response_format_type():
    class _Err(Exception):
        body = {
            "message": "Invalid input",
            "param": "response_format.type",
        }

    assert is_json_output_unsupported_error(_Err()) is True


def test_json_output_error_detected_via_legacy_string_matching():
    err = Exception(
        "response_format.type is not supported by this model"
    )
    assert is_json_output_unsupported_error(err) is True


def test_json_output_error_not_triggered_by_unrelated_400():
    class _Err(Exception):
        body = {
            "message": "Invalid input",
            "param": "messages",
        }

    assert is_json_output_unsupported_error(_Err()) is False


def test_json_output_error_not_triggered_without_body():
    err = Exception("some random 400 error")
    assert is_json_output_unsupported_error(err) is False


@pytest.mark.parametrize("mode", [CHAT_COMPLETIONS_API_MODE, RESPONSES_API_MODE])
def test_official_luna_uses_endpoint_specific_limits_and_json(mode):
    params = build_ai_request_params(
        mode, model="gpt-6-luna", base_url="https://api.openai.com/v1/",
        messages=[{"role": "user", "content": "JSON"}],
        max_output_tokens=4000, temperature=0.1, enable_json_output=True,
    )
    assert "temperature" not in params
    assert "max_tokens" not in params
    if mode == CHAT_COMPLETIONS_API_MODE:
        assert params["max_completion_tokens"] == 4000
        assert params["reasoning_effort"] == "none"
        assert params["response_format"] == {"type": "json_object"}
        assert "max_output_tokens" not in params
    else:
        assert params["max_output_tokens"] == 4000
        assert params["reasoning"] == {"effort": "none"}
        assert params["text"]["format"] == {"type": "json_object"}
        assert "max_completion_tokens" not in params


@pytest.mark.parametrize(("model", "base_url"), [
    ("gpt-6-luna", "https://api.openai.com.example.org/v1"),
    ("gpt-6-luna", None),
    ("other", "https://api.openai.com/v1"),
])
def test_other_providers_and_models_keep_previous_parameters(model, base_url):
    params = build_ai_request_params(
        CHAT_COMPLETIONS_API_MODE, model=model, base_url=base_url, messages=[],
        max_output_tokens=123, temperature=0.1,
    )
    assert params == {
        "model": model, "messages": [], "max_tokens": 123, "temperature": 0.1,
    }
