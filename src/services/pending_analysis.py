"""Re-analyze saved items without re-crawling or trusting a prior model response."""
from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import dataclass, field
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from urllib.parse import urlsplit

import httpx

from src.infrastructure.persistence.sqlite_connection import get_database_path
from src.infrastructure.persistence.storage_names import build_result_filename
from src.services.prompt_assets import asset_lock, directory, read_at
from src.services.result_blacklist_service import match_blacklist_keywords
from src.services.result_storage_service import _load_blacklist_keywords_from_conn


def current_target():
    """Read the active plan. An unavailable destination is safe to preview only."""
    from src.services import chatgpt_auth, chatgpt_policy

    try:
        if not chatgpt_policy.enabled():
            return ("api", "", "")
        return ("chatgpt", chatgpt_policy.current_model(), chatgpt_auth.registration_id())
    except (chatgpt_policy.PlanError, chatgpt_auth.ChatGPTAuthError, OSError):
        return ("unavailable", "", "")


def target_hash(target):
    return sha256(json.dumps(target).encode()).hexdigest()


@dataclass(frozen=True)
class RetryPlan:
    task_id: int
    binding: dict
    rows: dict[int, str] = field(repr=False)
    target: tuple[str, str, str] = field(repr=False)
    legacy: bool = False

    @property
    def ready(self):
        return self.target[0] == "chatgpt" and all(self.target)

    @property
    def revision(self):
        return sha256(json.dumps([self.binding, self.rows, self.legacy, self.target], sort_keys=True).encode()).hexdigest()


def _connect(*, write=False):
    # Fail closed if a CLI invocation points at a missing DB. No implicit setup.
    uri = Path(get_database_path()).resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _task(conn, fd, task_id):
    row = conn.execute(
        "SELECT * FROM tasks WHERE id=? AND enabled=1 AND decision_mode='ai'", (task_id,)
    ).fetchone()
    if not row or not row["instance_id"]:
        raise ValueError("task_unavailable")
    prompt = read_at(fd, row["ai_prompt_base_file"]).replace(
        "{{CRITERIA_SECTION}}", read_at(fd, row["ai_prompt_criteria_file"])
    )
    return {
        "task_id": task_id, "instance_id": row["instance_id"],
        "config_version": row["config_version"],
        "prompt_hash": sha256(prompt.encode()).hexdigest(),
        "task_name": row["task_name"], "keyword": row["keyword"],
        "analyze_images": bool(row["analyze_images"]),
    }, prompt


def _eligible(raw, binding, legacy, blacklist, automatic, target):
    record = json.loads(raw)
    analysis = record.get("ai_analysis") or {}
    if (record.get("任务名称") != binding["task_name"] or record.get("搜索关键字") != binding["keyword"]
            or analysis.get("analysis_source") != "ai" or analysis.get("is_recommended") is not False
            or not record.get("商品信息", {}).get("商品ID") or match_blacklist_keywords(record, blacklist)):
        return False
    if legacy:
        # Old rows have no task identity. They require explicit IDs and operator
        # confirmation of the current task and the exact dry-run selection.
        return bool(analysis.get("error")) and "_pending_analysis" not in record
    pending = record.get("_pending_analysis") or {}
    if automatic and (pending.get("target") != target_hash(target) or
                      pending.get("attempts", 0) >= 3 or pending.get("retry_after", 0) > time.time()):
        return False
    return analysis.get("pending") is True and all(
        pending.get(k) == binding[k] for k in ("task_id", "instance_id", "config_version", "prompt_hash")
    )


def preview(task_id, *, ids=(), legacy=False, limit=10, automatic=False):
    if not 1 <= limit <= 50 or len(ids) > 50 or (legacy and (automatic or not ids)):
        raise ValueError("invalid_selection")
    target = current_target()
    with directory() as fd, closing(_connect()) as conn:
        binding, _ = _task(conn, fd, task_id)
        filename = build_result_filename(binding["keyword"])
        blacklist = _load_blacklist_keywords_from_conn(conn, filename)
        sql = """SELECT id,raw_json FROM result_items
                 WHERE result_filename=? AND is_recommended=0 AND analysis_source=?
                 AND status='active' AND task_name=? AND keyword=?"""
        if ids:
            sql += " AND id IN (" + ",".join("?" for _ in ids) + ")"
        rows = {}
        source = "ai" if legacy else "ai_pending"
        for row in conn.execute(sql + " ORDER BY crawl_time, id",
                                (filename, source, binding["task_name"], binding["keyword"], *ids)):
            if _eligible(row["raw_json"], binding, legacy, blacklist, automatic, target):
                rows[row["id"]] = row["raw_json"]
                if len(rows) == limit:
                    break
        return RetryPlan(task_id, binding, rows, target, legacy)


