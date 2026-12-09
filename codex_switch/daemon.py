"""The Codex programs a switch concerns: the background app server, and the sessions that run.

Codex keeps its login in memory. Its background app server keeps the login it started with until it restarts
(openai/codex#42771), so a switch restarts it when it runs. A session that runs keeps its account until it renews
its token, then stops with "signed in to another account": it needs a restart, which a switch says.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from . import files

_EXTRA_BINS = (".local/bin", ".npm-global/bin", "bin")


def search_path() -> str:
    parts = [part for part in os.environ.get("PATH", "").split(os.pathsep) if part]
    for extra in _EXTRA_BINS:
        folder = str(files.home() / extra)
        if folder not in parts:
            parts.append(folder)
    return os.pathsep.join(parts)


def codex() -> str | None:
    return shutil.which("codex", path=search_path())


def child_env(**extra: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("CODEX_SWITCH_")}
    env["PATH"] = search_path()
    env.update(extra)
    return env


def restart_app_server() -> bool:
    """Restarts Codex's app server when it runs, in the background. True when a restart was started."""
    program = codex()
    if not program:
        return False
    try:
        done = subprocess.run([program, "app-server", "daemon", "version"], capture_output=True, text=True,
                              timeout=30, env=child_env(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return False
    lines = [line for line in (done.stdout or "").splitlines() if line.strip().startswith("{")]
    try:
        status = json.loads(lines[-1]).get("status") if lines else None
    except ValueError:
        status = None
    if status != "running":
        return False
    try:
        subprocess.Popen([program, "app-server", "daemon", "restart"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=child_env(), cwd="/",
                         start_new_session=True)
    except OSError:
        return False
    return True


def running_sessions() -> list[int]:
    """The process ids of this user's Codex sessions, the app server left out."""
    found = []
    uid = os.getuid()
    proc = Path("/proc")
    if not proc.is_dir():
        return found
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
            argv = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        words = [part.decode("utf-8", "replace") for part in argv if part]
        if not words:
            continue
        program = os.path.basename(words[0])
        node_script = len(words) > 1 and program.startswith("node") and os.path.basename(words[1]).startswith("codex")
        if not (program == "codex" or program.startswith("codex-") or node_script):
            continue
        if "app-server" in words or "codex-switch" in program:
            continue
        found.append(int(entry.name))
    return sorted(found)
