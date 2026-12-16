"""为显式选择有界面模式的 Docker 任务提供独立的本地显示。"""
import asyncio
import os
import secrets
import struct
import tempfile
from contextlib import AsyncExitStack, asynccontextmanager, suppress


class BrowserDisplayError(RuntimeError):
    """无法安全启动本次浏览器所需的显示服务。"""


def _field(data: bytes) -> bytes:
    return struct.pack(">H", len(data)) + data


async def _stop_display(process):
    if process.returncode is not None:
        return
    with suppress(ProcessLookupError):
        process.terminate()
    try:
        await asyncio.wait_for(process.wait(), timeout=3)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        with suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise


@asynccontextmanager
async def browser_display(*, headless: bool, docker: bool):
    """返回 Playwright launch 参数。只给当前浏览器设置 DISPLAY 和 XAUTHORITY。"""
    if headless or not docker or os.environ.get("DISPLAY"):
        yield {}
        return

    async with AsyncExitStack() as stack:
        try:
            auth = stack.enter_context(tempfile.NamedTemporaryFile(prefix="goofish-xauth-"))
            # Xauthority 的 FamilyWild 和空显示号允许 Xvfb 自选空闲编号。
            auth.write(b"\xff\xff" + _field(b"") + _field(b"")
                       + _field(b"MIT-MAGIC-COOKIE-1") + _field(secrets.token_bytes(16)))
            auth.flush()
            process = await asyncio.create_subprocess_exec(
                "Xvfb", "-displayfd", "1", "-nolisten", "tcp", "-auth", auth.name,
                "-screen", "0", "1366x768x24",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            stack.push_async_callback(_stop_display, process)
            number = (await asyncio.wait_for(process.stdout.readline(), timeout=15)).strip()
            if not number.isdigit() or len(number) > 5 or process.returncode is not None:
                raise ValueError
        except Exception:
            raise BrowserDisplayError("browser_display_unavailable") from None
        yield {"env": {**os.environ, "DISPLAY": f":{int(number)}", "XAUTHORITY": auth.name}}
