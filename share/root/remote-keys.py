#!/usr/bin/env -S python3 -I -S
"""Brings back a Codex session that runs alone outside tmux on the account a switch moved Codex to, for the user the
session belongs to. Codex keeps its sign-in in memory, so such a session goes on with the account it started on until
it ends. codex-switch ends it and resumes its thread by itself in tmux. Outside tmux, only CAP_SYS_ADMIN can put a key
in a terminal that isn't one's own (TIOCSTI), and only CAP_SYS_PTRACE can read which files a program of another user
holds, so this runs as root: systemd starts it for each connection to the codex-switch-remote socket, with the
connection as its standard input and output.

The request is one line: ping, answered ready, or

    resume PID START THREAD CARRY PROGRAM

for the Codex process PID that started at START, field 22 of /proc/PID/stat, and runs the thread THREAD: CARRY is c
when the thread goes on with the words a stop at the usage limit calls for, - when not, and PROGRAM, in base64, the
name the session's shell finds Codex by, codex, or else the path of the program PID runs. The answer is one line:
resumed, later when Codex didn't end (as with something typed in its composer), ended when Codex ended but its shell
didn't wait for a command again, or refused and why.

It presses Ctrl+D once, which ends Codex at its empty composer, and once Codex ended and its shell waits for a command
again, types there Ctrl+U, which empties what was typed at the shell meanwhile, then `codex resume`, with --no-daemon
when the session ran with it, -C and the thread's folder when that isn't the shell's, the thread, and those words when
CARRY asks for them, then Enter. It does that and nothing else, and only when
- the process runs as the user who asks, read from the socket, is called codex and started at START,
- it holds the rollout of THREAD, a file of that user, of a thread of its own rather than of a sub-agent,
- PROGRAM is codex, or the program the process runs,
- its controlling terminal is a pseudo-terminal of that user, where it is the foreground, in raw mode, as Codex keeps
  it while it reads keys,
- every process on that terminal runs as that user, so no program of another user, a root shell the session runs
  under for one, ever reads a key it presses. A container's terminal of the same number, in a devpts of its own, is
  another terminal, of another session,
- the session of that terminal is the one of a shell of that user, which runs Codex as a job of its own, so that it
  takes the terminal back once Codex ended: bash, zsh, fish, sh, dash, ash, ksh, mksh, tcsh, csh or yash,
- it didn't do the same for that process in the last 20 seconds.
Ctrl+D goes only while all of that holds, and each key of the line only while the shell is still the foreground. A
Codex that didn't end within 15 seconds is left as it is, and gets no second key.
"""
import base64
import fcntl
import json
import os
import re
import shlex
import socket
import stat
import struct
import sys
import termios
import time

CTRL_D, CTRL_U, ENTER = b"\x04", b"\x15", b"\r"
AGAIN = 20
# How long Codex may take to end after Ctrl+D, and its shell to wait for a command again, which it must do SETTLE
# seconds on end before the first key of the line goes. The tests shorten the first two.
QUIT = float(os.environ.get("CODEX_SWITCH_REMOTE_QUIT") or 15)
BACK = float(os.environ.get("CODEX_SWITCH_REMOTE_BACK") or 5)
SETTLE = 0.3
# The majors of Unix98 pseudo-terminals, /dev/pts/N.
PTS = range(136, 144)
STATE = os.environ.get("RUNTIME_DIRECTORY") or "/run/codex-switch-remote"
UUID = rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
REQUEST = re.compile(rb"resume ([0-9]{1,10}) ([0-9]{1,20}) (" + UUID + rb") ([c-]) ([A-Za-z0-9+/=]{4,5464})\n?")
LONGEST = 8192
ROLLOUT = re.compile(r"rollout-.+-(" + UUID.decode() + r")\.jsonl")
SHELLS = frozenset({"bash", "zsh", "fish", "sh", "dash", "ash", "ksh", "mksh", "tcsh", "csh", "yash"})
# The words a thread a limit stopped goes on with, as codex-switch has Codex queue them, on one line.
CARRY_ON = ("Resume after the account change: this session's Codex account reached its usage limit, so Codex now runs "
            "on another account, and the last turn stopped before its end. Continue where you left off. Check what "
            "was already done before you repeat a step.")
# How much of a rollout is read: its first line, which says whose thread it is, and its end, which says its folder.
TAIL = 1 << 20


class Refused(Exception):
    pass


def read(folder, name):
    fd = os.open(name, os.O_RDONLY | os.O_CLOEXEC, dir_fd=folder)
    try:
        data = b""
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                return data.decode("ascii", "replace")
            data += chunk
    finally:
        os.close(fd)