def _check(plan, result_id, *, updated=None):
    """Check before dispatch and CAS again under task/asset locks after inference."""
    write = updated is not None
    with (asset_lock() if write else directory()) as fd, closing(_connect(write=write)) as conn:
        if write:
            conn.execute("BEGIN IMMEDIATE")
        binding, prompt = _task(conn, fd, plan.task_id)
        if binding != plan.binding:
            raise ValueError("task_changed")
        filename = build_result_filename(binding["keyword"])
        row = conn.execute(
            """SELECT raw_json FROM result_items WHERE id=? AND status='active'
               AND result_filename=? AND task_name=? AND keyword=?
               AND analysis_source=? AND is_recommended=0""",
            (result_id, filename, binding["task_name"], binding["keyword"],
             "ai" if plan.legacy else "ai_pending"),
        ).fetchone()
        raw = plan.rows[result_id]
        if (not row or row["raw_json"] != raw or
                not _eligible(raw, binding, plan.legacy, _load_blacklist_keywords_from_conn(conn, filename), False, plan.target)):
            raise ValueError("item_changed")
        if write:
            analysis = updated["ai_analysis"]
            conn.execute(
                """UPDATE result_items SET raw_json=?, analysis_source=?, is_recommended=?
                   WHERE id=? AND raw_json=?""",
                (json.dumps(updated, ensure_ascii=False), "ai_pending" if "_pending_analysis" in updated else "ai",
                 int(analysis["is_recommended"]), result_id, raw),
            )
            conn.commit()
        return prompt


async def _inference(record, prompt, images, target):
    from src.ai_handler import get_ai_analysis, validate_ai_response_format

    from src.services.chatgpt_inference import MAX_IMAGES

    # Do not dereference arbitrary URLs from persisted items or follow redirects.
    urls = record["商品信息"].get("商品图片列表") or []
    paths = []
    with tempfile.TemporaryDirectory(prefix="goofish-retry-") as tmp:
        if images and urls:
            async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as client:
                for index, url in enumerate(urls[:MAX_IMAGES]):
                    part = urlsplit(url)
                    if (part.scheme != "https" or not (part.hostname or "").endswith(".alicdn.com")
                            or part.username is not None or part.port not in (None, 443)):
                        raise ValueError("image_unavailable")
                    path = Path(tmp) / f"{index}.jpg"
                    async with client.stream("GET", url) as response:
                        response.raise_for_status()
                        if not response.headers.get("content-type", "").startswith("image/"):
                            raise ValueError("invalid_image")
                        with path.open("wb") as out:
                            async for chunk in response.aiter_bytes():
                                if out.tell() + len(chunk) > 8 * 1024 * 1024:
                                    raise ValueError("image_too_large")
                                out.write(chunk)
                    paths.append(str(path))
        if target != await asyncio.to_thread(current_target):
            raise ValueError("plan_changed")
        result = await get_ai_analysis(record, paths, prompt, require_chatgpt=True, expected_target=target)
    if (not result or result.get("error") or result.get("model_provider") != "chatgpt"
            or result.get("model") != target[1] or not validate_ai_response_format(result)):
        raise ValueError("analysis_unavailable")
    return result


async def execute(plan, *, notifier=None):
    stats = dict(attempted=0, recovered=0, failed=0, recommended=0, busy=False, notification_errors=0)
    if not plan.rows:
        return stats
    lock = Path(get_database_path()).resolve().with_suffix(".analysis.lock")
    with os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return stats | {"busy": True}
        for result_id, raw in plan.rows.items():
            try:
                if not plan.ready or plan.target != await asyncio.to_thread(current_target):
                    raise ValueError("plan_unavailable")
                prompt = await asyncio.to_thread(_check, plan, result_id)
                data = json.loads(raw)
                data.pop("ai_analysis")
                data.pop("_pending_analysis", None)
                stats["attempted"] += 1
                try:
                    analysis = await _inference(data, prompt, plan.binding["analyze_images"], plan.target)
                except Exception:
                    if not plan.legacy:
                        saved = json.loads(raw)
                        pending = saved["_pending_analysis"]
                        pending["attempts"] = pending.get("attempts", 0) + 1
                        pending["retry_after"] = int(time.time()) + 900 * min(8, 2 ** min(3, pending["attempts"] - 1))
                        await asyncio.to_thread(_check, plan, result_id, updated=saved)
                    raise
                # Write the outcome and retain the original decision for audit.
                updated = json.loads(raw)
                updated["_original_ai_analysis"] = updated.pop("ai_analysis")
                updated.pop("_pending_analysis", None)
                analysis.pop("pending", None)
                updated["ai_analysis"] = analysis | {"analysis_source": "ai", "keyword_hit_count": 0}
                await asyncio.to_thread(_check, plan, result_id, updated=updated)
                stats["recovered"] += 1
            except Exception:
                stats["failed"] += 1
                break  # configuration drift, stale data or unavailable provider
            if analysis["is_recommended"]:
                stats["recommended"] += 1
                # At most one dispatch attempt after a successful durable update.
                if notifier and not plan.legacy:
                    try:
                        await notifier(updated["商品信息"], analysis["reason"])
                    except Exception:
                        stats["notification_errors"] += 1
        return stats


async def retry_pending(task_config, *, limit=2, notifier=None):
    """Bounded automatic replay for the same running task, never for legacy rows."""
    plan = await asyncio.to_thread(preview, task_config["id"], limit=limit, automatic=True)
    if (any(task_config.get(k) != plan.binding[k] for k in ("task_name", "keyword", "instance_id", "config_version"))
            or sha256(task_config["ai_prompt_text"].encode()).hexdigest() != plan.binding["prompt_hash"]):
        raise ValueError("task_changed")
    return await execute(plan, notifier=notifier)
