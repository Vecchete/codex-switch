"""The service of root that brings back a Codex session that runs alone outside tmux: share/root/remote-keys.py.

A real bash runs a stand-in Codex (fake_tui.py, called codex) as its job in front, on a pseudo-terminal of their own,
as the user 4242, and the `codex` its PATH finds writes down how it was run. Each request goes over a socket, handed
to the service as systemd hands it over. Only root with CAP_SYS_ADMIN can put a key in a terminal that isn't its own,
and only CAP_SYS_PTRACE lets it read which files a process of another user holds: the suite runs as root in a
container started with --cap-add SYS_ADMIN --cap-add SYS_PTRACE (tests/run.sh), and is skipped elsewhere, but for
what needs neither.
"""

from __future__ import annotations

import base64
import fcntl
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
import uuid
from pathlib import Path

from support import ROOT

HELPER = ROOT / "share" / "root" / "remote-keys.py"
TUI = ROOT / "tests" / "fake_tui.py"
_CAPABILITIES = int(next(line.split()[1] for line in open("/proc/self/status") if line.startswith("CapEff:")), 16)
CAPABLE = os.geteuid() == 0 and _CAPABILITIES >> 21 & 1 == 1 and _CAPABILITIES >> 19 & 1 == 1
USER, OTHER = 4242, 4243
CLIENT = """
import socket, sys
connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
connection.connect(sys.argv[1])
connection.sendall(sys.argv[2].encode())
print(connection.makefile().readline().strip())
"""
# The `codex` the shell finds, and the `resume` a Python run by its path finds in the shell's folder: each writes
# down how it was run.
RECORDER = """
import json, os, sys
with open(os.environ["FAKE_CODEX_DIR"] + "/typed", "a") as handle:
    handle.write(json.dumps({"program": "codex", "words": sys.argv[1:]}) + "\\n")
"""
BY_PATH = """
import json, os, sys
with open(os.environ["FAKE_CODEX_DIR"] + "/typed", "a") as handle:
    handle.write(json.dumps({"program": sys.executable, "words": ["resume"] + sys.argv[1:]}) + "\\n")
"""


