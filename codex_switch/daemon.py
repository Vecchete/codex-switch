"""The Codex programs a switch concerns: the background app server, and the sessions that run.

Codex keeps its login in memory. Its background app server keeps the login it started with until it restarts
(openai/codex#42771), so a switch restarts it when it runs, and the sessions of the Codex command line that run on
it reconnect to the new one. The restart runs in a scope of its own of the user's systemd when one runs: started
from a service, the watch's timer for one, it would run in that service's cgroup, and systemd ends every process
there, the new app server with them, once the service ends. The watch also asks the app server which account it
runs with, and restarts it when that is not the login in use, as a restart that did not happen leaves it. A session
that runs alone keeps its account until it renews its token, then stops with "signed in to another account": it
needs a restart, which sessions.py brings about.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from . import appserver, files, timers
from .identity import describe

_EXTRA_BINS = (".local/bin", ".npm-global/bin", "bin")
# Codex's longest graceful stop of the app server (5 minutes), its start (30 s), and a margin.
RESTART_TIMEOUT = 420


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


def app_server(program: str) -> dict[str, Any] | None:
    """What `codex app-server daemon version` says of the app server when it runs (its socket among it), or None."""
    try:
        done = subprocess.run([program, "app-server", "daemon", "version"], capture_output=True, text=True,
                              timeout=30, env=child_env(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    lines = [line for line in (done.stdout or "").splitlines() if line.strip().startswith("{")]
    try:
        found = json.loads(lines[-1]) if lines else None
    except ValueError:
        found = None
    return found if isinstance(found, dict) and found.get("status") == "running" else None


def in_own_scope(command: list[str], description: str = "codex-switch: restart of Codex's app server") -> list[str]:
    """*command* in a scope of its own of the user's systemd when one runs, so that it outlives the service or the
    command that starts it."""
    runner = shutil.which("systemd-run", path=search_path())
    if runner and timers.available():
        return [runner, "--user", "--scope", "--quiet", "--collect", f"--description={description}", "--", *command]
    return command


def restart_app_server(*, wait: bool = False) -> bool:
    """Restarts Codex's app server when it runs. True when the restart was started, or with *wait* done."""
    program = codex()
    if not program or app_server(program) is None:
        return False
    return _restart(program, wait=wait)


def _restart(program: str, *, wait: bool) -> bool:
    command = in_own_scope([program, "app-server", "daemon", "restart"])
    try:
        if wait:
            done = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, env=child_env(), cwd="/", start_new_session=True,
                                  timeout=RESTART_TIMEOUT)
            return done.returncode == 0
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         env=child_env(), cwd="/", start_new_session=True)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return True


def heal(live_auth: Any) -> str | None:
    """Restarts Codex's app server when it runs on another account than the login in use, and says so. None when
    it runs on the login in use, does not run, or cannot be asked."""
    program = codex()
    found = app_server(program) if program else None
    path = str(found.get("socketPath") or "") if found else ""
    held = appserver.account(path) if path else None
    if program is None or held is None or not appserver.runs_another(held, describe(live_auth)):
        return None
    if _restart(program, wait=True):
        return "Codex's app server ran on another account than the one in use: it restarted to take it."
    return ("Codex's app server runs on another account than the one in use and did not restart: "
            "`codex app-server daemon restart`.")


def codex_programs() -> list[tuple[int, list[str]]]:
    """This user's Codex programs, the app server and codex-switch left out: each one's process id and words."""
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
        found.append((int(entry.name), words))
    return sorted(found)


def running_sessions() -> list[int]:
    """The process ids of this user's Codex sessions, the app server left out."""
    return [pid for pid, _words in codex_programs()]
