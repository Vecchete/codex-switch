"""The Codex sessions that run when codex-switch moves Codex to another account, and how they follow it.

Codex keeps its sign-in in memory. A session of the Codex command line runs either on Codex's background app server,
which holds the rollout of each thread it runs, or alone, holding the rollout of its own: Codex runs one alone with
--no-daemon, a setting given on its command line (-c), a profile and a few more. A switch restarts the app server
(daemon.py): the sessions on it reconnect and resume their threads, and a thread whose last turn a usage limit
stopped goes on with a message queued for it on the app server (`codex queue`). A session that runs alone keeps the
previous account until it ends, so once its last turn ended and it waits, it is ended with Ctrl+D, which Codex takes
for quit at its empty composer and for a delete of the character after the cursor over a draft, and resumed with
`codex resume`, with that message when a limit stopped it: typed at its shell, after Ctrl+U, which empties what was
typed there meanwhile, or run in its pane when Codex was the pane's own program. In tmux that happens once the pane
shows the composer empty, and a Codex that asks for Ctrl+D twice gets the second press while it says so. Outside tmux
only root can put a key in a terminal (TIOCSTI, Linux 6.2 and later): the codex-switch-remote service does it there
when it is installed (share/root/remote-keys.py), blind to the screen, so a session that did not end on its Ctrl+D gets
no other until its rollout changed. Without the service such a session is left, and the switch says so.

What a switch leaves to do is kept in the store, so that a later look finishes it: .sessions.json holds the threads
the app server ran at the switch whose last turn a limit stopped, until each got its message, an hour at most, the
threads that got one, and what the service answered for a session outside tmux that it did not bring back.
"""

from __future__ import annotations

import base64
import datetime
import json
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from . import daemon, files
from .store import Store, now

#: The message a thread that a limit stopped goes on with.
CARRY_ON = ("Resume after the account change: this session's Codex account reached its usage limit, so Codex now "
            "runs on another account, and the last turn stopped before its end.\n"
            "Continue where you left off. Check what was already done before you repeat a step.")
ROLLOUT = re.compile(r"^rollout-.+-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$")
#: What Codex says of a turn that the account's limit, a gateway's budget or another account's sign-in stopped.
LIMITED = re.compile(r"usage limit|budget|signed in to another account|have since logged out", re.IGNORECASE)
#: Codex's commands that are no interactive session, even when they hold a rollout.
NOT_SESSIONS = frozenset({"exec", "e", "review", "app-server", "exec-server", "mcp-server", "mcp", "login", "logout",
                          "plugin", "remote-control", "completion", "update", "doctor", "sandbox", "debug", "queue",
                          "archive", "delete", "unarchive", "migrate-rollouts", "migrate-nfs-db", "features", "help",
                          "agents", "cloud", "apply", "a"})
SHELLS = frozenset({"bash", "zsh", "fish", "sh", "dash", "ash", "ksh", "mksh", "tcsh", "csh", "yash"})
#: The socket of the codex-switch-remote service, which puts the keys in a terminal outside tmux.
REMOTE = "/run/codex-switch-remote.sock"
#: Codex's composer: its mark and a space, then what is typed, or a dim placeholder while nothing is.
PROMPT = "› "
QUIET = 10.0
RELOAD = 20.0
KEEP = 3600.0
STEP = 10.0
TAIL = 1 << 20
_SGR = re.compile(r"\x1b\[([0-9;:]*)m")
_STATE, _LOCK, _FOLLOW, _LOG = ".sessions.json", ".sessions.lock", ".follow.lock", ".sessions.log"


# Rollouts --------------------------------------------------------------------------------------------------------


def _record(line: bytes) -> dict[str, Any]:
    try:
        value = json.loads(line)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _epoch(value: Any, stamp: Any) -> float | None:
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    if isinstance(stamp, str) and stamp:
        try:
            return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _limited(error: Any) -> bool:
    if not isinstance(error, dict):
        return False
    if str(error.get("codex_error_info") or "") in ("usage_limit_exceeded", "usageLimitExceeded"):
        return True
    return bool(LIMITED.search(str(error.get("message") or "")))


