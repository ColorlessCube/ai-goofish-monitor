import asyncio

from src.services import price_history_service as prices
from test_ass_account_flow import scraper as scraper, task
from test_ass_session_client import settings as settings
from test_failure_diagnosis import browser_run as browser_run


def test_history_boundary_and_projection_match_original_reference(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APP_DATABASE_FILE", str(tmp_path / "db.sqlite3"))
    kw = "console test"

    def record(run, items, name=kw):
        return prices.record_market_snapshots(
            keyword=name, task_name="fixture", items=items, run_id=run,
            snapshot_time="2026-12-17T08:00:00", seen_item_ids=set(),
        )

    def item(num, price):
        return {"商品ID": str(num), "当前售价": str(price), "商品标签": ["sample"]}

    assert prices.snapshot_watermark() == 0
    record("r1", [item(1, 10), item(2, 15)])
    record("r2", [item(1, 12), item(3, 17)])
    record("other", [item(1, 0)], name="unrelated")
    boundary = prices.snapshot_watermark()
    baseline = prices.load_price_snapshots(kw)
    # Two pages with the same timestamp. Do not duplicate page one, nor
    # include an independent run that wrote after this one started.
    first = record("current", [item(1, 13)])
    record("concurrent", [item(1, 999)])
    second = record("current", [item(4, 9)])
    compact = prices.load_reference_history(kw, boundary)
    assert len(compact) == len(baseline) == 4
    assert all(set(x) == {"item_id", "price", "snapshot_time", "run_id"} for x in compact)
    for target in (item(1, 13), item(4, 9)):
        args = dict(keyword=kw, item=target, current_market_items=[target])
        assert prices.build_market_reference(
            historical_snapshots=compact + first + second, **args
        ) == prices.build_market_reference(historical_snapshots=baseline + first + second, **args)


def test_idle_and_rejected_runs_skip_history_scan(browser_run, monkeypatch):
    s, guard, state, _ = browser_run
    loads = []
    monkeypatch.setattr(s, "snapshot_watermark", lambda: 999)
    monkeypatch.setattr(s, "load_reference_page", lambda *a: loads.append(a))
    assert asyncio.run(s.scrape_xianyu(task())).status == "success"
    state.overlay = "请使用正常浏览器访问闲鱼"
    assert asyncio.run(s.scrape_xianyu(task())).reason == "site_browser_rejected"
    assert loads == []


def test_quiet_page_still_records_market_observations(browser_run, monkeypatch):
    s, guard, state, _ = browser_run
    item = {"商品链接": "https://www.goofish.com/item?id=123", "商品标题": "sample"}
    recorded = []
    async def parse(*args):
        return [item]
    monkeypatch.setattr(s, "_parse_search_results_json", parse)
    monkeypatch.setattr(s, "load_processed_link_keys", lambda _: {s.get_link_unique_key(item["商品链接"])})
    monkeypatch.setattr(s, "load_reference_page", lambda *a: 1 / 0)
    monkeypatch.setattr(s, "record_market_snapshots", lambda **kw: recorded.extend(kw["items"]) or [])
    assert asyncio.run(s.scrape_xianyu(task())).status == "success"
    assert recorded == [item]


def test_first_new_item_loads_once_and_keeps_current_page(browser_run, monkeypatch):
    s, guard, state, page = browser_run
    submitted = []
    events = []
    snapshots = []
    old = {"item_id": "1", "price": 15, "run_id": "previous", "snapshot_time": "2026-12-15"}

    async def parse(*args):
        return [{"商品ID": str(n), "商品链接": f"https://www.goofish.com/item?id={n}",
                 "商品标题": "sample", "当前售价": "10"} for n in (1, 2)]

    def record(**kwargs):
        events.append("record")
        snapshots.extend({"item_id": row["商品ID"], "price": 10, "run_id": "current",
                          "snapshot_time": "2026-12-17"} for row in kwargs["items"])
        return snapshots

    def load(keyword, through_id, current, item_ids):
        events.append((keyword, through_id))
        assert item_ids == {"1", "2"}
        return prices.ReferencePage(
            {"sample_count": 2}, {"1": [old, current[0]], "2": [current[1]]}, current,
        )

    async def close():
        pass

    monkeypatch.setattr(s, "_parse_search_results_json", parse)
    monkeypatch.setattr(s, "snapshot_watermark", lambda: 41)
    monkeypatch.setattr(s, "record_market_snapshots", record)
    monkeypatch.setattr(s, "load_reference_page", load)
    monkeypatch.setattr(page, "close", close, raising=False)
    monkeypatch.setattr(s.ItemAnalysisDispatcher, "submit", lambda self, job: submitted.append(job), raising=False)
    outcome = asyncio.run(s.scrape_xianyu(task()))
    assert outcome.status == "success" and int(outcome) == 2
    assert events == ["record", ("fixture", 41)]
    contexts = [job.final_record["price_insight"] for job in submitted]
    assert [c["observation_count"] for c in contexts] == [2, 1]
    assert contexts[0]["price_change_amount"] == -5


def test_history_read_error_neither_retries_browser_nor_changes_site_guard(browser_run, monkeypatch, capsys):
    s, guard, state, page = browser_run
    loads = []

    async def parse(*args):
        return [{"商品链接": "https://www.goofish.com/item?id=1", "商品标题": "fixture"}]

    def fail(*args):
        loads.append(args[:2])
        raise OSError("PRIVATE_DB_PATH")

    monkeypatch.setattr(s, "_parse_search_results_json", parse)
    monkeypatch.setattr(s, "snapshot_watermark", lambda: 41)
    monkeypatch.setattr(s, "record_market_snapshots", lambda **kwargs: [])
    monkeypatch.setattr(s, "load_reference_page", fail)
    settings = s._get_rotation_settings(task())
    monkeypatch.setattr(s, "_get_rotation_settings", lambda _: settings | {"proxy_retry_limit": 3})
    result = asyncio.run(s.scrape_xianyu(task()))
    assert result.status == "failed" and result.reason == "price_history_read_failed"
    assert loads == [("fixture", 41)] and state.events.count("initial_json") == 1
    assert guard.successes == 0 and not guard.failures
    assert "PRIVATE_DB_PATH" not in capsys.readouterr().out