def process(pid, terminal=None):
    """What /proc says of PID: its name, state, process group, session, controlling terminal, the foreground group
    there, its start and its user ids, all of one process even when its pid is taken again meanwhile. With TERMINAL,
    only its terminal when that is another. None when it's gone."""
    try:
        folder = os.open(f"/proc/{pid}", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        text = read(folder, "stat")
        fields = text[text.rfind(")") + 2:].split()
        found = {"name": text[text.find("(") + 1:text.rfind(")")], "state": fields[0], "pgrp": int(fields[2]),
                 "session": int(fields[3]), "tty": int(fields[4]), "tpgid": int(fields[5]), "start": fields[19]}
        if terminal is not None and found["tty"] != terminal:
            return found
        uids = next(line.split()[1:5] for line in read(folder, "status").splitlines() if line.startswith("Uid:"))
        found["uids"] = {int(uid) for uid in uids}
        return found
    except (OSError, ValueError, IndexError, StopIteration):
        return None
    finally:
        os.close(folder)


def users_on(terminal, session):
    """The user ids of every process whose controlling terminal is TERMINAL, the terminal of SESSION. A terminal is the
    controlling terminal of one session at a time, so a process of another session with a terminal of that number is
    on another terminal: one of a container, whose pseudo-terminals are numbered from 0 too."""
    users = set()
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            found = process(entry, terminal)
            if found is not None and found["tty"] == terminal and found["session"] == session:
                users |= found["uids"]
    return users


def printable(text):
    return bool(text) and not any(ord(character) < 32 or ord(character) == 127 for character in text)


def record(line):
    try:
        value = json.loads(line)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def thread_folder(uid, pid, thread):
    """The folder THREAD runs in, from its rollout, which PID holds open: the last one Codex gave it. Raises Refused
    when PID holds no rollout of THREAD that is a file of UID, or the rollout is a sub-agent's."""
    fds = f"/proc/{pid}/fd"
    try:
        names = os.listdir(fds)
    except OSError:
        raise Refused("thread") from None
    for name in names:
        try:
            match = ROLLOUT.fullmatch(os.path.basename(os.readlink(f"{fds}/{name}")))
            if match is None or match.group(1) != thread:
                continue
            fd = os.open(f"{fds}/{name}", os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != uid:
                continue
            with os.fdopen(os.dup(fd), "rb") as handle:
                first = handle.readline(TAIL)
                start = max(len(first), info.st_size - TAIL)
                handle.seek(start)
                lines = handle.read(TAIL).split(b"\n")
        except OSError:
            continue
        finally:
            os.close(fd)
        meta = record(first)
        head = meta.get("payload") if meta.get("type") == "session_meta" else None
        if not isinstance(head, dict):
            raise Refused("thread")
        source = head.get("source")
        if source is not None and not isinstance(source, str):
            raise Refused("thread")
        folder = head.get("cwd")
        for line in lines[1:] if start > len(first) else lines:
            context = record(line)
            body = context.get("payload")
            if context.get("type") == "turn_context" and isinstance(body, dict) and body.get("cwd"):
                folder = body["cwd"]
        if not isinstance(folder, str) or not folder.startswith("/") or not printable(folder):
            raise Refused("thread")
        return folder
    raise Refused("thread")


def words_of(pid):
    with open(f"/proc/{pid}/cmdline", "rb") as handle:
        return [word.decode("utf-8", "replace") for word in handle.read().split(b"\0") if word]


def session_of(uid, pid, start, thread, carry, program):
    """The session, once Ctrl+D may go there: its terminal, opened, and the line to type at its shell. Raises
    Refused."""
    found = process(pid)
    if found is None or found["start"] != start:
        raise Refused("process")
    if found["uids"] != {uid}:
        raise Refused("user")
    if not (found["name"] == "codex" or found["name"].startswith("codex-")):
        raise Refused("codex")
    folder = thread_folder(uid, pid, thread)
    try:
        runs = os.readlink(f"/proc/{pid}/exe")
        argv = words_of(pid)
    except OSError:
        raise Refused("process") from None
    if not printable(program) or not (program == "codex" or (program == runs and program.startswith("/"))):
        raise Refused("program")
    leader = found["session"]
    shell = process(leader)
    if shell is None or leader == pid or shell["uids"] != {uid} or shell["tty"] != found["tty"] \
            or shell["session"] != leader or shell["name"] not in SHELLS or shell["pgrp"] == found["pgrp"]:
        raise Refused("shell")
    try:
        here = os.readlink(f"/proc/{leader}/cwd")
    except OSError:
        raise Refused("shell") from None
    major, minor = os.major(found["tty"]), os.minor(found["tty"])
    if major not in PTS:
        raise Refused("terminal")
    try:
        fd = os.open(f"/dev/pts/{(major - PTS[0]) * 256 + minor}", os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        raise Refused("terminal") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISCHR(info.st_mode) or (os.major(info.st_rdev), os.minor(info.st_rdev)) != (major, minor) \
                or info.st_uid != uid:
            raise Refused("terminal")
        if termios.tcgetattr(fd)[3] & (termios.ICANON | termios.ECHO):
            raise Refused("mode")
        if users_on(found["tty"], leader) != {uid}:
            raise Refused("others")
    except BaseException:
        os.close(fd)
        raise
    words = [program, "resume"] + (["--no-daemon"] if "--no-daemon" in argv[1:] else [])
    words += (["-C", folder] if folder != here else []) + [thread] + ([CARRY_ON] if carry else [])
    return {"fd": fd, "uid": uid, "pid": pid, "start": start, "pgrp": found["pgrp"], "terminal": found["tty"],
            "shell": leader, "shell_start": shell["start"], "shell_pgrp": shell["pgrp"],
            "line": CTRL_U + shlex.join(words).encode("utf-8") + ENTER}


def in_front(pid, start, terminal, pgrp):
    """True while PID, which started at START, is alive in the process group PGRP, the foreground on TERMINAL."""
    found = process(pid, terminal)
    return found is not None and found["start"] == start and found["tty"] == terminal and found["pgrp"] == pgrp \
        and found["tpgid"] == pgrp and found["state"] not in ("Z", "X", "T", "t")


def gone(pid, start):
    found = process(pid)
    return found is None or found["start"] != start or found["state"] in ("Z", "X")


def until(test, seconds, steady=0.0):
    """Waits up to SECONDS for TEST to hold STEADY seconds on end. True when it did."""
    end = time.monotonic() + seconds
    since = None
    while True:
        moment = time.monotonic()
        if test():
            since = moment if since is None else since
            if moment - since >= steady:
                return True
        else:
            since = None
        if moment >= end:
            return False
        time.sleep(0.05)


def press(fd, key):
    try:
        fcntl.ioctl(fd, termios.TIOCSTI, key)
    except OSError:
        raise Refused("kernel") from None


def bring_back(session):
    """Ctrl+D, then the resume at the shell, on the terminal session_of opened, which it closes. Raises Refused."""
    fd, terminal, shell = session["fd"], session["terminal"], session["shell"]
    try:
        if not in_front(session["pid"], session["start"], terminal, session["pgrp"]):
            raise Refused("foreground")
        press(fd, CTRL_D)
        if not until(lambda: gone(session["pid"], session["start"]), QUIT):
            return "later"

        def back():
            found = process(shell, terminal)
            return found is not None and found["state"] == "S" \
                and in_front(shell, session["shell_start"], terminal, session["shell_pgrp"])

        if not until(back, BACK, SETTLE) or users_on(terminal, shell) != {session["uid"]}:
            return "ended"
        for byte in session["line"]:
            if not in_front(shell, session["shell_start"], terminal, session["shell_pgrp"]):
                return "ended"
            press(fd, bytes([byte]))
        return "resumed"
    finally:
        os.close(fd)


def answer(uid, request):
    if request.rstrip(b"\n") == b"ping":
        return "ready"
    match = REQUEST.fullmatch(request)
    try:
        program = base64.b64decode(match.group(5), validate=True).decode("utf-8") if match else None
    except ValueError:
        program = None
    if program is None:
        print(f"refused (request) for uid {uid}", file=sys.stderr)
        return "refused request"
    pid, start, thread, carry = int(match.group(1)), match.group(2).decode(), match.group(3).decode(), match.group(4)
    os.makedirs(STATE, mode=0o700, exist_ok=True)
    try:
        with open(os.path.join(STATE, "lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for name in os.listdir(STATE):
                path = os.path.join(STATE, name)
                try:
                    if name != "lock" and time.time() - os.stat(path).st_mtime > 3600:
                        os.unlink(path)
                except OSError:
                    pass
            mark = os.path.join(STATE, f"{uid}-{pid}-{start}")
            if os.path.exists(mark) and time.time() - os.stat(mark).st_mtime < AGAIN:
                raise Refused("again")
            session = session_of(uid, pid, start, thread, carry == b"c", program)
            # From here on it counts as done, whatever comes of it.
            open(mark, "w").close()
        result = bring_back(session)
    except Refused as refusal:
        print(f"refused ({refusal.args[0]}) for uid {uid}, pid {pid}", file=sys.stderr)
        return f"refused {refusal.args[0]}"
    print(f"{result}: the Codex session of uid {uid}, pid {pid}, thread {thread}", file=sys.stderr)
    return result


def main():
    connection = socket.socket(fileno=0)
    try:
        connection.settimeout(5)
        _, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                              struct.calcsize("3i")))
        request = b""
        while not request.endswith(b"\n") and len(request) <= LONGEST:
            chunk = connection.recv(LONGEST)
            if not chunk:
                break
            request += chunk
        reply = answer(uid, request)
        connection.sendall(reply.encode() + b"\n")
    except OSError:
        return 1
    finally:
        connection.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
