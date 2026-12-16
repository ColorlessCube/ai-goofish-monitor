"""Preserve the task's rolling 24-hour window if the site only offers three days."""
from time import time_ns

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from src.utils import log_time


DAY_MS = 86_400_000


class SearchResultError(Exception):
    """A search response cannot safely be used as a page of results."""


async def choose_publish_option(page, option: str) -> str:
    if option != "1天内":
        return option
    await page.locator(':text-is("1天内"):visible, :text-is("3天内"):visible').first.wait_for(
        state="visible", timeout=5000
    )
    if await page.locator(':text-is("1天内"):visible').first.is_visible():
        return option
    # Only offer this fallback if the site's three-day menu item actually exists.
    if await page.locator(':text-is("3天内"):visible').first.is_visible():
        return "3天内"
    raise PlaywrightTimeoutError("publish-window-unavailable")


def _published_ms(item):
    value = item
    for key in ("data", "item", "main", "clickParam", "args", "publishTime"):
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    if isinstance(value, int) and not isinstance(value, bool):
        return value if 10**12 <= value < 10**13 else None
    if isinstance(value, str) and len(value) == 13 and value.isascii() and value.isdigit():
        return int(value) if value[0] != "0" else None
    return None


def filter_last_day(payload: dict, *, now_ms=None) -> dict:
    """Filter before parsing (which truncates to minutes), history, details and alerts."""
    if now_ms is None:
        now_ms = time_ns() // 1_000_000
    data = payload.get("data")
    rows = data.get("resultList") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise SearchResultError("site_search_invalid")
    accepted = []
    invalid = 0
    for item in rows:
        ts = _published_ms(item)
        if ts is None or ts > now_ms:
            invalid += 1
        elif ts >= now_ms - DAY_MS:
            accepted.append(item)
    log_time(f"发布时间筛选：候选 {len(rows)}，近 24 小时 {len(accepted)}，时间无效 {invalid}。")
    if rows and invalid == len(rows):
        raise SearchResultError("site_search_invalid")
    return {**payload, "data": {**data, "resultList": accepted}}
