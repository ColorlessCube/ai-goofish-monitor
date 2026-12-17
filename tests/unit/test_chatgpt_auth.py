"""Self-hosted auth tests use local signing keys and never reach a network."""
import json
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from src.services import chatgpt_auth as auth


_CALLBACK = "http://127.0.0.1:1455/auth/callback"


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def oauth(monkeypatch, tmp_path, signing_key):
    monkeypatch.setenv("CHATGPT_AUTH_DIR", str(tmp_path / "private"))
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key()))
    session = {"posts": [], "claims": {}, "scope": auth._SCOPE}

    def get(url, **kwargs):
        assert kwargs["follow_redirects"] is False
        if url == "https://auth.openai.com/.well-known/openid-configuration":
            return httpx.Response(200, json={"issuer": auth._ISSUER,
                                            "revocation_endpoint": auth._ISSUER + "/revoke"})
        assert url == "https://auth.openai.com/.well-known/jwks.json"
        return httpx.Response(200, json={"keys": [dict(public, kid="test-key")]})

    def post(url, *, data, **kwargs):
        assert kwargs["follow_redirects"] is False
        assert data["client_id"] == "oaiapp_example"
        session["posts"].append(data)
        if url == "https://auth.openai.com/revoke":
            assert data["token_type_hint"] == "refresh_token"
            return httpx.Response(session.get("revoke_status", 200))
        assert url == "https://auth.openai.com/api/accounts/oauth/token"
        assert data["resource"] == "https://api.openai.com/v1"
        if "error" in session:
            return httpx.Response(session.get("status", 400), json={"error": session["error"]})
        count = len(session["posts"])
        body = dict(token_type="Bearer", access_token=f"access-{count}",
                    refresh_token=f"refresh-{count}", expires_in=3600)
        if data["grant_type"] == "authorization_code":
            assert data["redirect_uri"] == _CALLBACK
            assert data["code_verifier"] == session["ctx"].verifier
            claims = dict(iss=auth._ISSUER, aud=data["client_id"], sub="stable-account",
                          exp=int(time.time()) + 60, iat=int(time.time()), nonce=session["ctx"].nonce)
            claims.update(session["claims"])
            body["scope"] = session["scope"]
            body["id_token"] = jwt.encode(claims, signing_key, "RS256", headers={"kid": "test-key"})
        else:
            assert data["grant_type"] == "refresh_token"
            assert "scope" not in data
        return httpx.Response(200, json=body)

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(httpx, "post", post)
    return session


def start(oauth):
    url, attempt = auth.begin_login(_CALLBACK)
    oauth["ctx"] = attempt
    return parse_qs(urlsplit(url).query), attempt


def login(oauth):
    _, ctx = start(oauth)
    auth.complete_login(ctx, {"state": ctx.state, "code": "local-code", "client_id": "oaiapp_example"})
    return ctx


def test_pkce_binding_storage_and_reauth(oauth):
    assert auth.status() == {"authorized": False, "expires_at": None}
    params, ctx = start(oauth)
    assert params["client_id"] == ["dynamic_agent_client"]
    assert params["ext_agent_host_id"][0].startswith("urn:uuid:")
    assert params["code_challenge"] == [auth._digest(ctx.verifier)]
    assert params["code_challenge_method"] == ["S256"]
    assert params["nonce"] == [ctx.nonce]
    assert params["state"] == [ctx.state]
    assert ctx.verifier not in str(params) and ctx.state not in repr(ctx)
    ok = {"state": ctx.state, "code": "test-code", "client_id": "oaiapp_example"}
    auth.complete_login(ctx, ok)
    with pytest.raises(auth.ChatGPTAuthError, match="chatgpt_auth_state"):
        auth.complete_login(ctx, ok)
    assert auth.access_token() == "access-1"
    assert auth.status()["authorized"] and auth.status()["expires_at"] > time.time()
    assert set(auth.status()) == {"authorized", "expires_at"}
    directory = auth.auth_dir()
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE((directory / "credentials.json").stat().st_mode) == 0o600
    again, attempt = start(oauth)
    assert again["client_id"] == ["oaiapp_example"]
    assert again["ext_agent_host_id"] == params["ext_agent_host_id"]
    assert "agent_name_hint" not in again
    assert attempt.state != ctx.state and attempt.nonce != ctx.nonce
    auth.complete_login(attempt, {"state": attempt.state, "code": "next-code"})
    assert auth.access_token() == "access-2"


@pytest.mark.parametrize("bad", [
    {"iss": "https://issuer.invalid"}, {"aud": "other"}, {"exp": 2},
    {"nonce": "unrelated"}, {"sub": ""}, {"azp": "different-client"},
])
def test_id_verification(oauth, bad):
    oauth["claims"] = bad
    with pytest.raises(auth.ChatGPTAuthError, match="chatgpt_auth_invalid"):
        login(oauth)
    assert not auth.status()["authorized"]


