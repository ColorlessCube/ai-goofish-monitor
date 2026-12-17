"""Single-account Sign in with ChatGPT for the self-hosted monitor (POSIX).

The browser receives only the authorization request. The fixed token endpoints
never inherit the monitor's configurable API base URL or API key.
"""
import base64
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import httpx
import jwt

_ISSUER = "https://auth.openai.com"
_RESOURCE = "https://api.openai.com/v1"
_REGISTER = "dynamic_agent_client"
_SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
_REQUIRED = {"resource.invoke", "chatgpt.tokens.use.direct"}
_REVOKED = {
    "invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
    "refresh_token_invalidated", "refresh_token_reused",
}
_FILE = "credentials.json"


class ChatGPTAuthError(Exception):
    """A fixed reason code, never a server response, input value or exception text."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def auth_dir() -> Path:
    path = Path(os.environ.get("CHATGPT_AUTH_DIR") or "data/chatgpt-auth")
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        attrs = path.lstat()
        if (stat.S_ISDIR(attrs.st_mode) and attrs.st_uid == os.geteuid()
                and stat.S_IMODE(attrs.st_mode) == 0o700):
            return path
    except OSError:
        pass
    raise ChatGPTAuthError("chatgpt_auth_storage")


@contextmanager
def _locked():
    # Lock a stable inode shared by the scheduler, CLI, web server and children.
    # The credential file itself gets replaced during token rotation.
    try:
        path = auth_dir()
        fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                src = os.open(_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            except FileNotFoundError:
                data = {}
            else:
                with os.fdopen(src, "r", encoding="utf-8") as stream:
                    info = os.fstat(src)
                    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                            or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
                        raise ChatGPTAuthError("chatgpt_auth_storage")
                    data = json.load(stream)
                    if not isinstance(data, dict) or not data.get("ext_agent_host_id"):
                        raise ChatGPTAuthError("chatgpt_auth_storage")
            yield path, data
        finally:
            os.close(fd)
    except (OSError, ValueError, TypeError, KeyError):
        raise ChatGPTAuthError("chatgpt_auth_storage") from None


def _save(path: Path, data: dict) -> None:
    fd, name = tempfile.mkstemp(dir=path, prefix=".oauth-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            os.fchmod(fd, 0o600)
            json.dump(data, out)
            out.flush()
            os.fsync(fd)
        os.replace(name, path / _FILE)
    finally:
        Path(name).unlink(missing_ok=True)


@dataclass(frozen=True, repr=False)
class _Attempt:
    state: str
    nonce: str
    verifier: str
    redirect: str
    client_id: str
    started_at: float


def _digest(value: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(value.encode()).digest()).decode().rstrip("=")


def begin_login(redirect_uri: str) -> tuple[str, _Attempt]:
    if not re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}/auth/callback", redirect_uri):
        raise ChatGPTAuthError("chatgpt_auth_invalid")
    try:
        urlsplit(redirect_uri).port
    except ValueError:
        raise ChatGPTAuthError("chatgpt_auth_invalid") from None
    with _locked() as (path, data):
        host = data.setdefault("ext_agent_host_id", uuid.uuid4().urn)
        client = data.get("client_id", _REGISTER)
        attempt = _Attempt(secrets.token_urlsafe(32), secrets.token_urlsafe(32),
                           secrets.token_urlsafe(64), redirect_uri, client, time.monotonic())
        data["pending"] = _digest(attempt.state)
        _save(path, data)
        params = dict(client_id=client, ext_agent_host_id=host, response_type="code",
                      redirect_uri=redirect_uri, resource=_RESOURCE, scope=_SCOPE,
                      state=attempt.state, nonce=attempt.nonce, code_challenge_method="S256",
                      code_challenge=_digest(attempt.verifier))
        if client == _REGISTER:
            params["agent_name_hint"] = "AI Goofish Monitor"
        elif data.get("consent_missing"):
            params["prompt"] = "consent"
        # Deliberately omit optional login and ID-token hints from browser URLs.
        return _ISSUER + "/api/accounts/authorize?" + urlencode(params), attempt


def _json(response: httpx.Response) -> dict:
    try:
        body = response.json()
        if isinstance(body, dict):
            return body
    except ValueError:
        pass
    raise ChatGPTAuthError("chatgpt_auth_invalid")


def _get(path: str) -> dict:
    try:
        response = httpx.get(_ISSUER + path, timeout=7, follow_redirects=False, trust_env=False)
        if response.status_code == 200:
            return _json(response)
    except httpx.HTTPError:
        pass
    raise ChatGPTAuthError("chatgpt_auth_unavailable")


def _identity(id_token: str, client_id: str, nonce: str | None) -> str:
    try:
        header = jwt.get_unverified_header(id_token)
        kid = header.get("kid")
        if header.get("alg") != "RS256" or not isinstance(kid, str) or not kid.strip():
            raise ValueError()
        keys = _get("/.well-known/jwks.json")["keys"]
        key, = (k for k in keys if k.get("kid") == kid and k.get("kty") == "RSA"
                and k.get("alg", "RS256") == "RS256" and k.get("use", "sig") == "sig")
        claims = jwt.decode(
            id_token, jwt.PyJWK.from_dict(key).key, algorithms=["RS256"],
            audience=client_id, issuer=_ISSUER, leeway=5,
            options={"require": ["exp", "iat", "sub", "iss", "aud"]},
        )
        if nonce is not None and claims.get("nonce") != nonce:
            raise ValueError()
        if claims.get("azp", client_id) != client_id or not claims["sub"].strip():
            raise ValueError()
        if isinstance(claims["aud"], list) and len(claims["aud"]) > 1 and "azp" not in claims:
            raise ValueError()
        return claims["sub"]
    except (jwt.PyJWTError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise ChatGPTAuthError("chatgpt_auth_invalid") from None


def _forget(data: dict) -> None:
    for name in ("access_token", "refresh_token", "id_token", "expires_at", "scopes", "generation"):
        data.pop(name, None)


def _exchange(path: Path, data: dict, *, grant_type: str, **fields) -> dict:
    try:
        response = httpx.post(
            _ISSUER + "/api/accounts/oauth/token", timeout=12, follow_redirects=False, trust_env=False,
            data=dict(grant_type=grant_type, client_id=data["client_id"], resource=_RESOURCE, **fields),
        )
    except httpx.HTTPError:
        raise ChatGPTAuthError("chatgpt_auth_unavailable") from None
    if response.status_code == 200:
        return _json(response)
    if response.status_code in (400, 401, 403):
        err = _json(response).get("error")
        if isinstance(err, dict):
            err = err.get("code")
        if err == "invalid_client":
            raise ChatGPTAuthError("chatgpt_auth_client")
        if isinstance(err, str) and err in _REVOKED:
            if grant_type == "refresh_token":
                _forget(data)
                _save(path, data)
            raise ChatGPTAuthError("chatgpt_auth_required")
    raise ChatGPTAuthError("chatgpt_auth_unavailable")


def _store_tokens(path: Path, data: dict, result: dict, *, nonce: str | None) -> None:
    refresh = nonce is None
    if not refresh or "id_token" in result:
        subject = _identity(result.get("id_token"), data["client_id"], nonce)
        if data.get("subject", subject) != subject:
            raise ChatGPTAuthError("chatgpt_auth_invalid")
        data["subject"] = subject
    scope = result.get("scope", " ".join(data.get("scopes", [])) if refresh else "")
    if not isinstance(scope, str) or not _REQUIRED.issubset(scope.split()):
        _forget(data)
        data["consent_missing"] = True
        _save(path, data)
        raise ChatGPTAuthError("chatgpt_consent_required")
    lifetime = result.get("expires_in")
    if (str(result.get("token_type", "")).lower() != "bearer"
            or type(lifetime) is not int or lifetime <= 0
            or not all(isinstance(result.get(k), str) and result[k].strip()
                       for k in ("access_token", "refresh_token"))):
        raise ChatGPTAuthError("chatgpt_auth_invalid")
    if "id_token" in result:
        data["id_token"] = result["id_token"]
    if not refresh:
        data["generation"] = secrets.token_hex(16)
    data.pop("consent_missing", None)
    data.update(access_token=result["access_token"], refresh_token=result["refresh_token"],
                scopes=scope.split(), expires_at=int(time.time()) + lifetime)
    _save(path, data)


def complete_login(context: _Attempt, params: dict[str, str]) -> None:
    state = params.get("state", "")
    if (not isinstance(state, str) or not state.isascii()
            or not secrets.compare_digest(state, context.state)
            or time.monotonic() - context.started_at > 600):
        raise ChatGPTAuthError("chatgpt_auth_state")
    with _locked() as (path, data):
        if data.pop("pending", None) != _digest(context.state):
            raise ChatGPTAuthError("chatgpt_auth_state")
        _save(path, data)  # Consume even on cancellation or invalid exchange.
        if "error" in params:
            raise ChatGPTAuthError("chatgpt_auth_denied")
        client = params.get("client_id", context.client_id)
        if (not params.get("code") or not isinstance(client, str)
                or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,256}", client) or client == _REGISTER
                or (context.client_id != _REGISTER and client != context.client_id)):
            raise ChatGPTAuthError("chatgpt_auth_invalid")
        if context.client_id == _REGISTER:
            data["client_id"] = client
            _save(path, data)  # Keep registration if the code has expired.
        result = _exchange(path, data, grant_type="authorization_code", code=params["code"],
                           code_verifier=context.verifier, redirect_uri=context.redirect)
        _store_tokens(path, data, result, nonce=context.nonce)


def _authorized(data: dict) -> bool:
    return bool(data.get("client_id") and data.get("subject") and data.get("access_token")
                and data.get("refresh_token") and _REQUIRED.issubset(data.get("scopes", [])))


def registration_id() -> str:
    """Bind model probes to one sign-in, independent of refresh-token rotation."""
    with _locked() as (_, data):
        if not _authorized(data):
            return ""
        binding = data["client_id"] + ":" + data.get("generation", "")
        return hashlib.sha256(binding.encode()).hexdigest()


def status() -> dict:
    with _locked() as (_, data):
        return {"authorized": _authorized(data), "expires_at": data.get("expires_at")}


def access_token(*, rejected: str | None = None) -> str:
    with _locked() as (path, data):
        if data.get("consent_missing"):
            raise ChatGPTAuthError("chatgpt_consent_required")
        if not _authorized(data):
            raise ChatGPTAuthError("chatgpt_auth_required")
        if data["expires_at"] <= time.time() + 60 or rejected == data["access_token"]:
            result = _exchange(path, data, grant_type="refresh_token", refresh_token=data["refresh_token"])
            _store_tokens(path, data, result, nonce=None)
        return data["access_token"]


def _revoke(data: dict) -> bool:
    meta = _get("/.well-known/openid-configuration")
    url = meta.get("revocation_endpoint")
    if not isinstance(url, str) or meta.get("issuer") != _ISSUER:
        return False
    endpoint = urlsplit(url)
    if endpoint.scheme != "https" or endpoint.netloc != "auth.openai.com":
        return False
    for delay in (0, 0.5):
        time.sleep(delay)
        try:
            res = httpx.post(url, timeout=6, follow_redirects=False, trust_env=False, data={
                "client_id": data["client_id"], "token": data["refresh_token"],
                "token_type_hint": "refresh_token",
            })
            if res.status_code < 500:
                return res.status_code == 200
        except httpx.HTTPError:
            pass
    return False


def disconnect() -> bool:
    with _locked() as (path, data):
        if not data:
            return True
        try:
            return not data.get("refresh_token") or _revoke(data)
        except (ChatGPTAuthError, ValueError):
            return False
        finally:
            data.pop("pending", None)
            _forget(data)
            _save(path, data)