def thread_of(path: Path | str) -> dict[str, Any] | None:
    """What a rollout says of its thread: its id and folder, whether a sub-agent runs it, the model of its last turn and
    the provider it runs through, which Codex keeps when it resumes it, and its last turn: running, limited (a usage
    limit, a budget or another account's sign-in stopped it), done or interrupted, with the turn's id and when it
    stopped. None when it cannot be read."""
    path = Path(path)
    match = ROLLOUT.match(path.name)
    if not match:
        return None
    try:
        with open(path, "rb") as handle:
            first = handle.readline(TAIL)
            size = os.fstat(handle.fileno()).st_size
            start = max(len(first), size - TAIL)
            handle.seek(start)
            tail = handle.read()
            written = os.fstat(handle.fileno()).st_mtime
    except OSError:
        return None
    meta = _record(first)
    head = meta.get("payload") if meta.get("type") == "session_meta" else None
    head = head if isinstance(head, dict) else {}
    source = head.get("source")
    provider = head.get("model_provider")
    thread: dict[str, Any] = {"id": match.group(1), "path": str(path), "cwd": str(head.get("cwd") or ""),
                              "subagent": source is not None and not isinstance(source, str), "model": None,
                              "provider": provider if isinstance(provider, str) and provider else None, "turn": None,
                              "turn_id": None, "stopped_at": None, "written_at": written, "whole": start == len(first)}
    lines = tail.split(b"\n")
    if not thread["whole"]:
        lines = lines[1:]
    error: Any = None
    for line in lines:
        record = _record(line)
        body = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        kind = record.get("type")
        if kind == "turn_context" and body.get("cwd"):
            thread["cwd"] = str(body["cwd"])
        if kind == "turn_context" and isinstance(body.get("model"), str) and body["model"]:
            thread["model"] = body["model"]
        if kind != "event_msg":
            continue
        event = body.get("type")
        if event in ("task_started", "turn_started"):
            error = None
            thread.update(turn="running", turn_id=body.get("turn_id"), stopped_at=None)
        elif event == "error":
            error = body
        elif event in ("task_complete", "turn_complete"):
            limited = _limited(body.get("error")) or _limited(error)
            thread.update(turn="limited" if limited else "done", turn_id=body.get("turn_id"),
                          stopped_at=_epoch(body.get("completed_at"), record.get("timestamp")))
            error = None
        elif event == "turn_aborted":
            thread.update(turn="interrupted", turn_id=body.get("turn_id"),
                          stopped_at=_epoch(None, record.get("timestamp")))
    return thread


# Processes -------------------------------------------------------------------------------------------------------


def _own_pids() -> list[int]:
    uid = os.getuid()
    found = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                if entry.stat().st_uid == uid:
                    found.append(int(entry.name))
            except OSError:
                continue
    return found


def _links(pid: int) -> list[str]:
    folder = f"/proc/{pid}/fd"
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    found = []
    for name in names:
        try:
            found.append(os.readlink(f"{folder}/{name}"))
        except OSError:
            continue
    return found


def held(pid: int) -> list[Path]:
    """The rollouts of this Codex home's sessions that process *pid* holds open. A Codex that runs with another
    CODEX_HOME runs on another login, which a switch here does not change."""
    folder = os.path.realpath(str(files.codex_home() / "sessions")) + os.sep
    return [Path(link) for link in _links(pid)
            if ROLLOUT.match(os.path.basename(link)) and os.path.realpath(link).startswith(folder)]


