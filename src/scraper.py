import asyncio
import json
import os
import random
from contextlib import AsyncExitStack
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Optional
from urllib.parse import urlencode, urlsplit

from playwright.async_api import (
    Response,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

from src.ai_handler import (
    download_all_images,
    get_ai_analysis,
    send_ntfy_notification,
    cleanup_task_images,
)
from src.config import (
    AI_DEBUG_MODE,
    DETAIL_API_URL_PATTERN,
    LOGIN_IS_EDGE,
    RUN_HEADLESS,
    RUNNING_IN_DOCKER,
    SKIP_AI_ANALYSIS,
    STATE_FILE,
)
from src.parsers import (
    _parse_search_results_json,
    _parse_user_items_data,
    calculate_reputation_from_ratings,
    parse_ratings_data,
    parse_user_head_data,
)
from src.utils import (
    format_registration_days,
    get_link_unique_key,
    log_time,
    random_sleep,
    safe_get,
    save_to_jsonl,
)
from src.rotation import RotationPool, load_state_files, parse_proxy_pool, RotationItem
from src.failure_guard import FailureGuard
from src.services.task_failure_notices import build_task_failure_notice, safe_source_reason
from src.services.source_notice_throttle import reserve_source_notice
from src.services.scrape_result import ScrapeResult
from src.services import chatgpt_policy, pending_analysis
from src.services.account_strategy_service import resolve_account_runtime_plan, uses_ass_account
from src.infrastructure.credentials.ass_session_client import (
    AssCredentialsError, AssSessionClient, AssSessionSettings, BrowserSession, PRIMARY_ORIGIN,
)
from src.services.browser_display import BrowserDisplayError, browser_display
from src.services.browser_runtime import CHANNELS, BrowserChannelError, BrowserRuntime, BrowserStartup
from src.services.initial_search import InitialSearch
from src.services.publish_window import SearchResultError, choose_publish_option, filter_last_day
from src.services.item_analysis_dispatcher import (
    ItemAnalysisDispatcher,
    ItemAnalysisJob,
)
from src.services.price_filter import is_price_response
from src.services.price_history_service import (
    build_market_reference,
    load_reference_page,
    snapshot_watermark,
    record_market_snapshots,
)
from src.services.result_storage_service import load_processed_link_keys
from src.services.seller_profile_cache import SellerProfileCache
from src.services.search_pagination import (
    advance_search_page,
    is_search_results_response,
)


class PriceHistoryReadError(Exception):
    """Local storage errors must not trigger browser retries or the site guard."""


class RiskControlError(Exception):
    pass


class BrowserRejectedError(RiskControlError):
    """The site explicitly refused the current browser, independently of login."""


class LoginRequiredError(Exception):
    """Raised when Goofish redirects to the passport/mini_login flow."""


FAILURE_GUARD = FailureGuard()
EDGE_DOCKER_WARNING_PRINTED = False


def _is_login_url(url: str) -> bool:
    if not url:
        return False
    parts = urlsplit(url)
    return parts.hostname == "passport.goofish.com" or "mini_login" in parts.path.lower()


def _resolve_browser_channel() -> str:
    global EDGE_DOCKER_WARNING_PRINTED
    override = os.getenv("BROWSER_CHANNEL", "").strip().lower()
    if override:
        if override not in CHANNELS:
            raise BrowserChannelError("browser_channel_invalid")
        return override
    if RUNNING_IN_DOCKER:
        if LOGIN_IS_EDGE and not EDGE_DOCKER_WARNING_PRINTED:
            print(
                "检测到 LOGIN_IS_EDGE=true，但 Docker 镜像未内置 Edge，"
                "任务运行时将改用 Chromium。"
            )
            EDGE_DOCKER_WARNING_PRINTED = True
        return "chromium"
    return "msedge" if LOGIN_IS_EDGE else "chrome"


def _should_analyze_images(task_config: dict) -> bool:
    raw_value = task_config.get("analyze_images", True)
    if isinstance(raw_value, bool):
        return raw_value
    return str(raw_value).strip().lower() not in {"false", "0", "no", "off"}


def _format_failure_reason(reason: str, limit: int = 500) -> str:
    if not reason:
        return "未知错误"
    cleaned = " ".join(str(reason).split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3] + "..."


def _failure_notice(task_config: dict, reason: str, *, phase: str, paused_until, consecutive: int):
    return build_task_failure_notice(
        task_config, reason, phase=phase, paused_until=paused_until,
        consecutive=consecutive, threshold=FAILURE_GUARD.threshold,
    )


async def _notify_source_failure(task_config: dict, reason: str, *, phase: str) -> None:
    reason = safe_source_reason(reason)
    print(f"ASS来源本次不可用: {reason}")
    guard_path = Path(getattr(FAILURE_GUARD, "path", "logs/task-failure-guard.json"))
    notice_path = guard_path.with_name("ass-source-notices.sqlite3")
    task_key = str(task_config.get("instance_id") or task_config.get("task_name", "未命名任务"))
    if not await asyncio.to_thread(reserve_source_notice, notice_path, task_key):
        print("ASS来源提醒已限频或限频状态不可用；不修改网站暂停状态。")
        return
    product, body = _failure_notice(task_config, reason, phase=phase,
                                    paused_until=None, consecutive=0)
    try:
        await send_ntfy_notification(product, body)
    except Exception:
        print("ASS来源提醒接收状态未知，不自动重试。")


async def _notify_task_failure(
    task_config: dict, reason: str, *, cookie_path: Optional[str], phase: str = "任务执行"
) -> None:
    task_name = task_config.get("task_name", "未命名任务")
    formatted_reason = _format_failure_reason(reason)
    if uses_ass_account(task_config) and formatted_reason not in {
        "site_login_required", "site_risk_control", "site_browser_rejected",
        "browser_display_unavailable", "browser_channel_invalid", "site_search_invalid", "browser_timeout",
        "未找到可用的代理地址，无法继续执行任务。",
    }:
        formatted_reason = "browser_operation_failed"

    # Some failures are deterministic misconfiguration and should pause/notify immediately.
    pause_immediately = any(
        marker in formatted_reason
        for marker in (
            "未找到可用的代理地址",
            "未找到可用的登录状态文件",
        )
    )

    guard_result = FAILURE_GUARD.record_failure(
        task_name,
        formatted_reason,
        cookie_path=cookie_path,
        min_failures_to_pause=1 if pause_immediately else None,
    )

    if not guard_result.get("should_notify"):
        print(
            f"[FailureGuard] 任务 '{task_name}' 失败计数 {guard_result.get('consecutive_failures')}/{FAILURE_GUARD.threshold}，暂不通知。"
        )
        return

    product_data, notify_reason = _failure_notice(
        task_config, formatted_reason, phase=phase, paused_until=guard_result.get("paused_until"),
        consecutive=guard_result.get("consecutive_failures", 0),
    )

    try:
        await send_ntfy_notification(product_data, notify_reason)
    except Exception:
        print("发送任务异常通知失败，接收状态未知，不自动重试。")


def _as_bool(value, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _as_int(value, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _get_rotation_settings(task_config: dict) -> dict:
    account_cfg = task_config.get("account_rotation") or {}
    proxy_cfg = task_config.get("proxy_rotation") or {}

    account_enabled = _as_bool(
        account_cfg.get("enabled"),
        _as_bool(os.getenv("ACCOUNT_ROTATION_ENABLED"), False),
    )
    account_mode = (
        account_cfg.get("mode") or os.getenv("ACCOUNT_ROTATION_MODE", "per_task")
    ).lower()
    account_state_dir = account_cfg.get("state_dir") or os.getenv(
        "ACCOUNT_STATE_DIR", "state"
    )
    account_retry_limit = _as_int(
        account_cfg.get("retry_limit"),
        _as_int(os.getenv("ACCOUNT_ROTATION_RETRY_LIMIT"), 2),
    )
    account_blacklist_ttl = _as_int(
        account_cfg.get("blacklist_ttl_sec"),
        _as_int(os.getenv("ACCOUNT_BLACKLIST_TTL"), 300),
    )

    proxy_enabled = _as_bool(
        proxy_cfg.get("enabled"), _as_bool(os.getenv("PROXY_ROTATION_ENABLED"), False)
    )
    proxy_mode = (
        proxy_cfg.get("mode") or os.getenv("PROXY_ROTATION_MODE", "per_task")
    ).lower()
    proxy_pool = proxy_cfg.get("proxy_pool") or os.getenv("PROXY_POOL", "")
    proxy_retry_limit = _as_int(
        proxy_cfg.get("retry_limit"),
        _as_int(os.getenv("PROXY_ROTATION_RETRY_LIMIT"), 2),
    )
    proxy_blacklist_ttl = _as_int(
        proxy_cfg.get("blacklist_ttl_sec"),
        _as_int(os.getenv("PROXY_BLACKLIST_TTL"), 300),
    )

    return {
        "account_enabled": account_enabled,
        "account_mode": account_mode,
        "account_state_dir": account_state_dir,
        "account_retry_limit": max(1, account_retry_limit),
        "account_blacklist_ttl": max(0, account_blacklist_ttl),
        "proxy_enabled": proxy_enabled,
        "proxy_mode": proxy_mode,
        "proxy_pool": proxy_pool,
        "proxy_retry_limit": max(1, proxy_retry_limit),
        "proxy_blacklist_ttl": max(0, proxy_blacklist_ttl),
    }


def _get_ai_analysis_concurrency(task_config: dict) -> int:
    configured = task_config.get("ai_analysis_concurrency")
    default = _as_int(os.getenv("AI_ANALYSIS_CONCURRENCY"), 2)
    return max(1, _as_int(configured, default))


def _get_seller_profile_cache_ttl(task_config: dict) -> int:
    configured = task_config.get("seller_profile_cache_ttl")
    default = _as_int(os.getenv("SELLER_PROFILE_CACHE_TTL"), 1800)
    return max(0, _as_int(configured, default))


def _default_context_options() -> dict:
    return {
        "user_agent": "Mozilla/5.0 (Linux; Android 6.0; Nexus 5 Build/MRA58N) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36",
        "viewport": {"width": 412, "height": 915},
        "device_scale_factor": 2.625,
        "is_mobile": True,
        "has_touch": True,
        "locale": "zh-CN",
        "timezone_id": "Asia/Shanghai",
        "permissions": ["geolocation"],
        "geolocation": {"longitude": 121.4737, "latitude": 31.2304},
        "color_scheme": "light",
    }


def _clean_kwargs(options: dict) -> dict:
    return {k: v for k, v in options.items() if v is not None}


def _looks_like_mobile(ua: str) -> Optional[bool]:
    if not ua:
        return None
    ua_lower = ua.lower()
    if "mobile" in ua_lower or "android" in ua_lower or "iphone" in ua_lower:
        return True
    if "windows" in ua_lower or "macintosh" in ua_lower:
        return False
    return None


def _build_context_overrides(snapshot: dict) -> dict:
    env = snapshot.get("env") or {}
    headers = snapshot.get("headers") or {}
    navigator = env.get("navigator") or {}
    screen = env.get("screen") or {}
    intl = env.get("intl") or {}

    overrides = {}

    ua = (
        headers.get("User-Agent")
        or headers.get("user-agent")
        or navigator.get("userAgent")
    )
    if ua:
        overrides["user_agent"] = ua

    accept_language = headers.get("Accept-Language") or headers.get("accept-language")
    locale = None
    if accept_language:
        locale = accept_language.split(",")[0].strip()
    elif navigator.get("language"):
        locale = navigator["language"]
    if locale:
        overrides["locale"] = locale

    tz = intl.get("timeZone")
    if tz:
        overrides["timezone_id"] = tz

    width = screen.get("width")
    height = screen.get("height")
    if isinstance(width, (int, float)) and isinstance(height, (int, float)):
        overrides["viewport"] = {"width": int(width), "height": int(height)}

    dpr = screen.get("devicePixelRatio")
    if isinstance(dpr, (int, float)):
        overrides["device_scale_factor"] = float(dpr)

    touch_points = navigator.get("maxTouchPoints")
    if isinstance(touch_points, (int, float)):
        overrides["has_touch"] = touch_points > 0

    mobile_flag = _looks_like_mobile(ua or "")
    if mobile_flag is not None:
        overrides["is_mobile"] = mobile_flag

    return _clean_kwargs(overrides)


def _build_extra_headers(raw_headers: Optional[dict]) -> dict:
    if not raw_headers:
        return {}
    excluded = {"cookie", "content-length"}
    headers = {}
    for key, value in raw_headers.items():
        if not key or key.lower() in excluded or value is None:
            continue
        headers[key] = value
    return headers


async def _new_ass_context(browser, session: BrowserSession):
    """在内存创建会话并恢复存储；Playwright异常不允许带出负载。"""
    context = None
    try:
        if session.cookie_only:
            return await browser.new_context(storage_state=session.browser_state())
        snapshot = session.context_environment()
        options = _build_context_overrides(snapshot)
        for key in ("user_agent", "locale", "timezone_id"):
            if key in options and not isinstance(options[key], str):
                raise ValueError
        if "viewport" in options and any(not 1 <= v <= 16384 for v in options["viewport"].values()):
            raise ValueError
        if "device_scale_factor" in options and not 0.1 <= options["device_scale_factor"] <= 10:
            raise ValueError
        headers = _build_extra_headers(snapshot["headers"])
        if headers:
            options["extra_http_headers"] = headers
        context = await browser.new_context(storage_state=session.browser_state(), **options)
        return context
    except asyncio.CancelledError:
        if context is not None:
            await context.close()
        raise
    except Exception:
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
        raise AssCredentialsError("ass_browser_setup_failed") from None


async def _new_task_page(context, session: Optional[BrowserSession] = None):
    """新标签页仅初始化一次sessionStorage，不在后续导航时复活旧值。"""
    if session is None:
        return await context.new_page()
    page = None
    seed_url = PRIMARY_ORIGIN + "/__ass_session_seed__"
    try:
        page = await context.new_page()
        if session.cookie_only:
            return page
        # 此导航由本地route完全应答，不向网站发送探针；真实页面脚本尚未运行。
        async def seed(route):
            await route.fulfill(status=200, content_type="text/html", body="<!doctype html>",
                                headers={"referrer-policy": "no-referrer", "cache-control": "no-store"})
        await page.route(seed_url, seed)
        await page.goto(seed_url, wait_until="domcontentloaded")
        await page.evaluate("""raw => {
            const values = JSON.parse(raw);
            for (const [key, value] of Object.entries(values)) sessionStorage.setItem(key, value);
        }""", json.dumps(session.session_storage(), ensure_ascii=True))
        await page.unroute(seed_url, seed)
        return page
    except asyncio.CancelledError:
        if page is not None:
            await page.close()
        raise
    except Exception:
        if page is not None:
            try:
                await page.close()
            except Exception:
                pass
        raise AssCredentialsError("ass_browser_setup_failed") from None


def _public_error(error: Exception, sensitive: bool) -> str:
    return "browser_operation_failed" if sensitive else str(error)


def _check_ass_site_response(data: dict) -> None:
    """显式网站拒绝不能当空结果成功，也不回显ret里的令牌或挑战URL。"""
    if not isinstance(data, dict):
        raise RuntimeError("site_response_invalid")
    codes = data.get("ret") or []
    if isinstance(codes, str):
        codes = [codes]
    if any("FAIL_SYS_USER_VALIDATE" in str(code) for code in codes):
        raise RiskControlError("site_risk_control")
    if any(marker in str(code) for code in codes for marker in ("FAIL_SYS_SESSION_EXPIRED", "FAIL_SYS_USER_NOT_LOGIN")):
        raise LoginRequiredError("site_login_required")


def _validate_search_data(payload) -> None:
    if not isinstance(payload, dict):
        raise SearchResultError("site_search_invalid")
    ret = payload.get("ret", [])
    if isinstance(ret, str):
        ret = [ret]
    if not isinstance(ret, list):
        raise SearchResultError("site_search_invalid")
    _check_ass_site_response(payload)
    if any(not isinstance(code, str) or code.split("::", 1)[0] != "SUCCESS" for code in ret):
        raise SearchResultError("site_search_invalid")
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("resultList"), list):
        raise SearchResultError("site_search_invalid")


async def _read_search_response(response, *, filtered=False):
    if not response or not response.ok:
        if filtered:
            raise PlaywrightTimeoutError("configured-filter-unconfirmed")
        raise SearchResultError("site_search_invalid")
    try:
        payload = await response.json()
    except ValueError:
        raise SearchResultError("site_search_invalid") from None
    _validate_search_data(payload)
    return payload


# Require both pieces of the refusal page. A product title about browsers is not enough.
_BROWSER_DENIED = 'body:has(:text-is("非法访问"):visible) :text("请使用正常浏览器访问闲鱼"):visible'
_ACCESS_SIGNALS = (
    (_BROWSER_DENIED, BrowserRejectedError, "site_browser_rejected"),
    ("div.baxia-dialog-mask:visible, div.J_MIDDLEWARE_FRAME_WIDGET:visible",
     RiskControlError, "site_risk_control"),
    ('iframe[src*="mini_login"]:visible, iframe[src*="passport.goofish.com"]:visible, '
     '#alibaba-login-iframe:visible, [class*="loginDialog"]:visible, '
     '[class*="login-dialog"]:visible, [class*="loginModal"]:visible',
     LoginRequiredError, "site_login_required"),
)


async def _check_site_access(page, *, timeout: float = 2, homepage: bool = False) -> None:
    """Only fixed visible signals. The public home page may offer an optional login."""
    async def visible_block():
        if _is_login_url(page.url):
            return LoginRequiredError, "site_login_required"
        for selector, error, reason in _ACCESS_SIGNALS:
            if homepage and error is LoginRequiredError:
                continue
            try:
                if await page.locator(selector).first.is_visible():
                    return error, reason
            except Exception:
                continue
        return None

    try:
        found = await asyncio.wait_for(visible_block(), timeout=min(2, timeout))
    except Exception:
        return
    if found is not None:
        error, reason = found
        raise error(reason)


async def _wait_for_site_block(page, timeout_ms: int) -> None:
    """Catch a refusal rendered after DOMContentLoaded, while the search is pending."""
    selector = ", ".join(signal[0] for signal in _ACCESS_SIGNALS)
    try:
        await page.locator(selector).first.wait_for(state="visible", timeout=timeout_ms)
    except Exception:
        return
    await _check_site_access(page)


async def scrape_user_profile(context, user_id: str, *, ass_session: Optional[BrowserSession] = None) -> dict:
    """
    【新版】访问指定用户的个人主页，按顺序采集其摘要信息、完整的商品列表和完整的评价列表。
    """
    print(f"   -> 开始采集用户ID: {user_id} 的完整信息...")
    profile_data = {}
    page = await _new_task_page(context, ass_session)

    # 为各项异步任务准备Future和数据容器
    head_api_future = asyncio.get_event_loop().create_future()

    all_items, all_ratings = [], []
    stop_item_scrolling, stop_rating_scrolling = asyncio.Event(), asyncio.Event()

    async def handle_response(response: Response):
        # 捕获头部摘要API
        if (
            "mtop.idle.web.user.page.head" in response.url
            and not head_api_future.done()
        ):
            try:
                head_api_future.set_result(await response.json())
                print(f"      [API捕获] 用户头部信息... 成功")
            except Exception as e:
                if not head_api_future.done():
                    head_api_future.set_exception(e)

        # 捕获商品列表API
        elif "mtop.idle.web.xyh.item.list" in response.url:
            try:
                data = await response.json()
                all_items.extend(data.get("data", {}).get("cardList", []))
                print(f"      [API捕获] 商品列表... 当前已捕获 {len(all_items)} 件")
                if not data.get("data", {}).get("nextPage", True):
                    stop_item_scrolling.set()
            except Exception as e:
                stop_item_scrolling.set()

        # 捕获评价列表API
        elif "mtop.idle.web.trade.rate.list" in response.url:
            try:
                data = await response.json()
                all_ratings.extend(data.get("data", {}).get("cardList", []))
                print(f"      [API捕获] 评价列表... 当前已捕获 {len(all_ratings)} 条")
                if not data.get("data", {}).get("nextPage", True):
                    stop_rating_scrolling.set()
            except Exception as e:
                stop_rating_scrolling.set()

    page.on("response", handle_response)

    try:
        # --- 任务1: 导航并采集头部信息 ---
        await page.goto(
            f"https://www.goofish.com/personal?userId={user_id}",
            wait_until="domcontentloaded",
            timeout=20000,
        )
        head_data = await asyncio.wait_for(head_api_future, timeout=15)
        profile_data = await parse_user_head_data(head_data)

        # --- 任务2: 滚动加载所有商品 (默认页面) ---
        print("      [采集阶段] 开始采集该用户的商品列表...")
        await random_sleep(2, 4)  # 等待第一页商品API完成
        while not stop_item_scrolling.is_set():
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            try:
                await asyncio.wait_for(stop_item_scrolling.wait(), timeout=8)
            except asyncio.TimeoutError:
                print("      [滚动超时] 商品列表可能已加载完毕。")
                break
        profile_data["卖家发布的商品列表"] = await _parse_user_items_data(all_items)

        # --- 任务3: 点击并采集所有评价 ---
        print("      [采集阶段] 开始采集该用户的评价列表...")
        rating_tab_locator = page.locator("//div[text()='信用及评价']/ancestor::li")
        if await rating_tab_locator.count() > 0:
            await rating_tab_locator.click()
            await random_sleep(3, 5)  # 等待第一页评价API完成

            while not stop_rating_scrolling.is_set():
                await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                try:
                    await asyncio.wait_for(stop_rating_scrolling.wait(), timeout=8)
                except asyncio.TimeoutError:
                    print("      [滚动超时] 评价列表可能已加载完毕。")
                    break

            profile_data["卖家收到的评价列表"] = await parse_ratings_data(all_ratings)
            reputation_stats = await calculate_reputation_from_ratings(all_ratings)
            profile_data.update(reputation_stats)
        else:
            print("      [警告] 未找到评价选项卡，跳过评价采集。")

    except Exception as e:
        print(f"   [错误] 采集用户 {user_id} 信息时发生错误: {_public_error(e, ass_session is not None)}")
    finally:
        page.remove_listener("response", handle_response)
        await page.close()
        print(f"   -> 用户 {user_id} 信息采集完成。")

    return profile_data


async def scrape_xianyu(task_config: dict, debug_limit: int = 0):
    """
    【核心执行器】
    根据单个任务配置，异步爬取闲鱼商品数据，并对每个新发现的商品进行实时的、独立的AI分析和通知。
    """
    ass_mode = uses_ass_account(task_config)
    keyword = task_config["keyword"]
    max_pages = task_config.get("max_pages", 1)
    personal_only = task_config.get("personal_only", False)
    min_price = task_config.get("min_price")
    max_price = task_config.get("max_price")
    ai_prompt_text = task_config.get("ai_prompt_text", "")
    analyze_images = _should_analyze_images(task_config)
    decision_mode = str(task_config.get("decision_mode", "ai")).strip().lower()
    if decision_mode not in {"ai", "keyword"}:
        decision_mode = "ai"
    keyword_rules = task_config.get("keyword_rules") or []
    free_shipping = task_config.get("free_shipping", False)
    raw_new_publish = task_config.get("new_publish_option") or ""
    new_publish_option = raw_new_publish.strip()
    if new_publish_option == "__none__":
        new_publish_option = ""
    region_filter = (task_config.get("region") or "").strip()

    analysis_pending = 0
    using_plan = decision_mode == "ai" and chatgpt_policy.enabled()
    target = ("api", "", "")

    async def ai_failure(reason):
        log_time(f"[AI分析] {reason}，未计入网站失败保护。")
        try:
            if await asyncio.to_thread(chatgpt_policy.notify_due):
                product = {"商品标题": "闲鱼监控 AI 分析未完成", "商品链接": "#",
                           "当前售价": "N/A", "notification_type": "task_failure"}
                await send_ntfy_notification(
                    product, "请检查模型授权、用量和可用性。失败记录可在恢复后补分析。"
                )
        except Exception:
            log_time("[AI分析] 告警发送状态未知。")
        cleanup_task_images(task_config.get("task_name", "default"))
        return ScrapeResult(processed_item_count, status="failed", reason=reason)

    history_run_id = datetime.now().strftime("%Y%m%d%H%M%S")
    history_seen_item_ids: set[str] = set()
    history_started = monotonic()
    history_limit = await asyncio.to_thread(snapshot_watermark)
    historical_snapshots = []
    links_started = monotonic()
    processed_links = await asyncio.to_thread(load_processed_link_keys, keyword)
    log_time(f"[TaskStartup] history_boundary_ms={int((links_started - history_started) * 1000)} "
             f"dedup_ms={int((monotonic() - links_started) * 1000)}")
    if processed_links:
        print(f"LOG: 已加载 {len(processed_links)} 个历史商品用于去重。")
    else:
        print("LOG: 结果集当前为空，将写入新记录。")

    rotation_settings = _get_rotation_settings(task_config)
    account_items = [] if ass_mode else load_state_files(rotation_settings["account_state_dir"])
    runtime_plan = resolve_account_runtime_plan(
        strategy=task_config.get("account_strategy"),
        account_state_file=task_config.get("account_state_file"),
        has_root_state_file=os.path.exists(STATE_FILE),
        available_account_files=account_items,
    )
    forced_account = runtime_plan["forced_account"]
    if runtime_plan["prefer_root_state"]:
        account_items = [STATE_FILE]
        rotation_settings["account_enabled"] = False
    elif runtime_plan["use_account_pool"]:
        rotation_settings["account_enabled"] = True
    else:
        rotation_settings["account_enabled"] = False

    account_pool = RotationPool(
        account_items, rotation_settings["account_blacklist_ttl"], "account"
    )
    proxy_pool = RotationPool(
        parse_proxy_pool(rotation_settings["proxy_pool"]),
        rotation_settings["proxy_blacklist_ttl"],
        "proxy",
    )

    selected_account: Optional[RotationItem] = None
    selected_proxy: Optional[RotationItem] = None

    def _select_account(force_new: bool = False) -> Optional[RotationItem]:
        nonlocal selected_account
        if forced_account:
            return RotationItem(value=forced_account)
        if not rotation_settings["account_enabled"]:
            if os.path.exists(STATE_FILE):
                return RotationItem(value=STATE_FILE)
            return None
        if (
            rotation_settings["account_mode"] == "per_task"
            and selected_account
            and not force_new
        ):
            return selected_account
        picked = account_pool.pick_random()
        return picked or selected_account

    def _select_proxy(force_new: bool = False) -> Optional[RotationItem]:
        nonlocal selected_proxy
        if not rotation_settings["proxy_enabled"]:
            return None
        if (
            rotation_settings["proxy_mode"] == "per_task"
            and selected_proxy
            and not force_new
        ):
            return selected_proxy
        picked = proxy_pool.pick_random()
        return picked or selected_proxy

    failure_phase = "任务执行"

    async def _run_scrape_attempt(
        state_file: Optional[str], proxy_server: Optional[str], startup: BrowserStartup,
    ) -> int:
        nonlocal failure_phase, processed_item_count, analysis_pending
        stop_scraping = False
        failure_phase = "浏览器启动"
        runtime = BrowserRuntime(_resolve_browser_channel(), RUN_HEADLESS, RUNNING_IN_DOCKER)
        startup.configure(runtime)
        startup.begin("ass_read" if ass_mode else "local_read")
        ass_session = None
        snapshot_data = None
        if ass_mode:
            failure_phase = "ASS来源读取"
            # 每次新浏览器尝试都重新鉴权；禁止把值写成临时state文件或本地fallback。
            ass_session = await asyncio.to_thread(AssSessionClient(AssSessionSettings.from_env()).read)
            if ass_session.observed_age_seconds > 3600:
                print("ASS观察时间较旧，不代表登录失效；仍由网站验证，未刷新原时间。")
            if ass_session.mixed:
                print("ASS显式允许混合会话：页面数据沿用旧基线，不保证同一登录代际。")
        else:
            if not state_file or not os.path.exists(state_file):
                raise FileNotFoundError(f"登录状态文件不存在: {state_file}")
            try:
                with open(state_file, "r", encoding="utf-8") as f:
                    snapshot_data = json.load(f)
            except Exception as e:
                print(f"警告：读取登录状态文件失败，将直接按路径使用: {e}")

        failure_phase = "浏览器启动"
        async with AsyncExitStack() as stack:
            startup.begin("display")
            display = await stack.enter_async_context(
                browser_display(headless=runtime.headless, docker=runtime.docker)
            )
            startup.display_started(display)
            launch_kwargs = runtime.launch_options(stack, display, proxy_server=proxy_server)
            startup.begin("playwright")
            p = await stack.enter_async_context(async_playwright())
            startup.begin("launch")
            # 反检测启动参数
            launch_args = [
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-web-security",
                "--disable-features=IsolateOrigins,site-per-process",
            ]

            # Only legacy local sessions retain their historical launch options.
            if not ass_mode:
                launch_kwargs["args"].extend(launch_args)
            browser = await p.chromium.launch(**launch_kwargs)
            startup.browser_started(browser)
            startup.begin("context")

            context_kwargs = _default_context_options()
            storage_state_arg = state_file
            analysis_dispatcher: Optional[ItemAnalysisDispatcher] = None

            if isinstance(snapshot_data, dict):
                # 新版扩展导出的增强快照，包含环境和Header
                if any(
                    key in snapshot_data
                    for key in ("env", "headers", "page", "storage")
                ):
                    print(f"检测到增强浏览器快照，应用环境参数: {state_file}")
                    storage_state_arg = {"cookies": snapshot_data.get("cookies", [])}
                    context_kwargs.update(_build_context_overrides(snapshot_data))
                    extra_headers = _build_extra_headers(snapshot_data.get("headers"))
                    if extra_headers:
                        context_kwargs["extra_http_headers"] = extra_headers
                else:
                    storage_state_arg = snapshot_data

            context_kwargs = _clean_kwargs(context_kwargs)
            if ass_session is not None:
                failure_phase = "浏览器会话恢复"
                try:
                    context = await _new_ass_context(browser, ass_session)
                except BaseException:
                    try:
                        await browser.close()
                    except Exception:
                        pass
                    raise
            else:
                context = await browser.new_context(storage_state=storage_state_arg, **context_kwargs)
            startup.begin("page")
            seller_profile_cache = SellerProfileCache(
                ttl_seconds=_get_seller_profile_cache_ttl(task_config)
            )
            async def analyze_item(record, images, prompt):
                return await get_ai_analysis(record, images, prompt, require_chatgpt=using_plan,
                                             expected_target=target)

            analysis_dispatcher = ItemAnalysisDispatcher(
                initial_target=target,
                concurrency=1 if using_plan else _get_ai_analysis_concurrency(task_config),
                skip_ai_analysis=SKIP_AI_ANALYSIS and not using_plan,
                seller_loader=lambda user_id: seller_profile_cache.get_or_load(
                    str(user_id),
                    lambda seller_key: scrape_user_profile(context, seller_key, ass_session=ass_session),
                ),
                image_downloader=download_all_images,
                ai_analyzer=analyze_item,
                notifier=send_ntfy_notification,
                saver=save_to_jsonl,
            )

            # 增强反检测脚本（模拟真实移动设备）
            if not ass_mode:
                await context.add_init_script("""
                // 移除webdriver标识
                Object.defineProperty(navigator, 'webdriver', {get: () => undefined});

                // 模拟真实移动设备的navigator属性
                Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
                Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN', 'zh', 'en-US', 'en']});

                // 添加chrome对象
                window.chrome = {runtime: {}, loadTimes: function() {}, csi: function() {}};

                // 模拟触摸支持
                Object.defineProperty(navigator, 'maxTouchPoints', {get: () => 5});

                // 覆盖permissions查询（避免暴露自动化）
                const originalQuery = window.navigator.permissions.query;
                window.navigator.permissions.query = (parameters) => (
                    parameters.name === 'notifications' ?
                        Promise.resolve({state: Notification.permission}) :
                        originalQuery(parameters)
                );
            """)

            page = await _new_task_page(context, ass_session)

            try:
                failure_phase = "首页访问"
                startup.begin("home_navigation")
                # 步骤 0 - 模拟真实用户：先访问首页（重要的反检测措施）
                log_time("步骤 0 - 模拟真实用户访问首页...")
                await page.goto(
                    "https://www.goofish.com/",
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
                startup.begin("home_check")
                log_time("[反爬] 在首页停留，模拟浏览...")
                await random_sleep(1, 2)

                # 模拟随机滚动（移动设备的触摸滚动）
                await page.evaluate("window.scrollBy(0, Math.random() * 500 + 200)")
                await random_sleep(1, 2)

                await _check_site_access(page, homepage=True)
                startup.finish(ready=True)
                log_time("步骤 1 - 导航到搜索结果页...")
                # 使用 'q' 参数构建正确的搜索URL，并进行URL编码
                params = {"q": keyword}
                search_url = f"https://www.goofish.com/search?{urlencode(params)}"
                search = InitialSearch()
                try:
                    initial_response = await search.fetch(
                        page, search_url, _check_site_access, _wait_for_site_block
                    )
                finally:
                    failure_phase = search.phase
                # Classify visible challenges even when the API returned HTML.
                await _check_site_access(page)
                search_data = await _read_search_response(initial_response)

                # 等待页面加载出关键筛选元素，以确认已成功进入搜索结果页
                failure_phase = "搜索页面就绪"
                await page.wait_for_selector("text=新发布", timeout=15000)

                # 模拟真实用户行为：页面加载后的初始停留和浏览
                log_time("[反爬] 模拟用户查看页面...")
                await random_sleep(1, 3)

                # --- 新增：检查是否存在验证弹窗 ---
                baxia_dialog = page.locator("div.baxia-dialog-mask")
                middleware_widget = page.locator("div.J_MIDDLEWARE_FRAME_WIDGET")
                try:
                    # 等待弹窗在2秒内出现。如果出现，则执行块内代码。
                    await baxia_dialog.wait_for(state="visible", timeout=2000)
                    print(
                        "\n==================== CRITICAL BLOCK DETECTED ===================="
                    )
                    print("检测到闲鱼反爬虫验证弹窗 (baxia-dialog)，无法继续操作。")
                    print("这通常是因为操作过于频繁或被识别为机器人。")
                    print("建议：")
                    print("1. 停止脚本一段时间再试。")
                    print(
                        "2. 请在正常浏览器中检查网站提示并完成所需验证。"
                    )
                    print("任务将在此处中止。")
                    print(
                        "==================================================================="
                    )
                    raise RiskControlError("baxia-dialog")
                except PlaywrightTimeoutError:
                    # 2秒内弹窗未出现，这是正常情况，继续执行
                    pass

                # 检查是否有J_MIDDLEWARE_FRAME_WIDGET覆盖层
                try:
                    await middleware_widget.wait_for(state="visible", timeout=2000)
                    print(
                        "\n==================== CRITICAL BLOCK DETECTED ===================="
                    )
                    print(
                        "检测到闲鱼反爬虫验证弹窗 (J_MIDDLEWARE_FRAME_WIDGET)，无法继续操作。"
                    )
                    print("这通常是因为操作过于频繁或被识别为机器人。")
                    print("建议：")
                    print("1. 停止脚本一段时间再试。")
                    print("2. (推荐) 更新登录状态文件，确保登录状态有效。")
                    print("3. 降低任务执行频率，避免被识别为机器人。")
                    print("任务将在此处中止。")
                    print(
                        "==================================================================="
                    )
                    raise RiskControlError("J_MIDDLEWARE_FRAME_WIDGET")
                except PlaywrightTimeoutError:
                    # 2秒内弹窗未出现，这是正常情况，继续执行
                    pass
                # --- 结束新增 ---

                try:
                    await page.click("div[class*='closeIconBg']", timeout=3000)
                    print("LOG: 已关闭广告弹窗。")
                except PlaywrightTimeoutError:
                    print("LOG: 未检测到广告弹窗。")

                local_day_filter = False
                log_time("步骤 2 - 应用筛选条件...")
                if new_publish_option:
                    failure_phase = "筛选：新发布"
                    try:
                        await page.click("text=新发布")
                        await random_sleep(1, 2)
                        option = await choose_publish_option(page, new_publish_option)
                        local_day_filter = option != new_publish_option
                        if local_day_filter:
                            log_time("网页无 1 天选项，使用 3 天候选并逐页严格筛选近 24 小时。")
                        async with page.expect_response(
                            is_search_results_response, timeout=20000
                        ) as response_info:
                            if new_publish_option == "1天内":
                                await page.click(f'text="{option}"')
                            else:
                                await page.click(f"text={new_publish_option}")
                            # --- 修改: 增加排序后的等待时间 ---
                            await random_sleep(2, 4)  # 原来是 (3, 5)
                        search_data = await _read_search_response(await response_info.value, filtered=True)
                    except (AssCredentialsError, LoginRequiredError, RiskControlError, SearchResultError):
                        raise
                    except PlaywrightTimeoutError:
                        await _check_site_access(page)
                        raise
                    except Exception:
                        await _check_site_access(page)
                        raise PlaywrightTimeoutError("configured-filter-unconfirmed") from None

                if personal_only:
                    failure_phase = "筛选：个人闲置"
                    async with page.expect_response(
                        is_search_results_response, timeout=20000
                    ) as response_info:
                        await page.click("text=个人闲置")
                        # --- 修改: 将固定等待改为随机等待，并加长 ---
                        await random_sleep(2, 4)  # 原来是 asyncio.sleep(5)
                    search_data = await _read_search_response(await response_info.value, filtered=True)

                if free_shipping:
                    failure_phase = "筛选：包邮"
                    try:
                        async with page.expect_response(
                            is_search_results_response, timeout=20000
                        ) as response_info:
                            await page.click("text=包邮")
                            await random_sleep(2, 4)
                        search_data = await _read_search_response(await response_info.value, filtered=True)
                    except (AssCredentialsError, LoginRequiredError, RiskControlError, SearchResultError):
                        raise
                    except PlaywrightTimeoutError:
                        await _check_site_access(page)
                        raise
                    except Exception:
                        await _check_site_access(page)
                        raise PlaywrightTimeoutError("configured-filter-unconfirmed") from None

                if region_filter:
                    failure_phase = "筛选：区域"
                    try:
                        area_trigger = page.get_by_text("区域", exact=True)
                        if await area_trigger.count():
                            await area_trigger.first.click()
                            await random_sleep(1.5, 2)
                            popover_candidates = page.locator("div.ant-popover")
                            popover = popover_candidates.filter(
                                has=page.locator(
                                    ".areaWrap--FaZHsn8E, [class*='areaWrap']"
                                )
                            ).last
                            if not await popover.count():
                                popover = popover_candidates.filter(
                                    has=page.get_by_text("重新定位")
                                ).last
                            if not await popover.count():
                                popover = popover_candidates.filter(
                                    has=page.get_by_text("查看")
                                ).last
                            if not await popover.count():
                                print("LOG: 未找到区域弹窗，跳过区域筛选。")
                                raise PlaywrightTimeoutError("region-popover-not-found")
                            await popover.wait_for(state="visible", timeout=5000)

                            # 列表容器：第一层 children 即省/市/区三列，不再强依赖具体类名，提升鲁棒性
                            area_wrap = popover.locator(
                                ".areaWrap--FaZHsn8E, [class*='areaWrap']"
                            ).first
                            await area_wrap.wait_for(state="visible", timeout=3000)
                            columns = area_wrap.locator(":scope > div")
                            col_prov = columns.nth(0)
                            col_city = columns.nth(1)
                            col_dist = columns.nth(2)

                            region_parts = [
                                p.strip() for p in region_filter.split("/") if p.strip()
                            ]

                            async def _click_in_column(
                                column_locator, text_value: str, desc: str
                            ) -> None:
                                option = column_locator.locator(
                                    ".provItem--QAdOx8nD", has_text=text_value
                                ).first
                                if await option.count():
                                    await option.click()
                                    await random_sleep(1.5, 2)
                                    try:
                                        await option.wait_for(
                                            state="attached", timeout=1500
                                        )
                                        await option.wait_for(
                                            state="visible", timeout=1500
                                        )
                                    except PlaywrightTimeoutError:
                                        pass
                                else:
                                    raise PlaywrightTimeoutError("region-option-not-found")

                            if len(region_parts) >= 1:
                                await _click_in_column(
                                    col_prov, region_parts[0], "省份"
                                )
                                await random_sleep(1, 2)
                            if len(region_parts) >= 2:
                                await _click_in_column(
                                    col_city, region_parts[1], "城市"
                                )
                                await random_sleep(1, 2)
                            if len(region_parts) >= 3:
                                await _click_in_column(
                                    col_dist, region_parts[2], "区/县"
                                )
                                await random_sleep(1, 2)

                            search_btn = popover.locator(
                                "div.searchBtn--Ic6RKcAb"
                            ).first
                            if await search_btn.count():
                                async with page.expect_response(
                                    is_search_results_response,
                                    timeout=20000,
                                ) as response_info:
                                    await search_btn.click()
                                    await random_sleep(2, 3)
                                search_data = await _read_search_response(await response_info.value, filtered=True)
                            else:
                                raise PlaywrightTimeoutError("region-submit-not-found")
                        else:
                            raise PlaywrightTimeoutError("region-trigger-not-found")
                    except (AssCredentialsError, LoginRequiredError, RiskControlError, SearchResultError):
                        raise
                    except PlaywrightTimeoutError:
                        await _check_site_access(page)
                        raise
                    except Exception:
                        await _check_site_access(page)
                        raise PlaywrightTimeoutError("configured-filter-unconfirmed") from None

                if min_price or max_price:
                    failure_phase = "筛选：价格"
                    price_container = page.locator(
                        'div[class*="search-price-input-container"]'
                    ).first
                    if await price_container.is_visible():
                        if min_price:
                            await price_container.get_by_placeholder("¥").first.fill(
                                min_price
                            )
                            # --- 修改: 将固定等待改为随机等待 ---
                            await random_sleep(1, 2.5)  # 原来是 asyncio.sleep(5)
                        if max_price:
                            await (
                                price_container.get_by_placeholder("¥")
                                .nth(1)
                                .fill(max_price)
                            )
                            # --- 修改: 将固定等待改为随机等待 ---
                            await random_sleep(1, 2.5)  # 原来是 asyncio.sleep(5)

                        # The lower-bound request may finish after Tab. Only accept the intended range.
                        async with page.expect_response(
                            lambda r: is_price_response(r, min_price, max_price), timeout=20000
                        ) as response_info:
                            await page.keyboard.press("Tab")
                            # --- 修改: 增加确认价格后的等待时间 ---
                            await random_sleep(2, 4)  # 原来是 asyncio.sleep(5)
                        search_data = await _read_search_response(await response_info.value, filtered=True)
                    else:
                        raise PlaywrightTimeoutError("price-filter-unavailable")

                log_time("所有筛选已完成，开始处理商品列表...")

                for page_num in range(1, max_pages + 1):
                    failure_phase = "商品列表"
                    if stop_scraping:
                        break
                    log_time(f"开始处理第 {page_num}/{max_pages} 页 ...")

                    if page_num > 1:
                        page_advance_result = await advance_search_page(
                            page=page,
                            page_num=page_num,
                        )
                        if not page_advance_result.advanced:
                            break
                        search_data = await _read_search_response(page_advance_result.response)

                    if local_day_filter:
                        failure_phase = "筛选：近 24 小时"
                        if not search_data["data"]["resultList"]:
                            break
                        search_data = filter_last_day(search_data)
                        if not search_data["data"]["resultList"]:
                            # Results are not ordered by time. A later page may still qualify.
                            continue
                    basic_items = await _parse_search_results_json(search_data, f"第 {page_num} 页")
                    if not basic_items:
                        break
                    historical_snapshots.extend(
                        record_market_snapshots(
                            keyword=keyword,
                            task_name=task_config.get("task_name", "Untitled Task"),
                            items=basic_items,
                            run_id=history_run_id,
                            snapshot_time=datetime.now().isoformat(),
                            seen_item_ids=history_seen_item_ids,
                        )
                    )

                    reference_page = None
                    total_items_on_page = len(basic_items)
                    for i, item_data in enumerate(basic_items, 1):
                        if debug_limit > 0 and processed_item_count >= debug_limit:
                            log_time(
                                f"已达到调试上限 ({debug_limit})，停止获取新商品。"
                            )
                            stop_scraping = True
                            break

                        unique_key = get_link_unique_key(item_data["商品链接"])
                        if unique_key in processed_links:
                            log_time(
                                f"[页内进度 {i}/{total_items_on_page}] 商品 '{item_data['商品标题'][:20]}...' 已存在，跳过。"
                            )
                            continue

                        log_time(
                            f"[页内进度 {i}/{total_items_on_page}] 发现新商品，获取详情: {item_data['商品标题'][:30]}..."
                        )
                        if reference_page is None:
                            failure_phase = "历史价格读取"
                            load_started = monotonic()
                            try:
                                candidates = {
                                    str(row.get("商品ID") or "") for row in basic_items
                                    if get_link_unique_key(row["商品链接"]) not in processed_links
                                }
                                reference_page = await asyncio.to_thread(
                                    load_reference_page, keyword, history_limit,
                                    historical_snapshots, candidates,
                                )
                            except Exception:
                                raise PriceHistoryReadError() from None
                            log_time(f"[TaskHistory] history_ms={int((monotonic() - load_started) * 1000)} "
                                     f"rows={sum(map(len, reference_page.items.values()))} "
                                     f"market_items={reference_page.summary['sample_count']}")
                        # --- 修改: 访问详情页前的等待时间，模拟用户在列表页上看了一会儿 ---
                        await random_sleep(2, 4)  # 原来是 (2, 4)

                        failure_phase = "商品详情"
                        detail_page = await _new_task_page(context, ass_session)
                        try:
                            async with detail_page.expect_response(
                                lambda r: DETAIL_API_URL_PATTERN in r.url, timeout=25000
                            ) as detail_info:
                                await detail_page.goto(
                                    item_data["商品链接"],
                                    wait_until="domcontentloaded",
                                    timeout=25000,
                                )

                            detail_response = await detail_info.value
                            if detail_response.ok:
                                detail_json = await detail_response.json()
                                if ass_mode:
                                    _check_ass_site_response(detail_json)

                                ret_string = str(
                                    await safe_get(detail_json, "ret", default=[])
                                )
                                if "FAIL_SYS_USER_VALIDATE" in ret_string:
                                    print(
                                        "\n==================== CRITICAL BLOCK DETECTED ===================="
                                    )
                                    print(
                                        "检测到闲鱼反爬虫验证 (FAIL_SYS_USER_VALIDATE)，程序将终止。"
                                    )
                                    long_sleep_duration = random.randint(3, 60)
                                    print(
                                        f"为避免账户风险，将执行一次长时间休眠 ({long_sleep_duration} 秒) 后再退出..."
                                    )
                                    await asyncio.sleep(long_sleep_duration)
                                    print("长时间休眠结束，现在将安全退出。")
                                    print(
                                        "==================================================================="
                                    )
                                    raise RiskControlError("FAIL_SYS_USER_VALIDATE")

                                # 解析商品详情数据并更新 item_data
                                item_do = await safe_get(
                                    detail_json, "data", "itemDO", default={}
                                )
                                seller_do = await safe_get(
                                    detail_json, "data", "sellerDO", default={}
                                )

                                reg_days_raw = await safe_get(
                                    seller_do, "userRegDay", default=0
                                )
                                registration_duration_text = format_registration_days(
                                    reg_days_raw
                                )

                                # --- START: 新增代码块 ---

                                # 1. 提取卖家的芝麻信用信息
                                zhima_credit_text = await safe_get(
                                    seller_do, "zhimaLevelInfo", "levelName"
                                )

                                # 2. 提取该商品的完整图片列表
                                image_infos = await safe_get(
                                    item_do, "imageInfos", default=[]
                                )
                                if image_infos:
                                    # 使用列表推导式获取所有有效的图片URL
                                    all_image_urls = [
                                        img.get("url")
                                        for img in image_infos
                                        if img.get("url")
                                    ]
                                    if all_image_urls:
                                        # 用新的字段存储图片列表，替换掉旧的单个链接
                                        item_data["商品图片列表"] = all_image_urls
                                        # (可选) 仍然保留主图链接，以防万一
                                        item_data["商品主图链接"] = all_image_urls[0]

                                # --- END: 新增代码块 ---
                                item_data["“想要”人数"] = await safe_get(
                                    item_do,
                                    "wantCnt",
                                    default=item_data.get("“想要”人数", "NaN"),
                                )
                                item_data["浏览量"] = await safe_get(
                                    item_do, "browseCnt", default="-"
                                )
                                # ...[此处可添加更多从详情页解析出的商品信息]...

                                user_id = await safe_get(seller_do, "sellerId")

                                # 构建基础记录
                                final_record = {
                                    "爬取时间": datetime.now().isoformat(),
                                    "搜索关键字": keyword,
                                    "任务名称": task_config.get(
                                        "task_name", "Untitled Task"
                                    ),
                                    "商品信息": item_data,
                                    "卖家信息": {},
                                }
                                price_reference = build_market_reference(
                                    keyword=keyword,
                                    item=item_data,
                                    current_market_items=basic_items,
                                    historical_snapshots=reference_page,
                                )
                                final_record["价格参考"] = price_reference
                                final_record["price_insight"] = price_reference.get(
                                    "本商品价格位置", {}
                                )

                                analysis_dispatcher.submit(
                                    ItemAnalysisJob(
                                        task_id=task_config.get("id"),
                                        instance_id=task_config.get("instance_id"),
                                        config_version=task_config.get("config_version"),
                                        keyword=keyword,
                                        task_name=task_config.get(
                                            "task_name", "Untitled Task"
                                        ),
                                        decision_mode=decision_mode,
                                        analyze_images=analyze_images,
                                        prompt_text=ai_prompt_text,
                                        keyword_rules=tuple(keyword_rules or []),
                                        final_record=final_record,
                                        seller_id=str(user_id) if user_id else None,
                                        zhima_credit_text=zhima_credit_text,
                                        registration_duration_text=registration_duration_text,
                                    )
                                )

                                processed_links.add(unique_key)
                                processed_item_count += 1
                                log_time(
                                    f"商品已提交后台分析。累计处理 {processed_item_count} 个新商品。"
                                )

                                # --- 修改: 增加单个商品处理后的主要延迟 ---
                                log_time(
                                    "[反爬] 执行一次主要的随机延迟以模拟用户浏览间隔..."
                                )
                                await random_sleep(5, 10)
                            else:
                                print(
                                    f"   错误: 获取商品详情API响应失败，状态码: {detail_response.status}"
                                )
                                if AI_DEBUG_MODE and not ass_mode:
                                    print(
                                        f"--- [DETAIL DEBUG] FAILED RESPONSE from {item_data['商品链接']} ---"
                                    )
                                    try:
                                        print(await detail_response.text())
                                    except Exception as e:
                                        print(f"无法读取响应内容: {e}")
                                    print(
                                        "----------------------------------------------------"
                                    )

                        except (AssCredentialsError, LoginRequiredError, RiskControlError):
                            raise
                        except PlaywrightTimeoutError:
                            print(f"   错误: 访问商品详情页或等待API响应超时。")
                        except Exception as e:
                            print(f"   错误: 处理商品详情时发生未知错误: {_public_error(e, ass_mode)}")
                        finally:
                            await detail_page.close()
                            # --- 修改: 增加关闭页面后的短暂整理时间 ---
                            await random_sleep(2, 4)  # 原来是 (1, 2.5)

                    # --- 新增: 在处理完一页所有商品后，翻页前，增加一个更长的“休息”时间 ---
                    if not stop_scraping and page_num < max_pages:
                        print(
                            f"--- 第 {page_num} 页处理完毕，准备翻页。执行一次页面间的长时休息... ---"
                        )
                        await random_sleep(10, 15)

            except PlaywrightTimeoutError:
                await _check_site_access(page)
                print("\n操作超时错误: 页面元素或网络响应未在规定时间内出现。")
                raise
            except asyncio.CancelledError:
                log_time("收到取消信号，正在终止当前爬虫任务...")
                raise
            except (RiskControlError, LoginRequiredError, SearchResultError, PriceHistoryReadError):
                raise
            except Exception as e:
                if type(e).__name__ == "TargetClosedError":
                    if ass_mode:
                        raise AssCredentialsError("ass_browser_context_closed") from None
                    log_time("浏览器已关闭，忽略后续异常（可能是任务被停止）。")
                    return processed_item_count
                if failure_phase.startswith("初始搜索"):
                    raise RuntimeError("browser_operation_failed") from None
                if "passport.goofish.com" in str(e):
                    raise LoginRequiredError(
                        f"Login required: redirected to passport flow ({e})"
                    ) from e
                print(f"\n爬取过程中发生未知错误: {_public_error(e, ass_mode)}")
                raise
            finally:
                startup.finish()
                if analysis_dispatcher is not None:
                    log_time("等待后台分析任务完成...")
                    await analysis_dispatcher.join()
                    analysis_pending += getattr(analysis_dispatcher, "pending_count", 0)
                log_time("任务执行完毕，浏览器将在5秒后自动关闭...")
                await asyncio.sleep(5)
                if debug_limit:
                    input("按回车键关闭浏览器...")
                await browser.close()

        return processed_item_count

    processed_item_count = 0
    attempt_limit = max(
        rotation_settings["account_retry_limit"],
        rotation_settings["proxy_retry_limit"],
        1,
    )
    last_error = ""
    last_state_path: Optional[str] = None

    # If this task is already in a paused state, skip immediately.
    task_name_for_guard = task_config.get("task_name", "未命名任务")
    pause_cookie_path = None
    if not ass_mode and (
        isinstance(task_config.get("account_state_file"), str)
        and task_config.get("account_state_file").strip()
    ):
        pause_cookie_path = task_config.get("account_state_file").strip()
    elif not ass_mode and os.path.exists(STATE_FILE):
        pause_cookie_path = STATE_FILE

    decision = FAILURE_GUARD.should_skip_start(
        task_name_for_guard, cookie_path=pause_cookie_path
    )
    if decision.skip:
        print(
            f"[FailureGuard] 任务 '{task_name_for_guard}' 已暂停重试 (连续失败 {decision.consecutive_failures}/{FAILURE_GUARD.threshold})"
        )
        if decision.should_notify:
            try:
                product, body = _failure_notice(
                    task_config, decision.reason, phase="暂停检查",
                    paused_until=decision.paused_until, consecutive=decision.consecutive_failures,
                )
                await send_ntfy_notification(product, body)
            except Exception:
                print("发送任务暂停通知接收状态未知，不自动重试。")

        cleanup_task_images(task_config.get("task_name", "default"))
        return ScrapeResult(0, status="paused", reason=getattr(decision, "reason", ""))

    if using_plan:
        try:
            target = await asyncio.to_thread(pending_analysis.current_target)
            if target[0] != "chatgpt":
                return await ai_failure("ai_unavailable")
        except Exception:
            return await ai_failure("ai_unavailable")

    for attempt in range(1, attempt_limit + 1):
        if attempt == 1:
            selected_account = None if ass_mode else _select_account()
            selected_proxy = _select_proxy()
        else:
            if (
                rotation_settings["account_enabled"]
                and rotation_settings["account_mode"] == "on_failure"
            ):
                account_pool.mark_bad(selected_account, last_error)
                selected_account = _select_account(force_new=True)
            if (
                rotation_settings["proxy_enabled"]
                and rotation_settings["proxy_mode"] == "on_failure"
            ):
                proxy_pool.mark_bad(selected_proxy, last_error)
                selected_proxy = _select_proxy(force_new=True)

        if rotation_settings["account_enabled"] and not selected_account:
            last_error = "未找到可用的登录状态文件，无法继续执行任务。"
            print(last_error)
            break
        if not ass_mode and not rotation_settings["account_enabled"] and not selected_account:
            last_error = "未找到可用的登录状态文件，无法继续执行任务。"
            print(last_error)
            break
        if rotation_settings["proxy_enabled"] and not selected_proxy:
            last_error = "未找到可用的代理地址，无法继续执行任务。"
            print(last_error)
            break

        state_path = None if ass_mode else (selected_account.value if selected_account else STATE_FILE)
        last_state_path = state_path
        proxy_server = selected_proxy.value if selected_proxy else None
        if rotation_settings["account_enabled"]:
            print("账号轮换：使用已选登录状态。")
        if rotation_settings["proxy_enabled"] and proxy_server:
            print("IP 轮换：使用已选代理。")

        try:
            startup = BrowserStartup(attempt=attempt, headless=RUN_HEADLESS, docker=RUNNING_IN_DOCKER)
            try:
                await _run_scrape_attempt(state_path, proxy_server, startup)
            finally:
                startup.finish()
            if analysis_pending:
                return await ai_failure("ai_analysis_pending")
            if using_plan and task_config.get("instance_id") and not debug_limit:
                try:
                    stats = await pending_analysis.retry_pending(
                        task_config, limit=2, notifier=send_ntfy_notification
                    )
                    log_time(f"[AI补分析] 已恢复 {stats['recovered']} 条，失败 {stats['failed']} 条。")
                    if stats["failed"]:
                        return await ai_failure("ai_analysis_pending")
                except Exception:
                    log_time("[AI补分析] 无法确认待分析记录，保持原记录。")
                    return await ai_failure("ai_analysis_pending")
            last_error = ""
            FAILURE_GUARD.record_success(task_name_for_guard)
            break
        except AssCredentialsError as e:
            # 来源错误不是网站登录失败；提醒与限频独立，不修改网站guard。
            await _notify_source_failure(task_config, str(e), phase=failure_phase)
            cleanup_task_images(task_config.get("task_name", "default"))
            return ScrapeResult(processed_item_count, status="source_unavailable", reason=str(e))
        except PriceHistoryReadError:
            print("本地历史价格读取失败，本轮停止，未计入闲鱼访问失败。")
            cleanup_task_images(task_config.get("task_name", "default"))
            return ScrapeResult(processed_item_count, status="failed", reason="price_history_read_failed")
        except SearchResultError:
            last_error = "site_search_invalid"
            print(f"无法确认商品列表或发布时间，阶段={failure_phase}。")
            break
        except BrowserChannelError:
            last_error = "browser_channel_invalid"
            print("BROWSER_CHANNEL 配置无效，已停止本轮任务。")
            break
        except BrowserDisplayError:
            last_error = "browser_display_unavailable"
            print("有界面模式的显示服务不可用，已停止本轮任务。")
            break
        except BrowserRejectedError:
            last_error = "site_browser_rejected"
            print(f"闲鱼明确拒绝当前浏览器，阶段={failure_phase}，停止本轮任务。")
            break
        except LoginRequiredError as e:
            last_error = "site_login_required" if ass_mode else str(e)
            print(f"检测到登录失效/重定向: {last_error}")
            break
        except RiskControlError as e:
            last_error = "site_risk_control" if ass_mode else str(e)
            print(f"检测到风控或验证触发: {last_error}")
            # 风控验证通常不是简单轮换能解决的，避免无意义重试。
            break
        except PlaywrightTimeoutError:
            last_error = "browser_timeout"
            print("本次尝试超时：未发现明确的登录失效或网站验证证据。")
        except Exception as e:
            last_error = "browser_operation_failed" if ass_mode else f"{type(e).__name__}: {e}"
            print(f"本次尝试失败: {last_error}")
            if attempt < attempt_limit:
                print("将尝试轮换账号/IP 后重试...")

    if last_error:
        await _notify_task_failure(task_config, last_error, cookie_path=last_state_path, phase=failure_phase)

    # 清理任务图片目录
    cleanup_task_images(task_config.get("task_name", "default"))

    return ScrapeResult(processed_item_count, status="failed" if last_error else "success", reason=last_error)
