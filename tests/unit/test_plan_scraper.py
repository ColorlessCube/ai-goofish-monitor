"""Offline scheduler boundaries for credential, quota and analysis failures."""
import asyncio
from unittest.mock import AsyncMock

from test_ass_account_flow import scraper as scraper, task
from test_ass_session_client import settings as settings
from test_failure_diagnosis import browser_run as browser_run


def _plan(s, monkeypatch, target=("chatgpt", "model", "registration")):
    monkeypatch.setattr(s.chatgpt_policy, "enabled", lambda: True)
    monkeypatch.setattr(s.chatgpt_policy, "notify_due", lambda: False)
    monkeypatch.setattr(s.pending_analysis, "current_target", lambda: target)


def test_unavailable_plan_stops_before_browser_or_site_failure(browser_run, monkeypatch):
    s, guard, state, _ = browser_run
    _plan(s, monkeypatch, ("unavailable", "", ""))
    result = asyncio.run(s.scrape_xianyu(task()))
    assert result.status == "failed" and result.reason == "ai_unavailable"
    assert not state.events and not guard.successes and not guard.failures
    result = asyncio.run(s.scrape_xianyu(task() | {"decision_mode": "keyword"}))
    assert result.status == "success" and guard.successes == 1


def test_failed_jobs_do_not_count_as_browser_fault_or_success(browser_run, monkeypatch):
    s, guard, _, _ = browser_run
    _plan(s, monkeypatch)
    config = {}
    replay = AsyncMock()

    class Dispatcher:
        pending_count = 1

        def __init__(self, **kwargs):
            config.update(kwargs)

        async def join(self):
            pass

    monkeypatch.setattr(s, "SKIP_AI_ANALYSIS", True)
    monkeypatch.setattr(s, "ItemAnalysisDispatcher", Dispatcher)
    monkeypatch.setattr(s.pending_analysis, "retry_pending", replay)
    result = asyncio.run(s.scrape_xianyu(task() | {"instance_id": "f"}))
    assert config["skip_ai_analysis"] is False and config["concurrency"] == 1
    assert config["initial_target"] == ("chatgpt", "model", "registration")
    assert result.reason == "ai_analysis_pending"
    assert not guard.failures and not guard.successes and not replay.called


def test_quiet_task_repairs_only_small_backlog(browser_run, monkeypatch):
    s, guard, _, _ = browser_run
    _plan(s, monkeypatch)
    replay = AsyncMock(return_value={"recovered": 1, "failed": 0})
    monkeypatch.setattr(s.pending_analysis, "retry_pending", replay)
    result = asyncio.run(s.scrape_xianyu(task() | {"instance_id": "f"}))
    assert result.status == "success" and guard.successes == 1
    assert replay.await_count == 1 and replay.call_args.kwargs["limit"] == 2
    assert replay.call_args.kwargs["notifier"] == s.send_ntfy_notification


def test_access_rejection_does_not_replay_pending(browser_run, monkeypatch):
    s, guard, state, _ = browser_run
    _plan(s, monkeypatch)
    state.overlay = "请使用正常浏览器访问闲鱼"
    replay = AsyncMock()
    monkeypatch.setattr(s.pending_analysis, "retry_pending", replay)
    result = asyncio.run(s.scrape_xianyu(task() | {"instance_id": "f"}))
    assert result.reason == "site_browser_rejected" and not replay.called
    assert guard.failures == [("site_browser_rejected", None)]
