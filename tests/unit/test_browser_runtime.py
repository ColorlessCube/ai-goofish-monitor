"""No browser, ASS credentials or live traffic are required."""
import asyncio
import json
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.services import browser_runtime as runtime
from test_ass_account_flow import scraper as scraper, task
from test_ass_session_client import settings as settings
from test_failure_diagnosis import browser_run as browser_run


def trace(output):
    records = [json.loads(line.split("[BrowserStartup] ")[1]) for line in output.splitlines()
               if "[BrowserStartup] " in line]
    assert len(records) == 1
    return records[0]


@pytest.mark.parametrize("override,expected", [
    ("chromium", "chromium"), (" CHROME ", "chrome"), ("MsEdge", "msedge"),
    ("", "chromium"),
])
def test_channel_precedence(scraper, monkeypatch, override, expected):
    s, _ = scraper
    monkeypatch.setattr(s, "RUNNING_IN_DOCKER", True)
    monkeypatch.setattr(s, "LOGIN_IS_EDGE", True)
    monkeypatch.setenv("BROWSER_CHANNEL", override)
    assert s._resolve_browser_channel() == expected


def test_invalid_channel_stops_before_ass_without_echoing_input(scraper, monkeypatch, capsys):
    s, guard = scraper
    monkeypatch.setenv("BROWSER_CHANNEL", "chromium --SECRET")
    monkeypatch.setattr(s.AssSessionSettings, "from_env", lambda: pytest.fail("must not read ASS"))
    result = asyncio.run(s.scrape_xianyu(task()))
    assert result.reason == "browser_channel_invalid"
    assert guard.failures == [(result.reason, None)]
    output = capsys.readouterr().out
    assert "SECRET" not in output
    assert trace(output)["stopped_at"] == "configuration"


def test_docker_crash_storage_is_scoped_to_attempt():
    mode = runtime.BrowserRuntime(channel="chromium", headless=False, docker=True)
    with ExitStack() as stack:
        def directory():
            opts = mode.launch_options(stack, {})
            assert "--disable-crash-reporter" in opts["args"]
            assert "--disable-breakpad" in opts["args"]
            assert not any(arg.startswith("--disable-features") for arg in opts["args"])
            value, = [arg.split("=", 1)[1] for arg in opts["args"] if arg.startswith("--crash-dumps-dir=")]
            path = Path(value)
            assert path.is_dir() and path.stat().st_mode & 0o777 == 0o700
            return path
        a, b = directory(), directory()
        assert a != b
    assert not a.exists() and not b.exists()
    with ExitStack() as stack:
        local = runtime.BrowserRuntime("chrome", True, False)
        assert local.launch_options(stack, {}) == dict(channel="chrome", headless=True, args=[])


@pytest.mark.parametrize("headless", [True, False])
def test_ass_launch_and_timings_are_safe(browser_run, monkeypatch, capsys, headless):
    s, _, _, _ = browser_run
    monkeypatch.setenv("BROWSER_CHANNEL", "chromium")
    monkeypatch.setattr(s, "RUN_HEADLESS", headless)
    monkeypatch.setattr(s, "RUNNING_IN_DOCKER", True)
    launched = []

    @asynccontextmanager
    async def display(**settings):
        assert settings == dict(headless=headless, docker=True)
        yield {} if headless else {"env": {"XAUTHORITY": "SECRET", "DISPLAY": ":87"}}

    async def close():
        pass

    async def launch(**kwargs):
        launched.append(kwargs)
        return SimpleNamespace(version="153.0.8010.12", close=close)

    @asynccontextmanager
    async def playwright():
        yield SimpleNamespace(chromium=SimpleNamespace(launch=launch))

    monkeypatch.setattr(s, "browser_display", display)
    monkeypatch.setattr(s, "async_playwright", playwright)
    result = asyncio.run(s.scrape_xianyu(task()))
    assert result.status == "success" and len(launched) == 1
    assert launched[0]["channel"] == "chromium" and launched[0]["headless"] is headless
    assert ("env" in launched[0]) is not headless
    assert "--disable-web-security" not in launched[0]["args"]
    output = capsys.readouterr().out
    assert "history_boundary_ms=" in output and "dedup_ms=" in output
    assert "SECRET" not in output and "XAUTHORITY" not in output
    diag = trace(output)
    assert diag["xvfb"] is not headless and diag["headless"] is headless
    assert diag["version"] == "153.0.8010.12" and diag["channel"] == "chromium"
    assert diag["stopped_at"] is None
    for field in ("ass_read", "display", "playwright", "launch", "context", "page",
                  "home_navigation", "home_check", "total"):
        assert diag[field + "_ms"] >= 0


def test_known_refusal_never_logged_as_unknown(browser_run, capsys):
    s, _, state, _ = browser_run
    state.overlay = "请使用正常浏览器访问闲鱼"
    result = asyncio.run(s.scrape_xianyu(task()))
    assert result.reason == "site_browser_rejected"
    output = capsys.readouterr().out
    assert "browser_operation_failed" not in output and "未知错误" not in output
    assert trace(output)["stopped_at"] == "home_check"


def test_trace_handles_malformed_version_and_partial_startup(monkeypatch, capsys):
    times = iter([10.0, 11.5, 15.5])
    monkeypatch.setattr(runtime, "monotonic", lambda: next(times))
    timer = runtime.BrowserStartup(attempt=1, headless=True, docker=True)
    timer.begin("launch")
    timer.browser_started(SimpleNamespace(version="153.0.0.0 SECRET"))
    timer.finish()
    timer.finish()
    output = capsys.readouterr().out
    assert "SECRET" not in output
    event = trace(output)
    assert event["stopped_at"] == "launch" and event["version"] is None
    assert event["launch_ms"] == 4000 and event["total_ms"] == 5500

def test_cli_startup_without_network_or_real_config(tmp_path, monkeypatch, capsys):
    import runpy
    import sys

    import src.scraper as real_scraper

    async def offline(**kwargs):
        return 0

    config = tmp_path / "tasks.json"
    config.write_text(json.dumps([task() | {"decision_mode": "keyword", "enabled": True}]))
    cli = Path(__file__).parents[2] / "spider_v2.py"
    monkeypatch.setattr(real_scraper, "scrape_xianyu", offline)
    monkeypatch.setattr(sys, "argv", [str(cli), "--config", str(config)])
    runpy.run_path(str(cli), run_name="__main__")
    output = capsys.readouterr().out
    marks = [line for line in output.splitlines() if "[TaskStartup]" in line]
    assert len(marks) == 2 and "imports_ms=" in marks[0]
    assert "config_ms=" in marks[1] and "prepare_ms=" in marks[1]
    assert str(config) not in str(marks)


def test_failed_ass_snapshot_has_timing_without_browser_boot(scraper, monkeypatch, capsys, tmp_path):
    s, guard = scraper
    guard.path = str(tmp_path / "guard.json")

    async def no_notify(*args, **kw):
        pass

    def fail_read():
        raise s.AssCredentialsError("ass_unavailable")

    monkeypatch.setattr(s, "_notify_source_failure", no_notify)
    monkeypatch.setattr(s.AssSessionSettings, "from_env", fail_read)
    monkeypatch.setattr(s, "async_playwright", lambda: pytest.fail("must not launch a browser"))
    result = asyncio.run(s.scrape_xianyu(task()))
    assert result.status == "source_unavailable" and not guard.failures
    diag = trace(capsys.readouterr().out)
    assert diag["stopped_at"] == "ass_read" and diag["ass_read_ms"] >= 0
    assert "launch_ms" not in diag and diag["version"] is None