def _stat(pid: int) -> list[str]:
    """The fields of /proc/PID/stat after the program's name: [0] is its state, [2] its process group, [5] the
    foreground process group of its terminal, [19] when it started, in clock ticks since boot."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return []
    return text.rsplit(")", 1)[-1].split()


def started(pid: int) -> float | None:
    """When *pid* started, in seconds since the epoch, to a hundredth of a second."""
    fields = _stat(pid)
    try:
        ticks = int(fields[19])
        uptime = float(Path("/proc/uptime").read_text(encoding="ascii").split()[0])
    except (IndexError, ValueError, OSError):
        return None
    return time.time() - uptime + ticks / os.sysconf("SC_CLK_TCK")


def _alive(pid: int) -> bool:
    fields = _stat(pid)
    return bool(fields) and fields[0] != "Z"


def _foreground(pid: int) -> bool:
    """True when *pid*'s process group is the foreground of its terminal: no program in front of it, not stopped."""
    fields = _stat(pid)
    return len(fields) > 5 and fields[2] == fields[5] and fields[0] != "T"


def _environ(pid: int) -> dict[str, str]:
    try:
        data = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return {}
    found = {}
    for item in data.split(b"\0"):
        key, sep, value = item.partition(b"=")
        if sep:
            found[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return found


def _terminal(pid: int) -> str | None:
    try:
        link = os.readlink(f"/proc/{pid}/fd/0")
    except OSError:
        return None
    return link if link.startswith("/dev/pts/") or re.match(r"^/dev/tty[0-9]+$", link) else None


def _tmux_of(pid: int) -> tuple[str, str] | None:
    """The tmux server's socket and the pane a process runs in, from what tmux puts in its environment."""
    found = _environ(pid)
    socket = found.get("TMUX", "").split(",")[0]
    pane = found.get("TMUX_PANE", "")
    return (socket, pane) if socket.startswith("/") and re.fullmatch(r"%[0-9]+", pane) else None


def lone_sessions() -> list[dict[str, Any]]:
    """This user's Codex programs that run a thread themselves, not on the app server: each one's pid, words, when it
    started (and in clock ticks since boot, as /proc says it), its thread (a sub-agent's left out), whether it is an
    interactive session on a terminal, and its tmux pane."""
    found = []
    for pid, words in daemon.codex_programs():
        rollouts = held(pid)
        if not rollouts:
            continue
        threads = [thread for thread in map(thread_of, rollouts) if thread]
        terminal = _terminal(pid)
        fields = _stat(pid)
        found.append({"pid": pid, "argv": words, "start": started(pid), "tty": terminal,
                      "ticks": fields[19] if len(fields) > 19 else None,
                      "thread": next((thread for thread in threads if not thread["subagent"]), None),
                      "interactive": terminal is not None and not NOT_SESSIONS.intersection(words[1:]),
                      "tmux": _tmux_of(pid)})
    return found


def server_pids(socket_path: str) -> set[int]:
    """The processes that hold the Unix socket bound at *socket_path*: Codex's app server."""
    paths = {socket_path, os.path.realpath(socket_path)}
    inodes = set()
    try:
        with open("/proc/net/unix", encoding="utf-8", errors="replace") as handle:
            next(handle, None)
            for line in handle:
                fields = line.rstrip("\n").split(None, 7)
                if len(fields) == 8 and fields[7] in paths:
                    inodes.add(f"socket:[{fields[6]}]")
    except OSError:
        return set()
    if not inodes:
        return set()
    return {pid for pid in _own_pids() if inodes.intersection(_links(pid))}


def _threads_on(found: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    path = str(found.get("socketPath") or "") if found else ""
    threads: dict[str, dict[str, Any]] = {}
    for pid in server_pids(path) if path else set():
        for rollout in held(pid):
            thread = thread_of(rollout)
            if thread is not None:
                threads[thread["id"]] = thread
    return threads


def server_threads() -> dict[str, dict[str, Any]]:
    """The threads Codex's app server runs now, by id: empty when it does not run."""
    program = daemon.codex()
    return _threads_on(daemon.app_server(program) if program else None)


# What a switch leaves to do ----------------------------------------------------------------------------------------


def log(line: str) -> None:
    """A line of what was done, in the store's .sessions.log, which keeps about its last megabyte."""
    path = files.store_dir() / _LOG
    try:
        files.ensure_dir(files.store_dir())
        if path.exists() and path.stat().st_size > (1 << 20):
            path.replace(path.with_name(_LOG + ".1"))
        with open(path, "a", encoding="utf-8") as handle:
            os.chmod(path, 0o600)
            handle.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line + "\n")
    except OSError:
        pass


def _load() -> dict[str, dict[str, Any]]:
    found = files.read_json(files.store_dir() / _STATE)
    found = found if isinstance(found, dict) else {}
    return {key: found[key] if isinstance(found.get(key), dict) else {} for key in ("pending", "carried", "pressed")}


def _change(change: Callable[[dict[str, dict[str, Any]]], None]) -> None:
    with files.Lock(wait=10.0, name=_LOCK):
        state = _load()
        change(state)
        moment = now()
        state["pending"] = {key: value for key, value in state["pending"].items()
                            if moment - float(value.get("at") or 0) < KEEP}
        for kept in ("carried", "pressed"):
            state[kept] = {key: value for key, value in state[kept].items()
                           if moment - float(value.get("at") or 0) < 7 * 86400}
        files.ensure_dir(files.store_dir())
        files.write_json(files.store_dir() / _STATE, state)


def at_switch(switched_at: float) -> bool:
    """At a switch, before the app server restarts: each thread it runs whose last turn a limit stopped is to go on,
    once it runs again on the new account. Returns whether the app server runs."""
    program = daemon.codex()
    found = daemon.app_server(program) if program else None
    limited = {thread["id"]: {"turn": thread["turn_id"], "at": switched_at}
               for thread in _threads_on(found).values()
               if thread["turn"] == "limited" and not thread["subagent"]
               and (thread["stopped_at"] or 0) <= switched_at}
    if limited:
        try:
            _change(lambda state: state["pending"].update(limited))
        except files.Busy:
            log("busy: the threads to carry on were not kept")
    return found is not None


def carry_on(thread_id: str) -> bool:
    """Has a thread of the app server go on with CARRY_ON: Codex queues it, and runs it at once when the thread
    waits."""
    program = daemon.codex()
    if program is None:
        return False
    try:
        done = subprocess.run([program, "queue", "--thread", thread_id, "--message", CARRY_ON], capture_output=True,
                              text=True, timeout=60, env=daemon.child_env(), stdin=subprocess.DEVNULL, cwd="/")
    except (OSError, subprocess.TimeoutExpired):
        return False
    log(f"carry-on {thread_id}: {'queued' if done.returncode == 0 else (done.stderr or done.stdout).strip()[:200]}")
    return done.returncode == 0


def _carry_on_pending(*, reload: bool) -> int:
    """Gives each thread still waiting for its message the message once the app server runs it again, *reload*
    waiting up to RELOAD seconds for the sessions to reconnect after a restart. Returns how many still wait."""
    pending = _load()["pending"]
    if not pending:
        return 0
    deadline = time.monotonic() + (RELOAD if reload else 0.0)
    threads = server_threads()
    while not set(pending).issubset(threads) and time.monotonic() < deadline:
        time.sleep(0.5)
        threads = server_threads()
    done, gone = {}, []
    for thread_id, entry in pending.items():
        thread = threads.get(thread_id)
        if thread is None:
            continue
        if thread["turn"] != "limited" or thread["turn_id"] != entry.get("turn"):
            gone.append(thread_id)
        elif carry_on(thread_id):
            done[thread_id] = {"turn": entry.get("turn"), "at": now()}

    def record(state: dict[str, dict[str, Any]]) -> None:
        for thread_id in list(done) + gone:
            state["pending"].pop(thread_id, None)
        state["carried"].update(done)

    if done or gone:
        _change(record)
    return len(pending) - len(done) - len(gone)


# Sessions that run alone, in tmux ---------------------------------------------------------------------------------


def _tmux(socket: str, *arguments: str) -> str | None:
    """A tmux command on the server at *socket*, its output: -u, as Codex's composer mark is no ASCII."""
    program = shutil.which("tmux", path=daemon.search_path())
    if program is None:
        return None
    try:
        done = subprocess.run([program, "-u", "-S", socket, *arguments], capture_output=True, encoding="utf-8",
                              errors="replace", timeout=5, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None


_PANE = "\t".join(["#{pane_tty}", "#{pane_pid}", "#{pane_in_mode}", "#{cursor_x}", "#{cursor_y}",
                   "#{pane_current_command}", "#{pane_current_path}", "#{pane_dead}"])


def _pane(socket: str, pane: str) -> dict[str, Any] | None:
    shown = _tmux(socket, "display-message", "-p", "-t", pane, _PANE)
    fields = shown.rstrip("\n").split("\t") if shown else []
    if len(fields) != 8:
        return None
    try:
        return {"tty": fields[0], "pid": int(fields[1]), "mode": fields[2] != "0", "x": int(fields[3]),
                "y": int(fields[4]), "command": fields[5], "path": fields[6], "dead": fields[7] == "1"}
    except ValueError:
        return None


def composer_empty(line: str, cursor: int) -> bool:
    """True for the line of Codex's composer with nothing typed: its mark, the cursor right after it, and nothing
    after it but the dim placeholder. *line* is the line as tmux captures it with its colors (capture-pane -e)."""
    segments: list[tuple[str, bool]] = []
    dim = False
    last = 0
    for match in _SGR.finditer(line):
        segments.append((line[last:match.start()], dim))
        for code in re.split(r"[;:]", match.group(1)):
            if code in ("", "0", "22"):
                dim = False
            elif code == "2":
                dim = True
        last = match.end()
    segments.append((line[last:], dim))
    plain = "".join(text for text, _dim in segments)
    if not plain.startswith(PROMPT) or cursor != len(PROMPT):
        return False
    offset = 0
    for text, dimmed in segments:
        for character in text:
            if offset >= len(PROMPT) and not character.isspace() and not dimmed:
                return False
            offset += 1
    return True


def _quiet(thread: dict[str, Any]) -> bool:
    """True when the thread's last turn ended and nothing was written to its rollout for QUIET seconds."""
    if thread["turn"] == "running" or (thread["turn"] is None and not thread["whole"]):
        return False
    return time.time() - float(thread["written_at"] or 0) >= QUIET


def _carried(thread: dict[str, Any], switched_at: float) -> bool:
    """True when a limit stopped the thread's last turn before the switch: it goes on with CARRY_ON."""
    return thread["turn"] == "limited" and (thread["stopped_at"] or 0) <= switched_at


def _waits(session: dict[str, Any], thread: dict[str, Any], pane: dict[str, Any], socket: str) -> bool:
    """True while the session waits for the person with nothing typed, in a pane out of copy mode."""
    if pane["mode"] or not _foreground(session["pid"]) or not _quiet(thread):
        return False
    line = _tmux(socket, "capture-pane", "-p", "-e", "-t", pane_id(session), "-S", str(pane["y"]), "-E",
                 str(pane["y"]))
    return line is not None and composer_empty(line.rstrip("\n"), pane["x"])


def pane_id(session: dict[str, Any]) -> str:
    return session["tmux"][1]


def _wait(test: Callable[[], bool], seconds: float) -> bool:
    end = time.monotonic() + seconds
    while True:
        if test():
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.1)


def resume_words(session: dict[str, Any], thread: dict[str, Any], *, folder: str | None, switched_at: float,
                 program: str = "codex") -> list[str]:
    """`codex resume` for the session's thread: in its folder when *folder*, the one it will run in, is another, as it
    ran (with or without the app server), and with CARRY_ON on one line when a limit stopped its last turn before the
    switch."""
    words = [program, "resume"]
    if "--no-daemon" in session["argv"]:
        words.append("--no-daemon")
    if thread["cwd"] and folder is not None and os.path.realpath(thread["cwd"]) != os.path.realpath(folder):
        words += ["-C", thread["cwd"]]
    words.append(thread["id"])
    if _carried(thread, switched_at):
        words.append(CARRY_ON.replace("\n", " "))
    return words


def _codex_for(shell: int) -> str:
    """How the shell of *shell* names Codex: `codex`, or its path when that shell's PATH does not find it."""
    path = _environ(shell).get("PATH") or os.environ.get("PATH", "")
    if shutil.which("codex", path=path):
        return "codex"
    return daemon.codex() or "codex"


def _quit(session: dict[str, Any], socket: str, pane: str) -> bool:
    """Ends the Codex of *session*, at its empty composer: Ctrl+D, which quits there. A Codex that asks for it twice
    ("ctrl + d again to quit", as Codex did for a while) gets the second press only while it shows that: a key that
    came once Codex ended would reach the shell, where Ctrl+D ends the shell too. True once the session ended."""
    if _tmux(socket, "send-keys", "-t", pane, "C-d") is None:
        return False
    if _wait(lambda: not _alive(session["pid"]), 0.4):
        return True
    screen = _tmux(socket, "capture-pane", "-p", "-t", pane) or ""
    if "again to quit" in screen and _alive(session["pid"]) and _foreground(session["pid"]):
        _tmux(socket, "send-keys", "-t", pane, "C-d")
    return _wait(lambda: not _alive(session["pid"]), 15.0)


def bring_back(session: dict[str, Any], switched_at: float) -> str:
    """Ends a session that runs alone in its tmux pane and resumes it there, on the login in use now: "done", "later"
    while it does not wait with nothing typed, or "left" when its pane cannot be reached."""
    socket, pane = session["tmux"]
    thread = session["thread"]
    shown = _pane(socket, pane)
    if thread is None or shown is None or shown["tty"] != session["tty"]:
        return "left"
    if not _waits(session, thread, shown, socket):
        return "later"
    own = shown["pid"] == session["pid"]
    if own and _tmux(socket, "set-option", "-p", "-t", pane, "remain-on-exit", "on") is None:
        # A tmux before 3.0 has no pane option: the pane would close with Codex.
        return "left"
    if not _quit(session, socket, pane):
        if own:
            _tmux(socket, "set-option", "-p", "-u", "-t", pane, "remain-on-exit")
        return "later"
    carried = _carried(thread, switched_at)
    if own:
        _wait(lambda: bool((_pane(socket, pane) or {}).get("dead")), 2.0)
        folder = thread["cwd"] if thread["cwd"] and os.path.isdir(thread["cwd"]) else shown["path"]
        words = resume_words(session, thread, folder=folder, switched_at=switched_at,
                             program=daemon.codex() or "codex")
        # One command line, which tmux runs with its shell, as every tmux runs a single argument.
        done = _tmux(socket, "respawn-pane", "-t", pane, "-c", folder, shlex.join(words)) is not None
        _tmux(socket, "set-option", "-p", "-u", "-t", pane, "remain-on-exit")
    else:
        back = _wait(lambda: (_pane(socket, pane) or {}).get("command") in SHELLS, 3.0)
        now_shown = _pane(socket, pane) if back else None
        if now_shown is None:
            log(f"restart {thread['id']}: Codex ended in {pane}, but no shell came back to type its resume in")
            return "left"
        words = resume_words(session, thread, folder=now_shown["path"], switched_at=switched_at,
                             program=_codex_for(now_shown["pid"]))
        # Ctrl+U first: what was typed at the shell meanwhile would run as part of the line.
        done = _tmux(socket, "send-keys", "-t", pane, "C-u") is not None
        done = done and _tmux(socket, "send-keys", "-t", pane, "-l", shlex.join(words)) is not None
        time.sleep(0.2)
        done = done and _tmux(socket, "send-keys", "-t", pane, "Enter") is not None
    log(f"restart {thread['id']} in {pane}: {'resumed' if done else 'not resumed'}")
    if done and carried:
        try:
            _change(lambda state: state["carried"].update({thread["id"]: {"turn": thread["turn_id"], "at": now()}}))
        except files.Busy:
            pass
    return "done" if done else "left"


# Sessions that run alone, outside tmux ------------------------------------------------------------------------------


def _remote_socket() -> str:
    return os.environ.get("CODEX_SWITCH_REMOTE_SOCKET") or REMOTE


def remote_installed() -> bool:
    """True when the codex-switch-remote service listens: root's, installed with `sudo ./install.sh --root`."""
    try:
        return stat.S_ISSOCK(os.stat(_remote_socket()).st_mode)
    except OSError:
        return False


def _shell_of(session: dict[str, Any]) -> int | None:
    """The shell a session outside tmux runs under, which takes its terminal back once Codex ended: the leader of the
    terminal's session, a shell of this user that runs Codex as a job of its own. None when there is none, as for a
    Codex that is its terminal's own program."""
    fields = _stat(session["pid"])
    if len(fields) < 5 or fields[4] == "0":
        return None
    leader = int(fields[3])
    shell = _stat(leader)
    if leader == session["pid"] or len(shell) < 5 or shell[3] != fields[3] or shell[4] != fields[4] \
            or shell[2] == fields[2]:
        return None
    try:
        if Path(f"/proc/{leader}").stat().st_uid != os.getuid():
            return None
        name = Path(f"/proc/{leader}/comm").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    return leader if name in SHELLS else None


def _program_of(session: dict[str, Any]) -> str | None:
    """What the session's shell finds Codex by: `codex` when the PATH it gave the session's job finds it, else the
    program the session runs. None when that program was replaced since it started."""
    fields = _stat(session["pid"])
    job = int(fields[2]) if len(fields) > 2 and fields[2].isdigit() else session["pid"]
    path = _environ(job).get("PATH") or _environ(session["pid"]).get("PATH")
    if path and shutil.which("codex", path=path):
        return "codex"
    try:
        runs = os.readlink(f"/proc/{session['pid']}/exe")
    except OSError:
        return None
    return None if runs.endswith(" (deleted)") else runs


def _ask_remote(request: str) -> str:
    """The codex-switch-remote service's answer to *request*, "refused service" when it cannot be asked. It answers
    once it is done: 25 seconds at most."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(60)
            connection.connect(_remote_socket())
            connection.sendall(request.encode() + b"\n")
            answer = connection.makefile("rb").readline(200)
    except OSError:
        return "refused service"
    return answer.decode("ascii", "replace").strip() or "refused service"


def bring_back_outside(session: dict[str, Any], switched_at: float) -> str:
    """Has the codex-switch-remote service end a session that runs alone outside tmux and resume it at its shell, on
    the login in use now: "done", "later" while it does not wait, or did not end on the Ctrl+D it got and its rollout
    did not change since, or "left" when the service refuses it. What the service answered for a turn of the session
    holds until its rollout changes: it is not asked again meanwhile."""
    thread = session["thread"]
    if thread is None or session["ticks"] is None:
        return "left"
    if not _foreground(session["pid"]) or not _quiet(thread):
        return "later"
    key = f"{session['pid']}-{session['ticks']}"
    # Blind to the screen: a Ctrl+D Codex did not end on fell on a draft. Another waits for the person's next move.
    answered = _load()["pressed"].get(key, {})
    if answered.get("written_at") == thread["written_at"]:
        return "later" if answered.get("answer", "later") == "later" else "left"
    program = _program_of(session)
    if program is None:
        log(f"restart {thread['id']} outside tmux: the program it runs was replaced since it started")
        return "left"
    carried = _carried(thread, switched_at)
    answer = _ask_remote(f"resume {session['pid']} {session['ticks']} {thread['id']} {'c' if carried else '-'} "
                         f"{base64.b64encode(program.encode()).decode()}")
    log(f"restart {thread['id']} outside tmux: {answer}")
    # What may be otherwise a moment later is asked again: a refusal of that moment, or no service to ask.
    passing = answer in ("resumed", "refused again", "refused foreground", "refused service")
    try:
        if answer == "resumed" and carried:
            _change(lambda state: state["carried"].update({thread["id"]: {"turn": thread["turn_id"], "at": now()}}))
        elif not passing:
            _change(lambda state: state["pressed"].update(
                {key: {"written_at": thread["written_at"], "answer": answer, "at": now()}}))
    except files.Busy:
        pass
    if answer == "resumed":
        return "done"
    return "later" if answer in ("later", "refused again", "refused foreground") else "left"


# Following a switch ----------------------------------------------------------------------------------------------


def _reachable(session: dict[str, Any], in_tmux: bool, remote: bool) -> bool:
    """True for a session that can be brought along: an interactive one, in tmux, or outside it under its shell with
    the codex-switch-remote service there."""
    if not session["interactive"]:
        return False
    if session["tmux"] and in_tmux:
        return True
    return remote and _shell_of(session) is not None


def reachable(session: dict[str, Any], in_tmux: bool, remote: bool) -> bool:
    """Whether a switch would bring *session* along, for what an act says it would do."""
    return _reachable(session, in_tmux, remote)


def _bring_back_all(switched_at: float) -> tuple[int, int]:
    """Each session that runs alone and started before the switch: brought back when it can be. Returns how many
    wait for a better moment, and how many nothing can reach (outside tmux without the codex-switch-remote service, or
    not a session)."""
    waiting = left = 0
    in_tmux = shutil.which("tmux", path=daemon.search_path()) is not None
    remote = remote_installed()
    for session in lone_sessions():
        if session["start"] is None or session["start"] >= switched_at:
            continue
        if not _reachable(session, in_tmux, remote):
            left += 1
            continue
        if session["tmux"] and in_tmux:
            result = bring_back(session, switched_at)
        else:
            result = bring_back_outside(session, switched_at)
        waiting += result == "later"
        left += result == "left"
    return waiting, left


def unreachable(switched_at: float) -> int:
    """The sessions that run alone, started before the switch, that nothing can bring along: outside tmux without the
    codex-switch-remote service, or not sessions (codex exec)."""
    in_tmux = shutil.which("tmux", path=daemon.search_path()) is not None
    remote = remote_installed()
    return sum(1 for session in lone_sessions()
               if session["start"] is not None and session["start"] < switched_at
               and not _reachable(session, in_tmux, remote))


def _switched_at(store: Store) -> float:
    try:
        return float(store.state().get("switched_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def follow(store: Store, *, reload: bool) -> int:
    """One look after a switch: the threads of the app server that a limit stopped go on, and the sessions that run
    alone in tmux come back on the login in use. Returns how many sessions nothing can bring along."""
    switched_at = _switched_at(store)
    if not switched_at:
        return 0
    try:
        with files.Lock(wait=2.0, name=_FOLLOW):
            _carry_on_pending(reload=reload)
            return _bring_back_all(switched_at)[1]
    except files.Busy:
        return unreachable(switched_at)


def keep_following(store: Store) -> None:
    """After a switch by hand, in the background: one look, then another every STEP seconds while a session in tmux
    waits for a moment it can be brought back, an hour at most, and while a thread of the app server is not back for
    its message, a minute at most. One follower at a time."""
    try:
        with files.Lock(wait=30.0, name=_FOLLOW):
            begun = time.monotonic()
            first = True
            while files.store_dir().is_dir():
                switched_at = _switched_at(store)
                if not switched_at:
                    return
                pending = _carry_on_pending(reload=first)
                later = _bring_back_all(switched_at)[0]
                first = False
                spent = time.monotonic() - begun
                if spent >= KEEP or not (later or (pending and spent < 60.0)):
                    return
                time.sleep(STEP)
    except files.Busy:
        return


def follow_in_background() -> bool:
    """Starts `codex-switch watch sessions` in the background, which restarts the app server and then follows the
    switch; in a scope of its own of the user's systemd when one runs, so that it outlives the command."""
    entry = os.path.realpath(sys.argv[0])
    if not os.path.isfile(entry):
        return False
    path = files.store_dir() / _LOG
    try:
        files.ensure_dir(files.store_dir())
        with open(path, "a", encoding="utf-8") as output:
            os.chmod(path, 0o600)
            subprocess.Popen(daemon.in_own_scope([sys.executable, "-I", entry, "watch", "sessions"],
                                                 "codex-switch: the Codex sessions follow the switch"),
                             stdin=subprocess.DEVNULL, stdout=output, stderr=output, cwd="/",
                             start_new_session=True)
    except OSError:
        return False
    return True
