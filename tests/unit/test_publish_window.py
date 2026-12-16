"""Offline coverage of the one-day option and the final result boundary."""
import asyncio
from types import SimpleNamespace

import pytest

from src.services import publish_window as window
from test_ass_account_flow import scraper as scraper, task
from test_ass_session_client import settings as settings
from test_failure_diagnosis import browser_run as browser_run

NOW = 1_800_000_000_000


def row(stamp):
    return {"data": {"item": {"main": {"clickParam": {"args": {"publishTime": stamp}}}}}}


def payload(*items):
    return {"ret": ["SUCCESS::ok"], "data": {"resultList": list(items)}}


def test_window_boundaries_and_invalid_data_preserve_original():
    current, oldest = row(NOW), row(str(NOW - window.DAY_MS))
    original = payload(current, row(NOW + 1), row("not-a-time"), oldest,
                       row(NOW - window.DAY_MS - 1), {}, row(None), row(str(NOW // 1000)))
    filtered = window.filter_last_day(original, now_ms=NOW)
    assert filtered == payload(current, oldest)
    assert len(original["data"]["resultList"]) == 8
    assert window.filter_last_day(payload(), now_ms=NOW) == payload()
    assert window.filter_last_day(payload(row(NOW - 2 * window.DAY_MS)), now_ms=NOW) == payload()


@pytest.mark.parametrize("bad", [
    {}, {"data": {}}, payload(row(True)), payload(row("１２３４５６７８９０１２３")),
    payload(row(NOW + 1)), payload({}, row(None), row("SECRET")),
])
def test_missing_or_unusable_times_are_not_empty_success(bad):
    with pytest.raises(window.SearchResultError, match="^site_search_invalid$"):
        window.filter_last_day(bad, now_ms=NOW)


@pytest.mark.parametrize("options,requested,expected", [
    (("1天内", "3天内"), "1天内", "1天内"),
    (("3天内", "7天内"), "1天内", "3天内"),
    (("7天内",), "1天内", None),
    (("3天内",), "7天内", "7天内"),
])
def test_exact_visibility_and_legacy_compatibility(options, requested, expected):
    class Menu:
        def locator(self, selector):
            async def visible():
                return any(selector == f':text-is("{name}"):visible' for name in options)
            async def ready(**kwargs):
                assert kwargs == {"state": "visible", "timeout": 5000}
            return SimpleNamespace(first=SimpleNamespace(is_visible=visible, wait_for=ready))
    if expected is None:
        with pytest.raises(window.PlaywrightTimeoutError):
            asyncio.run(window.choose_publish_option(Menu(), requested))
    else:
        assert asyncio.run(window.choose_publish_option(Menu(), requested)) == expected


def test_old_page_does_not_hide_recent_results_on_next_page(browser_run, monkeypatch):
    s, guard, state, page = browser_run
    monkeypatch.setattr(window, "time_ns", lambda: NOW * 1_000_000)
    shown = []
    original_locator = page.locator
    def locate(selector):
        if selector in (':text-is("3天内"):visible', ':text-is("1天内"):visible'):
            async def visible():
                return "3天内" in selector
            return SimpleNamespace(first=SimpleNamespace(is_visible=visible))
        return original_locator(selector)
    page.locator = locate

    async def click(selector, **kwargs):
        state.clicks.append(selector)
    page.click = click
    initial = payload(row(NOW))
    old = row(NOW - 2 * window.DAY_MS)
    current = row(NOW - 1000)
    pages = iter([initial, payload(old), payload(old, current, {})])

    class Response:
        ok = True
        async def json(self):
            return next(pages)

    class Expect:
        async def __aenter__(self):
            self.value = asyncio.get_running_loop().create_future()
            self.value.set_result(Response())
            return self
        async def __aexit__(self, *args):
            pass

    page.expect_response = lambda *a, **kw: Expect()
    async def advance(**kwargs):
        return SimpleNamespace(advanced=True, response=Response())
    monkeypatch.setattr(s, "advance_search_page", advance)

    async def parse(data, source):
        shown.append(data)
        return [{"商品链接": "https://www.goofish.com/item?id=42", "商品标题": "fixture"}]
    monkeypatch.setattr(s, "_parse_search_results_json", parse)
    snapshots = []
    monkeypatch.setattr(s, "record_market_snapshots", lambda **kw: snapshots.extend(kw["items"]) or [])
    monkeypatch.setattr(s, "load_processed_link_keys", lambda _: {s.get_link_unique_key("https://www.goofish.com/item?id=42")})
    result = asyncio.run(s.scrape_xianyu(task() | {"new_publish_option": "1天内", "max_pages": 2}))
    assert 'text="3天内"' in state.clicks
    assert result.status == "success" and guard.successes == 1
    assert shown == [payload(current)] and len(snapshots) == 1


@pytest.mark.parametrize("invalid", [
    {"ret": ["FAIL_UNKNOWN::SECRET"], "data": {"resultList": []}},
    {"ret": ["SUCCESS"], "data": {}}, {"data": {"resultList": "SECRET"}}, [],
])
def test_bad_result_is_not_a_successful_empty_page(scraper, invalid):
    s, _ = scraper
    with pytest.raises(window.SearchResultError, match="^site_search_invalid$"):
        s._validate_search_data(invalid)
    s._validate_search_data(payload())


def test_search_failure_stops_before_filters_without_leaking_ret(browser_run, capsys):
    s, guard, state, _ = browser_run
    state.ret = ["FAIL_UNEXPECTED::SECRET"]
    result = asyncio.run(s.scrape_xianyu(task() | {"personal_only": True}))
    assert result.status == "failed" and result.reason == "site_search_invalid"
    assert not guard.successes and guard.failures == [(result.reason, None)]
    assert not state.clicks and "SECRET" not in capsys.readouterr().out


def test_price_filter_missing_never_falls_back_to_initial_results(browser_run):
    s, guard, state, _ = browser_run
    result = asyncio.run(s.scrape_xianyu(task() | {"min_price": "2200", "max_price": "2700"}))
    assert result.status == "failed" and result.reason == "browser_timeout"
    assert guard.failures == [("browser_timeout", None)] and not guard.successes


def test_http_200_business_refusal_is_not_overwritten_by_next_filter(browser_run):
    s, guard, state, page = browser_run

    async def click(selector, **kwargs):
        state.clicks.append(selector)
        if selector == 'text="1天内"':
            state.ret = ["FAIL_SYS_USER_VALIDATE::SECRET"]

    page.click = click
    result = asyncio.run(s.scrape_xianyu(task() | {"new_publish_option": "1天内", "personal_only": True}))
    assert result.reason == "site_risk_control" and not guard.successes
    assert "text=个人闲置" not in state.clicks