def helper():
    spec = importlib.util.spec_from_file_location("remote_keys", HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Words(unittest.TestCase):
    def test_a_thread_goes_on_with_the_words_codex_switch_queues(self):
        sys.path.insert(0, str(ROOT))
        try:
            from codex_switch import sessions
        finally:
            sys.path.pop(0)
        self.assertEqual(helper().CARRY_ON, sessions.CARRY_ON.replace("\n", " "))


@unittest.skipUnless(CAPABLE, "needs root with CAP_SYS_ADMIN and CAP_SYS_PTRACE, as tests/run.sh gives in a container")
class RemoteKeys(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="codex-switch-remote-"))
        self.base.chmod(0o755)
        self.addCleanup(shutil.rmtree, self.base, True)
        self.logs = self.base / "logs"
        self.sessions = self.base / "sessions"
        self.programs = self.base / "programs"
        self.recorder = self.base / "recorder"
        self.work = self.base / "work"
        self.other = self.base / "other"
        for folder, mode in ((self.logs, 0o777), (self.sessions, 0o777), (self.programs, 0o755),
                             (self.recorder, 0o755), (self.work, 0o755), (self.other, 0o755)):
            folder.mkdir()
            folder.chmod(mode)
        self.state = self.base / "state"
        for name in ("codex", "notcodex"):
            self.script(self.programs / name, TUI.read_text())
        self.script(self.recorder / "codex", RECORDER)
        (self.work / "resume").write_text(BY_PATH)
        self.leaders: list[int] = []
        self.masters: list[int] = []
        self.addCleanup(self.close)

    def script(self, path: Path, source: str) -> None:
        path.write_text(f"#!{sys.executable} -I\n{source}")
        path.chmod(0o755)

    def close(self):
        for leader in self.leaders:
            for entry in Path("/proc").iterdir():
                try:
                    fields = (entry / "stat").read_text().rpartition(")")[2].split()
                    if entry.name.isdigit() and int(fields[3]) == leader:
                        os.kill(int(entry.name), 9)
                except (OSError, ValueError, IndexError):
                    continue
            try:
                os.waitpid(leader, 0)
            except OSError:
                pass
        for master in self.masters:
            os.close(master)

    # Sessions ----------------------------------------------------------------------------------------------------

    def rollout(self, *, source: object = "cli", cwd: Path | None = None) -> tuple[str, Path]:
        thread = str(uuid.uuid4())
        path = self.sessions / f"rollout-2026-12-10T12-00-00-{thread}.jsonl"
        where = str(cwd or self.work)
        records = [{"timestamp": "2026-12-10T12:00:00.000Z", "type": "session_meta",
                    "payload": {"id": thread, "cwd": where, "originator": "codex-tui", "source": source}},
                   {"timestamp": "2026-12-10T12:00:00.000Z", "type": "turn_context", "payload": {"cwd": where}}]
        path.write_text("".join(json.dumps(record) + "\n" for record in records))
        os.chown(path, USER, USER)
        return thread, path

    def session(self, *flags: str, shell: str = "bash", program: str = "codex", source: object = "cli",
                cwd: Path | None = None, owned: bool = True, under_root: bool = False,
                prompt_command: str = "") -> dict:
        """A Codex session that runs alone: by default the job in front of an interactive bash on a terminal of their
        own. SHELL none runs Codex as the terminal's own program, script under a bash without job control, loop at
        a bash that starts it again once it ended, and background behind its bash."""
        thread, rollout = self.rollout(source=source, cwd=cwd)
        command = f"{self.programs / program} {rollout} {' '.join(flags)}"
        env = {"PATH": f"{self.recorder}:/usr/bin:/bin", "HOME": str(self.work), "FAKE_CODEX_DIR": str(self.logs),
               "PS1": "$ ", "TERM": "xterm", "HISTFILE": "/dev/null", "LANG": "C.UTF-8",
               "PROMPT_COMMAND": prompt_command}
        argv = {"none": [str(self.programs / program), str(rollout), *flags],
                "script": ["bash", "-c", f"{command}; sleep 60"]}.get(shell, ["bash", "--norc", "--noprofile", "-i"])
        master, slave = os.openpty()
        if owned:
            os.chown(os.ttyname(slave), USER, -1)
        leader = os.fork()
        if leader == 0:
            try:
                os.setsid()
                fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
                if under_root and os.fork() == 0:
                    time.sleep(60)
                    os._exit(0)
                for fd in (0, 1, 2):
                    os.dup2(slave, fd)
                os.close(slave)
                os.close(master)
                os.chdir(self.work)
                os.setgroups([])
                os.setgid(USER)
                os.setuid(USER)
                os.execve(shutil.which(argv[0]) or argv[0], argv, env)
            finally:
                os._exit(127)
        os.close(slave)
        self.leaders.append(leader)
        self.masters.append(master)
        threading.Thread(target=self.drain, args=(master,), daemon=True).start()
        line = {"loop": f"while :; do {command}; done", "background": f"{command} &"}.get(shell, command)
        if shell not in ("none", "script"):
            os.write(master, line.encode() + b"\r")
        pid = self.holder(rollout)
        start = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19]
        return {"pid": pid, "start": start, "thread": thread, "rollout": rollout, "master": master}

    @staticmethod
    def drain(master: int) -> None:
        try:
            while os.read(master, 65536):
                pass
        except OSError:
            pass

    def holder(self, rollout: Path, but: int = 0) -> int:
        for _ in range(300):
            for entry in Path("/proc").iterdir():
                if not entry.name.isdigit() or int(entry.name) == but:
                    continue
                try:
                    if any(os.readlink(fd) == str(rollout) for fd in (entry / "fd").iterdir()):
                        return int(entry.name)
                except OSError:
                    continue
            time.sleep(0.05)
        raise AssertionError("the stand-in Codex did not start")

    # The service ---------------------------------------------------------------------------------------------------

    def ask(self, request: str, user: int = USER) -> str:
        """One connection handed to the service, as systemd hands it over: its answer."""
        folder = Path(tempfile.mkdtemp(dir=self.base))
        folder.chmod(0o755)
        path = folder / "socket"
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(path))
        path.chmod(0o666)
        server.listen(1)
        client = subprocess.Popen([sys.executable, "-I", "-c", CLIENT, str(path), request], stdout=subprocess.PIPE,
                                  text=True, user=user, group=user, extra_groups=[])
        connection, _ = server.accept()
        subprocess.run([sys.executable, "-I", "-S", str(HELPER)], stdin=connection.fileno(),
                       stdout=connection.fileno(), stderr=subprocess.DEVNULL, timeout=60,
                       env={"RUNTIME_DIRECTORY": str(self.state), "PATH": "/usr/bin:/bin",
                            "CODEX_SWITCH_REMOTE_QUIT": "3", "CODEX_SWITCH_REMOTE_BACK": "3"})
        connection.close()
        server.close()
        answer, _ = client.communicate(timeout=30)
        return answer.strip()

    def request(self, session: dict, *, carry: bool = False, program: str = "codex", thread: str | None = None,
                start: str | None = None) -> str:
        return (f"resume {session['pid']} {start or session['start']} {thread or session['thread']} "
                f"{'c' if carry else '-'} {base64.b64encode(program.encode()).decode()}\n")

    def keys(self, pid: int) -> bytes:
        try:
            return (self.logs / f"keys-{pid}").read_bytes()
        except FileNotFoundError:
            return b""

    def typed(self, seconds: float = 5.0) -> list[dict]:
        end = time.monotonic() + seconds
        while True:
            try:
                return [json.loads(line) for line in (self.logs / "typed").read_text().splitlines()]
            except FileNotFoundError:
                if time.monotonic() > end:
                    return []
                time.sleep(0.05)

    @staticmethod
    def alive(pid: int) -> bool:
        try:
            return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] not in ("Z", "X")
        except OSError:
            return False

    # What it does ---------------------------------------------------------------------------------------------------

    def test_it_answers_whether_it_runs(self):
        self.assertEqual(self.ask("ping\n"), "ready")

    def test_it_ends_codex_with_one_ctrl_d_and_types_its_resume_at_the_shell(self):
        session = self.session()
        self.assertEqual(self.ask(self.request(session)), "resumed")
        self.assertEqual(self.keys(session["pid"]), b"\x04", "one Ctrl+D: a second one would end the shell")
        self.assertEqual(self.typed(), [{"program": "codex", "words": ["resume", session["thread"]]}])

    def test_the_session_comes_back_as_it_ran_in_its_folder_with_the_message(self):
        session = self.session("--no-daemon", cwd=self.other)
        self.assertEqual(self.ask(self.request(session, carry=True)), "resumed")
        words = ["resume", "--no-daemon", "-C", str(self.other), session["thread"], helper().CARRY_ON]
        self.assertEqual(self.typed(), [{"program": "codex", "words": words}])

    def test_a_shell_that_finds_no_codex_gets_the_program_the_session_ran(self):
        session = self.session()
        runs = os.readlink(f"/proc/{session['pid']}/exe")
        self.assertEqual(self.ask(self.request(session, program=runs)), "resumed")
        self.assertEqual(self.typed(), [{"program": runs, "words": ["resume", session["thread"]]}])

    def test_what_was_typed_at_the_shell_meanwhile_is_emptied_first(self):
        session = self.session("--linger")
        quitting, go = self.logs / f"quitting-{session['pid']}", self.logs / f"go-{session['pid']}"

        def type_meanwhile():
            for _ in range(500):
                if quitting.exists():
                    os.write(session["master"], b"echo garbage")
                    go.touch()
                    return
                time.sleep(0.01)

        typing = threading.Thread(target=type_meanwhile)
        typing.start()
        self.assertEqual(self.ask(self.request(session)), "resumed")
        typing.join()
        self.assertTrue(go.exists(), "the test typed at the shell before it had the terminal back")
        self.assertEqual(self.typed(), [{"program": "codex", "words": ["resume", session["thread"]]}])

    def test_a_shell_that_runs_a_command_before_its_prompt_gets_the_line_once_it_waits(self):
        session = self.session(prompt_command="sleep 0.5")
        self.assertEqual(self.ask(self.request(session)), "resumed")
        self.assertEqual(self.typed(), [{"program": "codex", "words": ["resume", session["thread"]]}])

    def test_a_codex_that_does_not_end_is_left_as_it_is(self):
        session = self.session("--draft")
        self.assertEqual(self.ask(self.request(session)), "later")
        self.assertEqual(self.keys(session["pid"]), b"\x04")
        self.assertTrue(self.alive(session["pid"]))
        self.assertEqual(self.typed(seconds=1), [])

    def test_the_same_session_twice_within_20_seconds_is_refused(self):
        session = self.session("--draft")
        self.assertEqual(self.ask(self.request(session)), "later")
        self.assertEqual(self.ask(self.request(session)), "refused again")
        self.assertEqual(self.keys(session["pid"]), b"\x04")

    def test_a_codex_its_shell_starts_again_by_itself_gets_nothing_typed(self):
        session = self.session(shell="loop")
        self.assertEqual(self.ask(self.request(session)), "ended")
        again = self.holder(session["rollout"], but=session["pid"])
        time.sleep(0.5)
        self.assertEqual(self.keys(again), b"")
        self.assertEqual(self.typed(seconds=0), [])

    # What it refuses ------------------------------------------------------------------------------------------------

    def refused(self, request: str, why: str, session: dict, user: int = USER) -> None:
        self.assertEqual(self.ask(request, user=user), f"refused {why}")
        self.assertEqual(self.keys(session["pid"]), b"", "no key")
        self.assertTrue(self.alive(session["pid"]))
        self.assertEqual(self.typed(seconds=0), [])

    def test_a_session_of_another_user_is_refused(self):
        session = self.session()
        self.refused(self.request(session), "user", session, user=OTHER)

    def test_a_pid_taken_again_is_refused(self):
        session = self.session()
        self.refused(self.request(session, start="1"), "process", session)

    def test_a_thread_the_session_does_not_run_is_refused(self):
        session = self.session()
        self.refused(self.request(session, thread=str(uuid.uuid4())), "thread", session)

    def test_a_sub_agents_thread_is_refused(self):
        source = {"subagent": {"thread_spawn": {"parent_thread_id": str(uuid.uuid4()), "depth": 1}}}
        session = self.session(source=source)
        self.refused(self.request(session), "thread", session)

    def test_a_program_that_is_not_codex_is_refused(self):
        session = self.session(program="notcodex")
        self.refused(self.request(session), "codex", session)

    def test_a_program_to_type_other_than_codex_or_the_sessions_is_refused(self):
        session = self.session()
        self.refused(self.request(session, program="/usr/bin/env"), "program", session)

    def test_a_codex_that_is_its_terminals_own_program_is_refused(self):
        session = self.session(shell="none")
        self.refused(self.request(session), "shell", session)

    def test_a_codex_under_a_shell_without_job_control_is_refused(self):
        session = self.session(shell="script")
        self.refused(self.request(session), "shell", session)

    def test_a_codex_behind_its_shell_is_refused(self):
        session = self.session(shell="background")
        self.refused(self.request(session), "foreground", session)

    def test_a_terminal_of_another_user_is_refused(self):
        session = self.session(owned=False)
        self.refused(self.request(session), "terminal", session)

    def test_a_terminal_a_process_of_another_user_is_on_is_refused(self):
        session = self.session(under_root=True)
        self.refused(self.request(session), "others", session)

    def test_a_terminal_that_reads_lines_is_refused(self):
        session = self.session("--cooked")
        self.refused(self.request(session), "mode", session)

    def test_a_request_it_cannot_read_is_refused(self):
        session = self.session()
        self.refused("resume this\n", "request", session)
        self.refused(self.request(session)[:-2] + "!\n", "request", session)


if __name__ == "__main__":
    unittest.main()
