"""Check that incremental pricing matches the full, ordered history."""

import sqlite3

import pytest

from src.infrastructure.persistence.sqlite_connection import SCHEMA_STATEMENTS, init_schema
from src.services import price_history_service as prices


@pytest.fixture
def history(tmp_path, monkeypatch):
    path = tmp_path / "prices.sqlite"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APP_DATABASE_FILE", str(path))
    prices.snapshot_watermark()
    return path


def observe(run, pairs, stamp="2026-12-28T10:00:00", keyword="console"):
    return prices.record_market_snapshots(
        keyword=keyword, task_name="test", run_id=run, snapshot_time=stamp,
        items=[{"商品ID": key, "当前售价": price} for key, price in pairs],
    )


def compare(boundary, current, baseline, targets):
    candidates = [{"商品ID": key, "当前售价": 15.5} for key in targets]
    page = prices.load_reference_page("console", boundary, current, set(targets))
    for target in candidates:
        args = dict(keyword="console", item=target, current_market_items=candidates)
        assert prices.build_market_reference(
            historical_snapshots=page, **args
        ) == prices.build_market_reference(historical_snapshots=baseline + current, **args)
    return page


def test_first_run_snapshot_is_not_counted_twice(history):
    current = observe("now", [("a", 13), ("b", 0)])
    result = compare(0, current, [], ["a", "b", "unseen"])
    assert len(result.items["a"]) == 1
    assert result.summary["sample_count"] == 2


def test_page_boundaries_concurrent_inserts_and_out_of_order_observations(history):
    observe("a", [("x", 11), ("z", 20), ("legacy", 90)])
    observe("b", [("x", 0), ("z", 5)])
    observe("older", [("x", 0.2)], "2025-01-01")
    observe("a", [("x", 300)], keyword="other")
    boundary = prices.snapshot_watermark()
    baseline = prices.load_price_snapshots("console")
    first = observe("now", [("x", 12), ("new", 14)])
    observe("concurrent", [("z", 666), ("unrelated", 42)], "2026-12-29")
    observe("backfill", [("legacy", 22)], "2024-01-01")
    page = compare(boundary, first, baseline, ["x", "z", "unrelated", "new"])
    assert page.summary["sample_count"] == 4
    assert "unrelated" not in page.items
    second = observe("now", [("extra", 55)])
    compare(boundary, first + second, baseline, ["extra", "x", "legacy"])
    compare(boundary, [], baseline, ["z", "x", "legacy"])


def test_duplicate_run_and_delete_do_not_leave_stale_prices(history):
    observe("stamp", [("x", 6), ("y", 7)])
    observe("stamp", [("x", 900)])
    observe("older", [("x", 31)], "2024-01-01")
    baseline = prices.load_price_snapshots("console")
    assert len(baseline) == 3
    boundary = prices.snapshot_watermark()
    current = observe("stamp", [("z", 8)])
    compare(boundary, current, baseline, ["x", "z"])
    assert prices.delete_price_snapshots("console") == 4
    observe("active", [("x", 55)], keyword="other")
    assert compare(prices.snapshot_watermark(), [], [], ["x"]).summary["sample_count"] == 0


def test_upgrades_existing_snapshots_once_and_uses_covering_indexes(tmp_path):
    with sqlite3.connect(tmp_path / "legacy.db") as db:
        for statement in SCHEMA_STATEMENTS:
            db.execute(statement)
        db.execute("CREATE INDEX idx_snapshots_keyword_time ON price_snapshots(keyword_slug,snapshot_time DESC)")
        db.executemany("""
            INSERT INTO price_snapshots(keyword_slug,keyword,task_name,snapshot_time,
                snapshot_day,run_id,item_id,price,tags_json)
            VALUES ('console','console','test',?,'day',?,'x',?,'[]')
        """, [("2025", "a", 3), ("2024", "b", 2), ("2025", "c", 4)])
        db.commit()
        init_schema(db)
        init_schema(db)
        assert db.execute("SELECT first_id,last_id,price FROM price_reference_latest").fetchall() == [(2, 3, 4)]
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        for predicate, index in [("", "idx_price_reference_cover"),
                                 (" AND item_id='x'", "idx_price_item_cover")]:
            plan = db.execute("""
                EXPLAIN QUERY PLAN SELECT item_id,price,snapshot_time,run_id FROM price_snapshots
                WHERE keyword_slug='console' AND id<=8
            """ + predicate + " ORDER BY snapshot_time,id").fetchall()
            assert any("COVERING INDEX " + index in row[-1] for row in plan)
            assert not any("TEMP B-TREE" in row[-1] for row in plan)


def test_reference_does_not_walk_an_unrelated_items_history(history):
    with sqlite3.connect(history) as db:
        db.executemany("""
            INSERT INTO price_snapshots(keyword_slug,keyword,task_name,snapshot_time,
                snapshot_day,run_id,item_id,price,tags_json)
            VALUES ('console','console','test','2025','day',?,'old',10,'[]')
        """, [(str(i),) for i in range(4000)])
    boundary = prices.snapshot_watermark()
    current = observe("now", [("x", 4)])
    ops = []
    from contextlib import contextmanager
    connect = prices.sqlite_connection

    @contextmanager
    def measured():
        with connect() as db:
            db.set_progress_handler(lambda: ops.append(1) or 0, 100)
            yield db

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(prices, "sqlite_connection", measured)
        page = prices.load_reference_page("console", boundary, current, {"x"})
    assert len(ops) < 30
    assert page.summary["sample_count"] == 2
    assert list(page.items) == ["x"]