def test_unknown_signing_key_rejected(oauth, monkeypatch):
    monkeypatch.setattr(auth, "_get", lambda _: {"keys": []})
    with pytest.raises(auth.ChatGPTAuthError, match="chatgpt_auth_invalid"):
        login(oauth)
    assert not auth.status()["authorized"]


def test_invalid_callback_cannot_replace_existing_session(oauth):
    login(oauth)
    _, ctx = start(oauth)
    with pytest.raises(auth.ChatGPTAuthError, match="chatgpt_auth_state"):
        auth.complete_login(ctx, {"error": "access_denied", "state": "wrong"})
    with pytest.raises(auth.ChatGPTAuthError, match="chatgpt_auth_denied"):
        auth.complete_login(ctx, {"state": ctx.state, "error": "access_denied"})
    _, ctx = start(oauth)
    with pytest.raises(auth.ChatGPTAuthError, match="chatgpt_auth_invalid"):
        auth.complete_login(ctx, {"code": "ignored", "state": ctx.state, "client_id": "other"})
    assert len(oauth["posts"]) == 1
    oauth["claims"] = {"sub": "someone-else"}
    with pytest.raises(auth.ChatGPTAuthError, match="chatgpt_auth_invalid"):
        login(oauth)
    assert auth.access_token() == "access-1"


def test_missing_consent_does_not_allow_inference(oauth):
    oauth["scope"] = "openid email profile resource.invoke"
    with pytest.raises(auth.ChatGPTAuthError, match="chatgpt_consent_required"):
        login(oauth)
    with pytest.raises(auth.ChatGPTAuthError, match="chatgpt_consent_required"):
        auth.access_token()
    params, _ = start(oauth)
    assert params["prompt"] == ["consent"]
    assert not auth.status()["authorized"]


def test_only_one_refresh_after_concurrent_rejections(oauth):
    login(oauth)
    with ThreadPoolExecutor(max_workers=5) as workers:
        tokens = list(workers.map(lambda _: auth.access_token(rejected="access-1"), range(8)))
    assert set(tokens) == {"access-2"} and len(oauth["posts"]) == 2
    assert oauth["posts"][1]["refresh_token"] == "refresh-1"
    assert auth.access_token(rejected="access-2") == "access-3"
    assert oauth["posts"][2]["refresh_token"] == "refresh-2"


def test_expiry_refresh_network_failure_and_invalid_grant(oauth, monkeypatch):
    login(oauth)
    now = auth.status()["expires_at"] - 30
    monkeypatch.setattr(auth.time, "time", lambda: now)
    oauth.update(error="PRIVATE_ERROR", status=503)
    with pytest.raises(auth.ChatGPTAuthError, match="chatgpt_auth_unavailable") as failure:
        auth.access_token()
    assert "PRIVATE_ERROR" not in repr(failure.value)
    assert auth.status()["authorized"]
    oauth.update(error={"code": "invalid_grant"}, status=400)
    with pytest.raises(auth.ChatGPTAuthError, match="chatgpt_auth_required"):
        auth.access_token()
    assert not auth.status()["authorized"]
    assert "refresh-1" not in (auth.auth_dir() / "credentials.json").read_text()
    params, _ = start(oauth)
    assert params["client_id"] == ["oaiapp_example"]


@pytest.mark.parametrize("status", [200, 403])
def test_signout_clears_tokens_even_if_revocation_unconfirmed(oauth, status):
    login(oauth)
    _, ctx = start(oauth)
    oauth["revoke_status"] = status
    assert auth.disconnect() is (status == 200)
    assert oauth["posts"][-1]["token"] == "refresh-1"
    assert not auth.status()["authorized"]
    with pytest.raises(auth.ChatGPTAuthError, match="chatgpt_auth_state"):
        auth.complete_login(ctx, {"code": "delayed", "state": ctx.state})
    saved = json.loads((auth.auth_dir() / "credentials.json").read_text())
    assert set(saved) == {"client_id", "subject", "ext_agent_host_id"}


def test_non_loopback_and_shared_credentials_fail_closed(oauth):
    with pytest.raises(auth.ChatGPTAuthError, match="chatgpt_auth_invalid"):
        auth.begin_login("http://0.0.0.0:1455/auth/callback")
    login(oauth)
    (auth.auth_dir() / "credentials.json").chmod(0o644)
    with pytest.raises(auth.ChatGPTAuthError, match="chatgpt_auth_storage"):
        auth.access_token()


def test_probe_binding_follows_login_not_token_rotation(oauth):
    assert auth.registration_id() == ""
    login(oauth)
    binding = auth.registration_id()
    assert len(binding) == 64 and int(binding, 16) > 0
    auth.access_token(rejected="access-1")
    assert auth.registration_id() == binding
    login(oauth)
    assert auth.registration_id() != binding
    auth.disconnect()
    assert auth.registration_id() == ""
