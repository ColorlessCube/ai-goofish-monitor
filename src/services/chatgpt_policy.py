"""Local policy for the item-analysis provider. No OAuth credentials in this file."""
import fcntl
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.services import chatgpt_auth as auth

MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
SHANGHAI = timezone(timedelta(hours=8))
_DEFAULT = {"provider": "api", "model": "", "daily_limit": 50, "used_today": 0,
            "blocked_until": None, "verified": "", "account": "", "last_notice": 0}


class PlanError(RuntimeError):
    """Codes are fixed here, never supplied by a model or HTTP body."""


def _root():
    return Path(os.environ.get("APP_DATABASE_FILE") or "data/app.sqlite3").parent


def _read():
    try:
        data = json.loads((_root() / "chatgpt-plan.json").read_text(encoding="utf8"))
        if (not _DEFAULT.keys() <= data.keys() or data["provider"] not in ("api", "chatgpt")
                or not 1 <= data["daily_limit"] <= 1000 or data["used_today"] < 0
                or (data["provider"] == "chatgpt" and not MODEL.fullmatch(data["model"]))):
            raise ValueError
    except FileNotFoundError:
        data = _DEFAULT.copy()
    except (ValueError, TypeError, AttributeError, OSError):
        raise PlanError("plan_storage") from None
    today = datetime.now(SHANGHAI).date().isoformat()
    if data.get("day") != today:
        data.update(day=today, used_today=0)
    if (data["blocked_until"] or 0) <= time.time():
        data["blocked_until"] = None
    return data


def enabled():
    return _read()["provider"] == "chatgpt"


@contextmanager
def _lock(name: str, timeout=5):
    folder = _root()
    folder.mkdir(parents=True, exist_ok=True)
    fd = os.open(folder / (".chatgpt-" + name + ".lock"),
                 os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        end = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise PlanError("plan_busy") from None
                time.sleep(0.1)
        yield
    finally:
        os.close(fd)


@contextmanager
def _edit():
    with _lock("policy"):
        data = _read()
        yield data
        fd, name = tempfile.mkstemp(dir=_root(), prefix=".chatgpt-save-")
        try:
            with os.fdopen(fd, "w", encoding="utf8") as file:
                json.dump(data, file)
                file.flush()
                os.fsync(file.fileno())
            os.replace(name, _root() / "chatgpt-plan.json")
        finally:
            Path(name).unlink(missing_ok=True)


def request_lock():
    # One paid inference at a time across the web process and all scraper processes.
    return _lock("request", timeout=100)


def status():
    data = _read()
    public = {k: data[k] for k in ("provider", "model", "daily_limit", "used_today", "blocked_until")}
    account = auth.status()
    rebind = (data["provider"] == "chatgpt" and account["authorized"]
              and data["account"] != auth.registration_id())
    return dict(public, authorized=bool(account["authorized"]), expires_at=account["expires_at"],
                needs_rebind=rebind)


def configure(provider, model, daily_limit):
    if (provider not in ("api", "chatgpt") or type(daily_limit) is not int
            or not 1 <= daily_limit <= 1000 or (model and not MODEL.fullmatch(model))):
        raise PlanError("plan_invalid")
    with _lock("request", 1), _edit() as data:
        if provider == "chatgpt":
            from src.infrastructure.config.env_manager import env_manager
            if (os.getenv("SKIP_AI_ANALYSIS", "").lower() == "true"
                    or env_manager.get_value("SKIP_AI_ANALYSIS", "false").lower() == "true"):
                raise PlanError("plan_skip")
            account = auth.registration_id()
            if not account:
                raise PlanError("chatgpt_auth_required")
            same = data["provider"] == provider and data["model"] == model and data["account"] == account
            if not model or (not same and data["verified"] != account + "/" + model):
                raise PlanError("plan_test_first")
            data["account"] = account
        else:
            data.update(verified="", account="")
        data.update(provider=provider, model=model, daily_limit=daily_limit)
    return status()


def disconnect():
    with _lock("request", 1):
        if enabled():
            raise PlanError("plan_active")
        with _edit() as data:
            data.update(verified="", account="")
        return auth.disconnect()


def verify(account, model):
    with _edit() as data:
        if not account or auth.registration_id() != account:
            raise PlanError("chatgpt_auth_required")
        data["verified"] = account + "/" + model


def check_available(data, testing=False):
    if not testing and data["provider"] != "chatgpt":
        raise PlanError("plan_changed")
    if data["blocked_until"]:
        raise PlanError("plan_paused")
    if data["used_today"] >= data["daily_limit"]:
        raise PlanError("plan_daily_limit")


def reserve(model, account, testing=False):
    with _edit() as data:
        check_available(data, testing)
        if not testing and (model != data["model"] or account != data["account"]):
            raise PlanError("plan_changed")
        data["used_today"] += 1


def pause(seconds):
    with _edit() as data:
        data["blocked_until"] = max(data["blocked_until"] or 0, int(time.time()) + seconds)


def notify_due():
    with _edit() as data:
        if time.time() - data["last_notice"] < 6 * 3600:
            return False
        data["last_notice"] = int(time.time())
        return True


def current_model():
    data = _read()
    check_available(data)
    if not data["account"] or data["account"] != auth.registration_id():
        raise PlanError("chatgpt_auth_required")
    return data["model"]
