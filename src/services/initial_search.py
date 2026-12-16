"""首次搜索的单次导航与响应等待。只保留固定阶段、计数和耗时。"""
import asyncio
import json
from contextlib import suppress
from functools import partial
from time import monotonic

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from src.services.search_pagination import SEARCH_RESULTS_API_FRAGMENT, is_search_results_response
from src.utils import log_time


TIMEOUT_MS = 60_000
SEARCH_API_PREFIX = SEARCH_RESULTS_API_FRAGMENT.rsplit("/", 2)[0] + "/"


class InitialSearch:
    def __init__(self):
        self.phase = "初始搜索导航"
        self.counts = dict(sent=0, failed=0, responses=0, script_failed=0, js_errors=0, near_match=0)
        self.incomplete = False

    def _observe(self, event, item):
        # 回调内不保存事件对象，也不向 Playwright 传播诊断异常。
        try:
            if event == "pageerror":
                self.counts["js_errors"] += 1
                return
            if event == "response":
                if is_search_results_response(item):
                    self.counts["responses"] += 1
                elif getattr(item.request, "resource_type", None) == "script" and item.status >= 400:
                    self.counts["script_failed"] += 1
                return
            if item.method == "POST" and SEARCH_RESULTS_API_FRAGMENT in item.url:
                self.counts["sent" if event == "request" else "failed"] += 1
            elif event == "requestfailed":
                if getattr(item, "resource_type", None) == "script":
                    self.counts["script_failed"] += 1
            elif item.method != "OPTIONS" and SEARCH_API_PREFIX in item.url.split("?", 1)[0]:
                # 同接口不同版本或方法仅作线索，不能替代严格响应匹配。
                self.counts["near_match"] += 1
        except Exception:
            self.incomplete = True

    def _timeout_phase(self):
        if self.counts["failed"]:
            return "初始搜索响应：请求失败"
        if self.counts["responses"] or (self.counts["near_match"] and not self.counts["sent"]):
            return "初始搜索响应：疑似匹配变化"
        if self.counts["sent"]:
            return "初始搜索响应：已发无响应"
        if self.incomplete:
            return "初始搜索响应：观测不完整"
        return "初始搜索响应：未发起"

    async def fetch(self, page, url, check_access, watch_block=None):
        listeners = []
        document = navigated = None
        started = monotonic()
        try:
            for event in ("request", "requestfailed", "response", "pageerror"):
                observe = partial(self._observe, event)
                try:
                    page.on(event, observe)
                    listeners.append((event, observe))
                except Exception:
                    self.incomplete = True

            ready = asyncio.Event()

            def remaining_ms():
                return max(0, TIMEOUT_MS - int((monotonic() - started) * 1000))

            async def navigate():
                nonlocal document, navigated
                # Register before navigation. The response timeout includes navigation.
                async with page.expect_response(is_search_results_response, timeout=TIMEOUT_MS) as info:
                    budget = remaining_ms()
                    if not budget:
                        raise PlaywrightTimeoutError("initial_navigation_timeout")
                    document = await page.goto(url, wait_until="domcontentloaded", timeout=budget)
                    navigated = monotonic()
                    self.phase = "初始搜索响应"
                    await check_access(page, timeout=remaining_ms() / 1000)
                    ready.set()
                return await info.value

            async def watch():
                await ready.wait()
                budget = remaining_ms()
                if budget:
                    await watch_block(page, budget)

            if watch_block is None:
                return await navigate()
            response = asyncio.create_task(navigate())
            blocker = asyncio.create_task(watch())
            try:
                done, _ = await asyncio.wait((response, blocker), return_when=asyncio.FIRST_COMPLETED)
                if blocker in done:
                    await blocker  # Explicit denials win over a simultaneous response.
                return await response
            finally:
                for task in (response, blocker):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(response, blocker, return_exceptions=True)
        except PlaywrightTimeoutError:
            if navigated is not None:
                self.phase = self._timeout_phase()
            raise
        finally:
            for event, observe in listeners:
                with suppress(Exception):
                    page.remove_listener(event, observe)
            with suppress(Exception):
                finished = monotonic()
                split = navigated if navigated is not None else finished
                status = None
                with suppress(Exception):
                    status = getattr(document, "status", None)
                log_time("[InitialSearch] " + json.dumps({
                    "phase": self.phase,
                    "navigation_ms": int((split - started) * 1000),
                    "wait_ms": int((finished - split) * 1000),
                    "document_status": status if type(status) is int and 100 <= status <= 599 else None,
                    **self.counts, "incomplete": self.incomplete,
                }, ensure_ascii=False, separators=(",", ":")))
