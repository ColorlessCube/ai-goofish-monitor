"""Browser settings shared by ASS and local sessions, plus bounded startup diagnostics."""
import json
import re
from contextlib import suppress
from dataclasses import dataclass
from tempfile import TemporaryDirectory
from time import monotonic

from src.utils import log_time


CHANNELS = frozenset({"chromium", "chrome", "msedge"})


class BrowserChannelError(ValueError):
    """A channel was explicitly configured, but is not supported by this service."""


@dataclass(frozen=True)
class BrowserRuntime:
    channel: str
    headless: bool
    docker: bool

    def __post_init__(self):
        if self.channel not in CHANNELS:
            raise BrowserChannelError("browser_channel_invalid")

    def launch_options(self, stack, display, *, proxy_server=None):
        """No account data or account-specific mode selection here."""
        args = []
        if self.docker:
            # Keep crash artifacts private and scoped to one attempt. Playwright
            # owns Chromium feature switches and browser security defaults.
            directory = stack.enter_context(TemporaryDirectory(
                prefix="goofish-crashpad-", ignore_cleanup_errors=True,
            ))
            args.extend(("--disable-breakpad", "--disable-crash-reporter",
                         f"--crash-dumps-dir={directory}"))
        options = {"channel": self.channel, "headless": self.headless, "args": args, **display}
        if proxy_server:
            options["proxy"] = {"server": proxy_server}
        return options


class BrowserStartup:
    """Record one snapshot per attempt, including failures before the first navigation."""

    def __init__(self, *, attempt, headless, docker):
        self._data = dict(attempt=attempt, headless=headless, docker=docker,
                          channel=None, xvfb=False, version=None)
        self._start = self._since = monotonic()
        self._stage = "configuration"
        self._finished = False

    def configure(self, runtime: BrowserRuntime):
        self._data["channel"] = runtime.channel

    def display_started(self, display):
        self._data["xvfb"] = bool(display)

    def browser_started(self, browser):
        with suppress(Exception):
            version = browser.version
            if isinstance(version, str) and re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,8}){1,4}", version):
                self._data["version"] = version

    def begin(self, stage):
        now = monotonic()
        self._data[self._stage + "_ms"] = int((now - self._since) * 1000)
        self._stage, self._since = stage, now

    def finish(self, *, ready=False):
        if self._finished:
            return
        self._finished = True
        # Only fixed local stage names, validated channel/version, booleans and durations.
        # In particular, never serialize launch options, display env, URLs or exceptions.
        with suppress(Exception):
            self._data["stopped_at"] = None if ready else self._stage
            self.begin("done")
            self._data["total_ms"] = int((self._since - self._start) * 1000)
            log_time("[BrowserStartup] " + json.dumps(self._data, separators=(",", ":")))
