"""Offline Playwright events at the first search boundary."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from src.services import initial_search
from src.services.search_pagination import SEARCH_RESULTS_API_FRAGMENT, is_search_results_response
from test_ass_account_flow import scraper as scraper, task
from test_ass_session_client import settings as settings
from test_failure_diagnosis import browser_run as browser_run


SECRET = "SECRET_COOKIE"
API = "https://example.invalid" + SEARCH_RESULTS_API_FRAGMENT + "?token=" + SECRET
POST = SimpleNamespace(method="POST", url=API, resource_type="xhr")
SCRIPT = SimpleNamespace(method="GET", url="https://example.invalid/" + SECRET, resource_type="script")


@pytest.fixture
def search_run(browser_run, monkeypatch, capsys):
    s, guard, state, page = browser_run
    state.listeners = {}
    state.waits = []
    state.notices = []
    state.clock = 0
    state.on_goto = lambda: None
    state.late_overlay = None
    monkeypatch.setattr(initial_search, "monotonic", lambda: state.clock)
    page.on = state.listeners.__setitem__

    def remove(event, callback):
        assert state.listeners.pop(event) is callback

    page.remove_listener = remove

    async def notify(product, body):
        state.notices.append(body)

    monkeypatch.setattr(s, "send_ntfy_notification", notify)
    record = guard.record_failure
    guard.record_failure = lambda *a, **kw: record(*a, **kw) | {"should_notify": True}

    class Expected:
        async def __aenter__(self):
            self.value = asyncio.get_running_loop().create_future()
            state.pending = self.value
            return self

        async def __aexit__(self, exc_type, *_):
            if exc_type:
                self.value.cancel()
                return
            state.waits.append(True)
            if not self.value.done():
                state.clock = 60
                state.overlay = state.late_overlay
                raise s.PlaywrightTimeoutError(API)

    def expect(predicate, *, timeout):
        state.predicate = predicate
        state.timeout_ms = timeout
        return Expected()

    async def goto(url, *, wait_until, timeout):
        if url.endswith("/"):
            return
        state.navigation = (wait_until, timeout)
        page.url = url
        state.clock = 0.5
        state.on_goto()
        return SimpleNamespace(status=200)

    page.expect_response = expect
    page.goto = goto

    def run():
        config = task() | {"keyword": "mini_login_SECRET_QUERY",
                           "account_rotation": {"retry_limit": 1},
                           "proxy_rotation": {"enabled": False, "retry_limit": 1}}
        result = asyncio.run(s.scrape_xianyu(config))
        output = capsys.readouterr().out
        assert state.listeners == {}
        assert state.predicate is is_search_results_response and state.timeout_ms == 60000
        assert state.navigation == ("domcontentloaded", 60000)
        combined = output + str(state.notices) + str(guard.failures) + result.reason
        assert "SECRET" not in combined and "https://" not in combined and "目标URL" not in output
        lines = [line.split("[InitialSearch] ")[1] for line in output.splitlines() if "[InitialSearch] " in line]
        assert len(lines) == 1
        return result, json.loads(lines[0])

    return s, state, run


def test_response_during_navigation_is_used_and_listeners_removed(search_run):
    _, state, run = search_run

    async def payload():
        state.events.append("json")
        return {"ret": ["SUCCESS"], "data": {"resultList": []}}

    def early_response():
        state.listeners["request"](POST)
        response = SimpleNamespace(url=API, request=POST, ok=True, json=payload)
        state.listeners["response"](response)
        if state.predicate(response):
            state.pending.set_result(response)

    state.on_goto = early_response
    result, diag = run()
    assert result.status == "success" and "wait_selector" in state.events
    assert diag["sent"] == diag["responses"] == 1
    assert diag["navigation_ms"] == 500 and diag["wait_ms"] == 0


@pytest.mark.parametrize("case,phase", [
    ("navigation", "初始搜索导航"),
    ("none", "初始搜索响应：未发起"),
    ("pending", "初始搜索响应：已发无响应"),
    ("failed", "初始搜索响应：请求失败"),
    ("get", "初始搜索响应：疑似匹配变化"),
    ("version", "初始搜索响应：疑似匹配变化"),
])
def test_timeout_stage_reaches_notice_without_changing_reason(search_run, case, phase):
    s, state, run = search_run

    def traffic():
        emit = state.listeners
        emit["pageerror"](RuntimeError(SECRET))
        emit["requestfailed"](SCRIPT)
        emit["response"](SimpleNamespace(url=SCRIPT.url, request=SCRIPT, status=503))
        emit["request"](SimpleNamespace(method="OPTIONS", url=API))
        if case == "navigation":
            raise s.PlaywrightTimeoutError(API)
        if case in ("pending", "failed"):
            emit["request"](POST)
        if case == "failed":
            emit["requestfailed"](POST)
        if case in ("get", "version"):
            request = SimpleNamespace(method="GET" if case == "get" else "POST",
                                      url=API if case == "get" else API.replace("1.0", "2.0"))
            emit["request"](request)
            response = SimpleNamespace(request=request, url=request.url)
            emit["response"](response)
            assert not state.predicate(response)

    state.on_goto = traffic
    result, diag = run()
    assert result.reason == "browser_timeout" and not state.events
    assert diag["phase"] == phase and f"阶段: {phase}" in state.notices[0]
    assert diag["navigation_ms"] == 500
    assert diag["document_status"] == (None if case == "navigation" else 200)
    assert diag["wait_ms"] == (0 if case == "navigation" else 59500)
    assert diag["script_failed"] == 2 and diag["js_errors"] == 1
    assert diag["sent"] == int(case in ("pending", "failed"))
    assert diag["failed"] == int(case == "failed") and diag["responses"] == 0


@pytest.mark.parametrize("overlay,reason", [
    ("mini_login", "site_login_required"),
    ("baxia-dialog", "site_risk_control"),
    ("请使用正常浏览器访问闲鱼", "site_browser_rejected"),
])
@pytest.mark.parametrize("late", [False, True])
def test_explicit_access_evidence_before_wait_or_on_timeout(search_run, overlay, reason, late):
    _, state, run = search_run
    if late:
        state.late_overlay = overlay
    else:
        state.on_goto = lambda: setattr(state, "overlay", overlay)
    result, _ = run()
    assert result.reason == reason
    assert bool(state.waits) == late
    assert not state.clicks and not state.events


def test_broken_diagnostics_do_not_replace_navigation_timeout(search_run):
    s, state, run = search_run
    state.diagnostics_broken = True

    def timeout():
        state.listeners["request"](object())
        raise s.PlaywrightTimeoutError(API)

    state.on_goto = timeout
    result, diag = run()
    assert diag["incomplete"] and result.reason == "browser_timeout"
    assert not state.waits


@pytest.mark.parametrize("error", [asyncio.CancelledError(), TimeoutError(SECRET)])
def test_cleanup_and_original_error_survive_diagnostic_failures(browser_run, monkeypatch, error):
    s, _, _, page = browser_run
    listeners = {}

    def register(event, callback):
        if event == "response":
            raise RuntimeError(SECRET)
        listeners[event] = callback

    def remove(event, callback):
        del listeners[event]
        raise RuntimeError(SECRET)

    def broken_log(_):
        raise RuntimeError(SECRET)

    async def goto(*args, **kwargs):
        raise error

    page.on, page.remove_listener, page.goto = register, remove, goto
    monkeypatch.setattr(initial_search, "log_time", broken_log)
    with pytest.raises(type(error)) as caught:
        asyncio.run(initial_search.InitialSearch().fetch(page, API, s._check_site_access))
    assert caught.value is error
    assert not listeners


@pytest.mark.parametrize("overlay,reason", [
    ("请使用正常浏览器访问闲鱼", "site_browser_rejected"),
    ("baxia-dialog", "site_risk_control"),
])
def test_homepage_refusal_stops_before_search_and_does_not_retry(browser_run, overlay, reason, capsys):
    s, guard, state, page = browser_run
    state.overlay = overlay
    visits = []

    async def visit(url, **kwargs):
        visits.append(url)

    page.goto = visit
    result = asyncio.run(s.scrape_xianyu(task() | {"account_rotation": {"retry_limit": 3}}))
    assert visits == ["https://www.goofish.com/"]
    assert result.status == "failed" and result.reason == reason
    assert guard.failures == [(reason, None)] and not guard.successes
    assert not state.events and not state.clicks
    output = capsys.readouterr().out
    assert "步骤 1" not in output and "SECRET" not in output


def test_delayed_browser_denial_cancels_response_wait(browser_run):
    s, guard, state, page = browser_run
    cancelled = []

    class Pending:
        async def __aenter__(self):
            self.value = asyncio.get_running_loop().create_future()
            return self

        async def __aexit__(self, *args):
            try:
                await self.value
            finally:
                cancelled.append(self.value.cancelled())

    page.expect_response = lambda *a, **kw: Pending()
    original = page.locator

    def locator(selector):
        obj = original(selector)
        if "非法访问" in selector and "baxia-dialog" in selector:
            async def delayed(**kwargs):
                state.overlay = "请使用正常浏览器访问闲鱼"
            obj.wait_for = delayed
        return obj

    page.locator = locator
    result = asyncio.run(asyncio.wait_for(s.scrape_xianyu(task()), 2))
    assert result.reason == "site_browser_rejected" and cancelled == [True]
    assert guard.failures == [("site_browser_rejected", None)]
    assert not state.clicks and not state.events


def test_display_failure_is_specific_and_does_not_fall_back(browser_run, monkeypatch):
    from contextlib import asynccontextmanager
    s, guard, state, _ = browser_run
    calls = []

    @asynccontextmanager
    async def missing(**kwargs):
        calls.append(kwargs)
        raise s.BrowserDisplayError("SENSITIVE")
        yield

    monkeypatch.setattr(s, "RUN_HEADLESS", False)
    monkeypatch.setattr(s, "RUNNING_IN_DOCKER", True)
    monkeypatch.setattr(s, "browser_display", missing)
    result = asyncio.run(s.scrape_xianyu(task()))
    assert result.reason == "browser_display_unavailable"
    assert guard.failures == [(result.reason, None)]
    assert calls == [dict(headless=False, docker=True)] and not state.events


def test_browser_refusal_reaches_ass_notice_and_preserves_pause_threshold(browser_run, monkeypatch, tmp_path):
    from src.failure_guard import FailureGuard
    s, _, state, _ = browser_run
    state.overlay = "请使用正常浏览器访问闲鱼"
    guard = FailureGuard(str(tmp_path / "guard.json"), threshold=3)
    monkeypatch.setattr(s, "FAILURE_GUARD", guard)
    notices = []

    async def notify(product, body):
        notices.append((product["商品标题"], body))
    monkeypatch.setattr(s, "send_ntfy_notification", notify)
    for i in range(3):
        result = asyncio.run(s.scrape_xianyu(task()))
        assert result.reason == "site_browser_rejected"
        assert len(notices) == int(i == 2)
    assert "闲鱼拒绝当前浏览器" in notices[0][0]
    assert "阶段: 首页访问" in notices[0][1]
    assert "登录失效" not in str(notices)
    assert asyncio.run(s.scrape_xianyu(task())).status == "paused"
