"""iMessage alerts through the macOS Messages app (osascript).

The destination comes only from ECON_CAL_IMESSAGE_TO (environment or the
git-ignored .env). It is never logged. Message text and destination are
passed to AppleScript as argv, never interpolated into the script.
"""

from __future__ import annotations

import logging
import platform
import subprocess
from typing import Any, Callable, Protocol

from .config import Settings

log = logging.getLogger("econ_calendar.alerts")

TEST_MESSAGE = "✅ Economic Calendar alert test from Mac Studio."

_SCRIPT = [
    "on run argv",
    "set dest to item 1 of argv",
    "set msg to item 2 of argv",
    'tell application "Messages"',
    "set svc to 1st account whose service type = iMessage",
    "send msg to participant dest of svc",
    "end tell",
    "end run",
]
_SCRIPT_BUDDY = [ln.replace("participant dest", "buddy dest") for ln in _SCRIPT]


class AlertError(Exception):
    pass


class Sender(Protocol):
    def send(self, text: str) -> None: ...


class IMessageSender:
    def __init__(self, settings: Settings, runner: Callable[..., Any] = subprocess.run):
        self.dest = settings.get("ECON_CAL_IMESSAGE_TO")
        self.runner = runner

    @property
    def configured(self) -> bool:
        return bool(self.dest)

    def send(self, text: str) -> None:
        if not self.dest:
            raise AlertError("ECON_CAL_IMESSAGE_TO is not set (.env)")
        if platform.system() != "Darwin":
            raise AlertError("iMessage requires macOS")
        last_err = ""
        for script in (_SCRIPT, _SCRIPT_BUDDY):
            args = ["osascript"]
            for line in script:
                args += ["-e", line]
            args += [self.dest, text]
            try:
                r = self.runner(args, capture_output=True, text=True, timeout=30)
            except (OSError, subprocess.TimeoutExpired) as e:
                last_err = type(e).__name__
                continue
            if r.returncode == 0:
                return
            # stderr may echo the destination; keep only the AppleScript error code.
            last_err = (r.stderr or "").strip().split("\n")[-1][-120:].replace(self.dest, "***")
        raise AlertError(f"osascript failed: {last_err}")


class RecordingSender:
    """Test double."""

    def __init__(self, fail: bool = False):
        self.sent: list[str] = []
        self.fail = fail

    def send(self, text: str) -> None:
        if self.fail:
            raise AlertError("simulated failure")
        self.sent.append(text)
