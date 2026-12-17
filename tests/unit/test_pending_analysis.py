import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from src.infrastructure.persistence.sqlite_connection import init_schema, sqlite_connection
from src.services import pending_analysis as pending
from src.services.item_analysis_dispatcher import ItemAnalysisDispatcher, ItemAnalysisJob
from src.services.result_storage_service import save_result_record, load_processed_link_keys


@pytest.fixture()
def task(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(pending, "current_target", lambda: ("chatgpt", "fixture", "first"))
    monkeypatch.setenv("APP_DATABASE_FILE", str(tmp_path / "storage.sqlite3"))
    monkeypatch.setenv("GOOFISH_PROMPTS_DIR", str(tmp_path / "prompts"))
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts/base.txt").write_text("Use {{CRITERIA_SECTION}}")
    (tmp_path / "prompts/rules.txt").write_text("rules")
    with sqlite_connection() as conn:
        init_schema(conn)
        conn.execute("""INSERT INTO tasks
            (id, instance_id, task_name, enabled, keyword, analyze_images, max_pages,
             personal_only, ai_prompt_base_file, ai_prompt_criteria_file, account_strategy,
             free_shipping, decision_mode, keyword_rules_json, is_running)
            VALUES (0,'first','demo',1,'items',0,1,0,'base.txt','rules.txt','ass',0,'ai','[]',1)""")
        conn.commit()
    return {"id": 0, "instance_id": "first", "config_version": 1,
            "keyword": "items", "task_name": "demo", "ai_prompt_text": "Use rules"}


def record(index):
    return {"搜索关键字": "items", "任务名称": "demo", "爬取时间": "2026-12-17",
            "商品信息": {"商品ID": str(index), "商品链接": f"https://www.goofish.com/item?id={index}"}}


def enqueue(count=1):
    async def run():
        analyzer = AsyncMock(side_effect=RuntimeError("SENSITIVE"))
        notify = AsyncMock()
        dispatcher = ItemAnalysisDispatcher(
            concurrency=1, skip_ai_analysis=False, seller_loader=AsyncMock(),
            image_downloader=AsyncMock(), ai_analyzer=analyzer, notifier=notify, saver=save_result_record)
        for i in range(count):
            dispatcher.submit(ItemAnalysisJob(
                "items", "demo", "ai", False, "Use rules", (), record(i),
                None, None, "", 0, "first", 1))
        await dispatcher.join()
        assert dispatcher.pending_count == count and dispatcher.completed_count == 0
        assert analyzer.await_count == 1 and not notify.called
    asyncio.run(run())


def load_one():
    with sqlite_connection() as db:
        return json.loads(db.execute("SELECT raw_json FROM result_items ORDER BY id").fetchone()[0])


def test_batch_is_durable_replay_is_bounded_and_idempotent(task, monkeypatch):
    enqueue(3)
    assert len(load_processed_link_keys("items")) == 3
    assert load_one()["ai_analysis"]["pending"] and "SENSITIVE" not in str(load_one())
    notify = AsyncMock()
    infer = AsyncMock(return_value={"is_recommended": True, "reason": "yes"})
    monkeypatch.setattr(pending, "_inference", infer)
    plan = pending.preview(0)
    stats = asyncio.run(pending.retry_pending(task, limit=2, notifier=notify))
    assert stats["recovered"] == stats["recommended"] == notify.await_count == 2
    assert len(pending.preview(0).rows) == 1
    assert "ai_analysis" not in infer.call_args.args[0]
    assert load_one()["_original_ai_analysis"]["pending"]
    assert load_one()["ai_analysis"]["is_recommended"]
    assert asyncio.run(pending.execute(plan, notifier=notify))["failed"] == 1
    assert notify.await_count == infer.await_count == 2


@pytest.mark.parametrize("change", ["version", "instance", "prompt", "status", "raw_json"])
def test_concurrent_change_cannot_overwrite_or_notify(task, monkeypatch, tmp_path, change):
    enqueue()

    async def change_during_inference(*args):
        if change == "prompt":
            (tmp_path / "prompts/rules.txt").write_text("replacement")
        else:
            with sqlite_connection() as conn:
                conn.execute({
                    "version": "UPDATE tasks SET config_version=2",
                    "instance": "UPDATE tasks SET instance_id='second'",
                    "status": "UPDATE result_items SET status='hidden'",
                    "raw_json": """UPDATE result_items SET raw_json='{}'""",
                }[change])
                conn.commit()
        return {"is_recommended": True, "reason": "yes"}

    monkeypatch.setattr(pending, "_inference", change_during_inference)
    notify = AsyncMock()
    stats = asyncio.run(pending.retry_pending(task, notifier=notify))
    assert stats["failed"] == 1 and not notify.called
    assert not load_one().get("ai_analysis", {}).get("is_recommended")


def test_legacy_requires_explicit_ids_and_never_notifies(task, monkeypatch):
    old = {"is_recommended": False, "analysis_source": "ai", "error": "Connection error."}
    asyncio.run(save_result_record(record(0) | {"ai_analysis": old}, "items"))
    asyncio.run(save_result_record(record(1) | {"ai_analysis": {"is_recommended": False,
                                                               "analysis_source": "ai"}}, "items"))
    assert not pending.preview(0).rows
    with pytest.raises(ValueError):
        pending.preview(0, legacy=True)
    plan = pending.preview(0, ids=(1, 2), legacy=True)
    assert list(plan.rows) == [1]
    monkeypatch.setattr(pending, "_inference", AsyncMock(return_value={"is_recommended": True, "reason": "ok"}))
    notify = AsyncMock()
    stats = asyncio.run(pending.execute(plan, notifier=notify))
    assert stats["recovered"] == 1 and not notify.called
    assert load_one()["_original_ai_analysis"] == old
    assert not pending.preview(0, ids=(1,), legacy=True).rows


def test_concurrent_retry_and_provider_failure_use_lock_and_backoff(task, monkeypatch):
    enqueue()
    plan = pending.preview(0)
    other = []

    async def unavailable(*args):
        other.append(await pending.execute(plan))
        raise RuntimeError("unavailable")

    monkeypatch.setattr(pending, "_inference", unavailable)
    assert asyncio.run(pending.retry_pending(task))["failed"] == 1
    assert other[0]["busy"]
    assert asyncio.run(pending.retry_pending(task))["attempted"] == 0
    assert pending.preview(0).rows  # only manual replay while cooling down


def test_cli_requires_matching_preview_before_manual_batch(task, monkeypatch, tmp_path, capsys):
    import sys
    from scripts import retry_pending_analysis as cli

    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(cli, "load_dotenv", lambda *_: None)
    enqueue()
    infer = AsyncMock(return_value={"is_recommended": False, "reason": "not suitable"})
    monkeypatch.setattr(pending, "_inference", infer)
    argv = ["retry_pending_analysis.py", "--task-id", "0"]
    monkeypatch.setattr(sys, "argv", argv)
    assert cli.main() == 0
    preview = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert preview["dry_run"] and preview["ids"] == [1] and not infer.called
    monkeypatch.setattr(sys, "argv", argv + ["--apply", "wrong"])
    with pytest.raises(SystemExit):
        cli.main()
    assert not infer.called
    monkeypatch.setattr(sys, "argv", argv + ["--apply", preview["revision"]])
    assert cli.main() == 0 and infer.await_count == 1
    with pytest.raises(SystemExit):
        cli.main()
    assert infer.await_count == 1


def test_notification_failure_does_not_replay_success(task, monkeypatch):
    enqueue()
    notify = AsyncMock(side_effect=RuntimeError("unknown_send_status"))
    infer = AsyncMock(return_value={"is_recommended": True, "reason": "fixture"})
    monkeypatch.setattr(pending, "_inference", infer)
    stats = asyncio.run(pending.retry_pending(task, notifier=notify))
    assert stats["notification_errors"] == stats["recovered"] == 1
    assert asyncio.run(pending.retry_pending(task, notifier=notify))["attempted"] == 0
    assert notify.await_count == 1


@pytest.mark.parametrize("target", [("api", "", ""), ("chatgpt", "new", "first"), ("chatgpt", "fixture", "second")])
def test_replay_bound_to_registration_and_model(task, monkeypatch, target):
    enqueue()
    original = pending.preview(0)
    infer = AsyncMock()
    monkeypatch.setattr(pending, "_inference", infer)
    monkeypatch.setattr(pending, "current_target", lambda: target)
    assert pending.preview(0).revision != original.revision
    assert not pending.preview(0, automatic=True).rows
    assert asyncio.run(pending.execute(original))["failed"] == 1
    assert not infer.called


def test_persisted_images_are_restricted_and_replay_forces_plan(task, monkeypatch):
    import sys
    from types import SimpleNamespace

    analyzer = AsyncMock(return_value={"model_provider": "chatgpt", "model": "fixture", "is_recommended": False})
    monkeypatch.setitem(sys.modules, "src.ai_handler", SimpleNamespace(
        get_ai_analysis=analyzer, validate_ai_response_format=lambda _: True,
    ))
    item = record(3)
    item["商品信息"]["商品图片列表"] = ["http://127.0.0.1/local"]
    with pytest.raises(ValueError, match="image_unavailable"):
        asyncio.run(pending._inference(item, "prompt", True, pending.current_target()))
    assert not analyzer.called
    result = asyncio.run(pending._inference(item, "prompt", False, pending.current_target()))
    assert result["is_recommended"] is False and analyzer.call_args.kwargs["require_chatgpt"] is True
    analyzer.return_value["model"] = "other"
    with pytest.raises(ValueError, match="analysis_unavailable"):
        asyncio.run(pending._inference(item, "prompt", False, pending.current_target()))
