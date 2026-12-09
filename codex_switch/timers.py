"""The user's systemd timers: rotation's watch, which runs only while rotation is on in some group, and the
renewal of the sign-ins, which runs always and does nothing when there is none."""

from __future__ import annotations

import os
import shutil
import subprocess

WATCH = "codex-switch-watch.timer"


def _systemctl(*args: str) -> bool:
    if os.environ.get("CODEX_SWITCH_NO_TIMERS"):
        return False
    program = shutil.which("systemctl")
    if not program:
        return False
    try:
        done = subprocess.run([program, "--user", *args], capture_output=True, text=True, timeout=30,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def available() -> bool:
    return _systemctl("is-system-running") or _systemctl("show-environment")


def follow(rotation_on: bool) -> list[str]:
    """Starts or stops the watch's timer as rotation needs it. Returns what to tell the person."""
    if not available():
        return ["No systemd runs for this user: rotation acts when `codex-switch watch` runs."] if rotation_on else []
    if rotation_on:
        if not _systemctl("enable", "--now", WATCH):
            return [f"The timer {WATCH} could not start: is codex-switch installed with its install.sh?"]
        return []
    _systemctl("disable", "--now", WATCH)
    return []
