"""离线测试。不启动浏览器或 X 服务，不访问网站。"""
import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.services.browser_display import BrowserDisplayError, browser_display


@pytest.fixture
def display(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setenv("XAUTHORITY", "original")
    proc = SimpleNamespace(
        returncode=None, wait=AsyncMock(return_value=0), terminate=Mock(), kill=Mock(),
        stdout=SimpleNamespace(readline=AsyncMock(return_value=b"13\n")),
    )
    launch = AsyncMock(return_value=proc)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)

    def auth_file():
        args = launch.call_args.args
        return Path(args[args.index("-auth") + 1])

    return launch, proc, auth_file


@pytest.mark.parametrize("headless,docker,existing", [
    (True, True, ""), (False, False, ""), (False, True, ":2"),
])
def test_skip_display(display, monkeypatch, headless, docker, existing):
    monkeypatch.setenv("DISPLAY", existing)

    async def run():
        async with browser_display(headless=headless, docker=docker) as kwargs:
            assert kwargs == {}

    asyncio.run(run())
    display[0].assert_not_called()


def test_browser_env_is_private_and_client_error_propagates(display):
    launch, proc, auth_file = display

    async def run():
        async with browser_display(headless=False, docker=True) as kwargs:
            args = launch.call_args.args
            assert args[:5] == ("Xvfb", "-displayfd", "1", "-nolisten", "tcp")
            assert "-ac" not in args
            assert "DISPLAY" not in os.environ and os.environ["XAUTHORITY"] == "original"
            assert kwargs["env"]["DISPLAY"] == ":13"
            assert kwargs["env"]["XAUTHORITY"] == str(auth_file())
            assert auth_file().stat().st_mode & 0o777 == 0o600
            record = auth_file().read_bytes()
            assert record[:-16] == b"\xff\xff\0\0\0\0\0\x12MIT-MAGIC-COOKIE-1\0\x10"
            raise ValueError("client")

    with pytest.raises(ValueError, match="client"):
        asyncio.run(run())
    proc.terminate.assert_called_once()
    proc.wait.assert_awaited_once()
    proc.kill.assert_not_called()
    assert not auth_file().exists()


@pytest.mark.parametrize("failure", ["missing", "invalid", "timeout", "cancel", "exit"])
def test_failed_display_never_yields_or_leaks_resources(display, failure):
    launch, proc, auth_file = display
    if failure == "missing":
        launch.side_effect = FileNotFoundError("SECRET")
    elif failure == "invalid":
        proc.stdout.readline.return_value = b"SECRET\n"
    elif failure == "timeout":
        proc.stdout.readline.side_effect = asyncio.TimeoutError()
        proc.wait.side_effect = [asyncio.TimeoutError(), -9]
    elif failure == "cancel":
        proc.stdout.readline.side_effect = asyncio.CancelledError()
    else:
        proc.returncode = 1

    async def run():
        async with browser_display(headless=False, docker=True):
            pytest.fail("unexpected launch")

    expected = asyncio.CancelledError if failure == "cancel" else BrowserDisplayError
    with pytest.raises(expected) as exc:
        asyncio.run(run())
    if failure != "cancel":
        assert str(exc.value) == "browser_display_unavailable"
    if failure not in ("missing", "exit"):
        proc.terminate.assert_called_once()
        proc.wait.assert_awaited()
    if failure == "timeout":
        proc.kill.assert_called_once()
    assert not auth_file().exists()
