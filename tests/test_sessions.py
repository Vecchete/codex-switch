"""Running Codex sessions follow a switch: a thread on Codex's app server that a limit stopped goes on through the app
server's queue, and a session that runs alone comes back on the new account, in its tmux pane, or outside tmux
through the codex-switch-remote service. Each test runs codex-switch in a home of its own, with a tmux server of its
own, against stand-ins for Codex, its sessions and the service."""

from __future__ import annotations

import base64
import json
import os
import shlex
import socketserver
import subprocess
import sys
import threading
import time
import unittest
import uuid
from pathlib import Path

from support import ROOT, AppServer, Rig, chatgpt

TUI = ROOT / "tests" / "fake_tui.py"
# The words a Codex session carries on with after a switch.
CARRY_ON = ("Resume after the account change: this session's Codex account reached its usage limit, so Codex now "
            "runs on another account, and the last turn stopped before its end.\n"
            "Continue where you left off. Check what was already done before you repeat a step.")
# Typed on a shell's command line, the same words on one line.
TYPED = CARRY_ON.replace("\n", " ")
LEFT = ("1 Codex session running started on the previous account: each stops at its next sign-in renewal. "
        "Restart it, or `codex resume`.")
LIMIT = "You've hit your usage limit. Upgrade to Pro, or try again at 6:52 AM."


# Runs a program with its standard input as its controlling terminal, as a terminal starts a shell.
WITH_TERMINAL = ("import fcntl, os, sys, termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0); "
                 "os.execvp(sys.argv[1], sys.argv[1:])")


def stamp(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(epoch))


def gone(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] in ("Z", "X")
    except OSError:
        return True


class Service(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """Stands in for the codex-switch-remote service: it keeps each request, and answers ANSWER. With "resumed" it does
    what the service does, on the terminal the test gave it for the session: Ctrl+D, and once that Codex ended, Ctrl+U
    and the `codex resume` the request asks for, then Enter."""
    daemon_threads = True

    def __init__(self, path: Path, answer: str) -> None:
        self.requests: list[list[str]] = []
        self.masters: dict[int, int] = {}
        self.answer = answer
        super().__init__(str(path), ServiceRequest)


class ServiceRequest(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        words = self.rfile.readline().decode().split()
        self.server.requests.append(words)
        if self.server.answer == "resumed":
            _verb, pid, _start, thread, carry, program = words
            master = self.server.masters[int(pid)]
            os.write(master, b"\x04")
            end = time.monotonic() + 10
            while not gone(int(pid)) and time.monotonic() < end:
                time.sleep(0.05)
            time.sleep(0.5)
            line = [base64.b64decode(program).decode(), "resume", thread] + ([TYPED] if carry == "c" else [])
            os.write(master, b"\x15" + shlex.join(line).encode() + b"\r")
        self.wfile.write(self.server.answer.encode() + b"\n")


class SessionsRig(Rig):
    """Two ChatGPT accounts, ana in use; Codex's rollouts written by the test; a tmux server of the test's own."""

    def setUp(self):
        super().setUp()
        # ana in use as Codex wrote it, not through a switch, which would start a follower in the background.
        for login in (chatgpt("ana@example.com"), chatgpt("bob@example.com"), chatgpt("ana@example.com")):
            self.set_live(login)
            self.call("list")
        self.vendor.windows("access-ana-1", 10, 20)
        self.vendor.windows("access-bob-1", 10, 20)
        self.work = self.base / "work"
        self.work.mkdir()
        self.socket = self.base / "tmux.sock"

    def tearDown(self):
        # Before the test's home goes, which holds the server's socket: its panes and their sessions end with it.
        self.tmux("kill-server")
        super().tearDown()

    # Codex's rollouts ---------------------------------------------------------------------------------------------

    def rollout(self, *, turn: str = "limited", stopped: float | None = None, source: object = "cli",
                cwd: Path | None = None, home: Path | None = None, model: str | None = "gpt-5.5") -> tuple[str, Path]:
        """A rollout as Codex writes it, of one turn on *model*: stopped by the usage limit, ended well, or still
        running."""
        thread = str(uuid.uuid4())
        folder = (home or self.codex_home) / "sessions" / "2026" / "12" / "10"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"rollout-2026-12-10T12-00-00-{thread}.jsonl"
        when = stopped if stopped is not None else time.time() - 120
        where = str(cwd or self.work)
        records = [
            {"timestamp": stamp(when - 60), "type": "session_meta",
             "payload": {"id": thread, "cwd": where, "originator": "codex-tui", "cli_version": "0.175.0",
                         "source": source, "model_provider": "openai"}},
            {"timestamp": stamp(when - 60), "type": "turn_context",
             "payload": {"cwd": where, **({"model": model} if model else {})}},
            {"timestamp": stamp(when - 59), "type": "event_msg",
             "payload": {"type": "task_started", "turn_id": "turn-1", "started_at": int(when - 59)}},
        ]
        if turn != "running":
            records.append(self._complete(when, limited=turn == "limited"))
        path.write_text("".join(json.dumps(record) + "\n" for record in records))
        os.utime(path, (when, when))
        return thread, path

    @staticmethod
    def _complete(when: float, *, limited: bool) -> dict:
        payload = {"type": "task_complete", "turn_id": "turn-1", "completed_at": int(when),
                   "last_agent_message": None if limited else "Done.",
                   "error": {"message": LIMIT, "codex_error_info": "usage_limit_exceeded"} if limited else None}
        return {"timestamp": stamp(when), "type": "event_msg", "payload": payload}

    def finish(self, path: Path) -> None:
        """The turn under way ends well, a minute ago."""
        when = time.time() - 60
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(self._complete(when, limited=False)) + "\n")
        os.utime(path, (when, when))

    def go_on(self, path: Path) -> None:
        """The person sends a message to the thread: a new turn starts."""
        record = {"timestamp": stamp(time.time()), "type": "event_msg",
                  "payload": {"type": "task_started", "turn_id": "turn-2", "started_at": int(time.time())}}
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")

    def followed(self) -> bool:
        """True once the follower a switch by hand started in the background is done."""
        try:
            return "followed the switch" in (self.store / ".sessions.log").read_text()
        except FileNotFoundError:
            return False

    def on_app_server(self, path: Path) -> AppServer:
        """Codex's app server runs, on ana, and holds the rollout of the thread it runs, as it does."""
        (self.fake / "daemon").touch()
        (self.fake / "server-account").write_text(json.dumps({"type": "chatgpt", "email": "ana@example.com",
                                                              "account_id": "acct-ana"}))
        server = AppServer(self.fake)
        self.addCleanup(server.close)
        held = open(path, "a", encoding="utf-8")
        self.addCleanup(held.close)
        return server

    # Switching -----------------------------------------------------------------------------------------------------

    def switch(self) -> dict:
        """Rotation moves Codex from ana, out of room, to bob."""
        self.call("auto", "on")
        self.vendor.windows("access-ana-1", 100, 40)
        answer = self.call("watch", env=self.later())
        self.assertTrue(answer["changed"], answer)
        return answer

    def queued(self, thread: str) -> list[str]:
        return ["queue", "--thread", thread, "--message", CARRY_ON]

    # Sessions --------------------------------------------------------------------------------------------------------

    def tmux(self, *arguments: str) -> str:
        done = subprocess.run(["tmux", "-S", str(self.socket), *arguments], capture_output=True, text=True,
                              timeout=10, env=self.env)
        return done.stdout

    def pane(self, *command: str) -> str:
        """A pane of the test's tmux server, in the work folder, running *command*, an interactive bash by default."""
        shown = self.tmux("new-session", "-d", "-x", "160", "-y", "40", "-P", "-F", "#{pane_id}", "-c",
                          str(self.work), *(command or ("bash", "--norc", "--noprofile", "-i")))
        self.assertTrue(shown.startswith("%"), shown)
        return shown.strip()

    def holder(self, path: Path) -> int | None:
        """The pid of the `codex` process that holds *path* open."""
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                if (entry / "cmdline").read_bytes().split(b"\0")[0] != b"codex":
                    continue
                if any(os.readlink(fd) == str(path) for fd in (entry / "fd").iterdir()):
                    return int(entry.name)
            except OSError:
                continue
        return None

    def tui_in(self, pane: str, path: Path, *extra: str) -> int:
        """A Codex session that runs alone, started in *pane*'s shell, its pid."""
        line = f"bash -c 'exec -a codex {sys.executable} -I {TUI} {path} {' '.join(extra)}'"
        self.tmux("send-keys", "-t", pane, "-l", line)
        self.tmux("send-keys", "-t", pane, "Enter")
        return self.wait_for(lambda: self.holder(path))

    def tui_as_pane(self, path: Path) -> tuple[str, int]:
        """A Codex session that runs alone as its pane's own program."""
        pane = self.pane("bash", "-c", f"exec -a codex {sys.executable} -I {TUI} {path}")
        return pane, self.wait_for(lambda: self.holder(path))

    def service(self, answer: str = "resumed") -> Service:
        """The codex-switch-remote service, where codex-switch looks for it in the test."""
        service = Service(Path(self.env["CODEX_SWITCH_REMOTE_SOCKET"]), answer)
        threading.Thread(target=service.serve_forever, daemon=True).start()
        self.addCleanup(service.server_close)
        self.addCleanup(service.shutdown)
        return service

    def tui_at_shell(self, path: Path, *extra: str, before: str = "") -> tuple[int, int]:
        """A Codex session that runs alone outside tmux, as the job in front of an interactive bash, whose terminal is
        the test's: its pid, and the terminal's side the test types on. BEFORE goes before the command, as PATH=..."""
        master, slave = os.openpty()
        shell = subprocess.Popen([sys.executable, "-I", "-c", WITH_TERMINAL, "bash", "--norc", "--noprofile", "-i"],
                                 stdin=slave, stdout=slave, stderr=slave, cwd=self.work, start_new_session=True,
                                 env={**self.env, "PS1": "$ ", "TERM": "xterm", "HISTFILE": "/dev/null"})
        os.close(slave)

        def drain() -> None:
            try:
                while os.read(master, 65536):
                    pass
            except OSError:
                pass

        threading.Thread(target=drain, daemon=True).start()
        self.addCleanup(os.close, master)
        self.addCleanup(shell.wait)
        self.addCleanup(self.end_session, shell.pid)
        line = f"{before}bash -c 'exec -a codex {sys.executable} -I {TUI} {path} {' '.join(extra)}'"
        os.write(master, line.encode() + b"\r")
        return self.wait_for(lambda: self.holder(path)), master

    @staticmethod
    def end_session(leader: int) -> None:
        """Ends every process of the terminal session *leader* leads."""
        for entry in Path("/proc").iterdir():
            try:
                if entry.name.isdigit() and int((entry / "stat").read_text().rpartition(")")[2].split()[3]) == leader:
                    os.kill(int(entry.name), 9)
            except (OSError, ValueError, IndexError):
                continue

    def tui_outside(self, path: Path) -> int:
        """A Codex session that runs alone in a terminal that is not tmux, and has no shell there to come back to."""
        master, slave = os.openpty()
        session = subprocess.Popen(["codex", "-I", str(TUI), str(path)], executable=sys.executable, stdin=slave,
                                   stdout=slave, stderr=slave, env=self.env, start_new_session=True)
        os.close(slave)
        self.addCleanup(os.close, master)
        self.addCleanup(session.wait)
        self.addCleanup(session.kill)
        return self.wait_for(lambda: self.holder(path))

    def keys(self, pid: int) -> bytes:
        try:
            return (self.fake / f"keys-{pid}").read_bytes()
        except FileNotFoundError:
            return b""


class Would(SessionsRig):
    """A dry run says of each session the model it runs, which it keeps through the switch, and whether the account the
    switch goes to serves that model through the provider the session keeps, or it stops at its next request."""

    def catalog(self, *slugs: str) -> None:
        (self.codex_home / "models_cache.json").write_text(json.dumps({"models": [
            {"slug": slug, "priority": index + 1, "visibility": "list"} for index, slug in enumerate(slugs)]}))

    def session(self, thread: str, *args: str) -> dict:
        return next(entry for entry in self.call(*args, "--dry-run")["would"]["sessions"] if entry["name"] == thread)

    def test_a_session_keeps_its_own_model_where_the_account_serves_it_and_stops_where_not(self):
        self.catalog("gpt-6.2-sol", "gpt-5.5")
        thread, path = self.rollout(turn="done")
        self.on_app_server(path)
        found = self.session(thread, "use", "bob")
        self.assertEqual((found["reached"], found["from"], found["to"], found["stops"]), (True, "gpt-5.5", None, False))
        self.catalog("gpt-6.2-sol")
        found = self.session(thread, "use", "bob")
        self.assertEqual((found["from"], found["to"], found["stops"]), ("gpt-5.5", None, True))
        self.assertFalse(self.session(thread, "auto", "on")["stops"], "where Codex stays, it goes on")

    def test_a_session_stops_on_a_key_of_another_provider_though_the_key_lists_its_model(self):
        config = self.codex_home / "config.toml"
        config.write_text(f'[model_providers.llm]\nname = "LLM gateway"\nbase_url = "{self.vendor.url}/v1"\n')
        self.call("add", "--method", "gateway-key", "--name", "team1", "--field", f"base_url={self.vendor.url}/v1",
                  "--field", "provider=llm", stdin="team-1-key-0000000\n")
        self.call("set", "team1", "--field", 'models=["gpt-5.5"]')
        thread, path = self.rollout(turn="done")
        self.on_app_server(path)
        found = self.session(thread, "use", "team1")
        self.assertEqual((found["from"], found["stops"]), ("gpt-5.5", True), "the thread keeps the provider openai")

    def test_a_session_whose_model_nothing_tells_goes_on(self):
        self.catalog("gpt-6.2-sol")
        thread, path = self.rollout(turn="done", model=None)
        self.on_app_server(path)
        found = self.session(thread, "use", "bob")
        self.assertEqual((found["from"], found["to"], found["stops"]), (None, None, False))


class Note(SessionsRig):
    def test_a_session_on_the_app_server_follows_by_itself_and_is_no_note(self):
        session = subprocess.Popen(["codex", "60"], executable="/bin/sleep")
        self.addCleanup(session.wait)
        self.addCleanup(session.kill)
        answer = self.call("use", "bob")
        self.assertNotIn(LEFT, answer["notes"])

    def test_a_session_alone_outside_tmux_is_the_note(self):
        _, path = self.rollout()
        self.tui_outside(path)
        answer = self.call("use", "bob")
        self.assertIn(LEFT, answer["notes"])


class CarryOn(SessionsRig):
    def test_a_thread_a_limit_stopped_goes_on_once_after_the_restart(self):
        thread, path = self.rollout()
        self.on_app_server(path)
        self.switch()
        calls = self.calls()
        self.assertIn(self.queued(thread), calls)
        self.assertLess(calls.index(["app-server", "daemon", "restart"]), calls.index(self.queued(thread)),
                        "the message goes once the app server took the new account")
        self.call("watch", env=self.later(80))
        self.assertEqual(self.calls().count(self.queued(thread)), 1)

    def test_a_thread_that_ended_well_gets_no_message(self):
        self.on_app_server(self.rollout(turn="done")[1])
        self.switch()
        self.assertNotIn("queue", [call[0] for call in self.calls()])

    def test_a_limit_met_after_the_switch_gets_no_message(self):
        self.on_app_server(self.rollout(stopped=time.time() + 600)[1])
        self.switch()
        self.assertNotIn("queue", [call[0] for call in self.calls()])

    def test_a_sub_agent_gets_no_message_of_its_own(self):
        source = {"subagent": {"thread_spawn": {"parent_thread_id": str(uuid.uuid4()), "depth": 1}}}
        self.on_app_server(self.rollout(source=source)[1])
        self.switch()
        self.assertNotIn("queue", [call[0] for call in self.calls()])

    def test_after_a_switch_by_hand_the_thread_goes_on_too(self):
        thread, path = self.rollout()
        self.on_app_server(path)
        self.call("use", "bob")
        self.wait_for(lambda: self.queued(thread) in self.calls())
        calls = self.calls()
        self.assertLess(calls.index(["app-server", "daemon", "restart"]), calls.index(self.queued(thread)))

    def test_a_thread_the_person_took_on_meanwhile_gets_no_message(self):
        thread, path = self.rollout()
        self.on_app_server(path)
        self.call("use", "bob", env={"FAKE_CODEX_RESTART_SECONDS": "2"})
        self.go_on(path)
        self.wait_for(self.followed)
        self.assertNotIn(self.queued(thread), self.calls())


class Restart(SessionsRig):
    def test_a_session_alone_in_tmux_comes_back_with_its_conversation(self):
        thread, path = self.rollout()
        pid = self.tui_in(self.pane(), path)
        answer = self.switch()
        self.wait_for(lambda: ["resume", thread, TYPED] in self.calls())
        self.assertEqual(self.keys(pid), b"\x04", "one Ctrl+D: a second one would end the shell")
        self.assertNotIn(LEFT, answer["notes"])

    def test_a_codex_that_asks_twice_gets_the_second_ctrl_d(self):
        thread, path = self.rollout()
        pid = self.tui_in(self.pane(), path, "--double")
        self.switch()
        self.wait_for(lambda: ["resume", thread, TYPED] in self.calls())
        self.assertEqual(self.keys(pid), b"\x04\x04")

    def test_a_session_of_another_folder_comes_back_in_its_folder(self):
        other = self.base / "elsewhere"
        other.mkdir()
        thread, path = self.rollout(cwd=other, turn="done")
        self.tui_in(self.pane(), path)
        self.switch()
        self.wait_for(lambda: ["resume", "-C", str(other), thread] in self.calls())

    def test_a_session_in_a_turn_waits_until_the_turn_ends(self):
        thread, path = self.rollout(turn="running")
        pid = self.tui_in(self.pane(), path)
        answer = self.switch()
        self.assertNotIn(LEFT, answer["notes"], "codex-switch brings it back later: nothing for the person to do")
        self.assertEqual(self.keys(pid), b"")
        self.finish(path)
        self.call("watch", env=self.later(80))
        self.wait_for(lambda: ["resume", thread] in self.calls())

    def test_a_draft_is_never_touched(self):
        _, path = self.rollout()
        pid = self.tui_in(self.pane(), path, "--draft")
        answer = self.switch()
        time.sleep(1)
        self.assertEqual(self.keys(pid), b"")
        self.assertTrue(Path(f"/proc/{pid}").exists())
        self.assertNotIn(LEFT, answer["notes"])

    def test_a_pane_scrolled_back_is_left_as_it_is(self):
        _, path = self.rollout()
        pane = self.pane()
        pid = self.tui_in(pane, path)
        self.tmux("copy-mode", "-t", pane)
        answer = self.switch()
        self.assertEqual(self.keys(pid), b"")
        self.assertNotIn(LEFT, answer["notes"])
        self.tmux("send-keys", "-t", pane, "-X", "cancel")
        self.call("watch", env=self.later(80))
        self.wait_for(lambda: self.keys(pid) == b"\x04")

    def test_a_session_started_after_the_switch_is_left_alone(self):
        self.call("use", "bob")
        time.sleep(1.5)
        _, path = self.rollout()
        pid = self.tui_in(self.pane(), path)
        self.call("watch")
        time.sleep(1)
        self.assertEqual(self.keys(pid), b"")

    def test_a_session_of_another_codex_home_is_left_alone(self):
        other = self.base / "other-codex-home"
        _, path = self.rollout(home=other)
        pid = self.tui_in(self.pane(), path)
        answer = self.switch()
        time.sleep(1)
        self.assertEqual(self.keys(pid), b"")
        self.assertNotIn(LEFT, answer["notes"], "it runs on another login, which the switch did not change")

    def test_codex_as_its_panes_own_program_comes_back_in_the_pane(self):
        thread, path = self.rollout()
        _, pid = self.tui_as_pane(path)
        self.switch()
        self.wait_for(lambda: ["resume", thread, TYPED] in self.calls())
        self.assertEqual(self.keys(pid), b"\x04")

    def test_what_was_typed_at_the_shell_meanwhile_is_emptied_first(self):
        thread, path = self.rollout()
        pane = self.pane()
        pid = self.tui_in(pane, path, "--linger")
        quitting, go = self.fake / f"quitting-{pid}", self.fake / f"go-{pid}"

        def type_meanwhile() -> None:
            for _ in range(2000):
                if quitting.exists():
                    self.tmux("send-keys", "-t", pane, "-l", "echo garbage")
                    go.touch()
                    return
                time.sleep(0.01)

        typing = threading.Thread(target=type_meanwhile)
        typing.start()
        self.switch()
        typing.join()
        self.assertTrue(go.exists(), "the test typed at the shell before it had the pane back")
        self.wait_for(lambda: ["resume", thread, TYPED] in self.calls())


class Outside(SessionsRig):
    """A session that runs alone outside tmux, under its shell, with the codex-switch-remote service."""

    def test_it_comes_back_through_the_service(self):
        service = self.service()
        thread, path = self.rollout()
        pid, master = self.tui_at_shell(path)
        service.masters[pid] = master
        start = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19]
        answer = self.switch()
        self.assertNotIn(LEFT, answer["notes"])
        self.wait_for(lambda: ["resume", thread, TYPED] in self.calls())
        self.assertEqual(self.keys(pid), b"\x04")
        self.assertEqual(service.requests[0][:5], ["resume", str(pid), start, thread, "c"])
        self.assertEqual(base64.b64decode(service.requests[0][5]).decode(), "codex")

    def test_after_a_switch_by_hand_it_comes_back_too_and_is_no_note(self):
        service = self.service()
        thread, path = self.rollout()
        pid, master = self.tui_at_shell(path)
        service.masters[pid] = master
        answer = self.call("use", "bob")
        self.assertNotIn(LEFT, answer["notes"])
        self.wait_for(lambda: ["resume", thread, TYPED] in self.calls())
        self.wait_for(self.followed)

    def test_a_ctrl_d_it_did_not_end_on_is_not_pressed_again_until_its_thread_moves(self):
        service = self.service("later")
        _, path = self.rollout()
        self.tui_at_shell(path)
        self.switch()
        self.assertEqual(len(service.requests), 1)
        self.call("watch", env=self.later(80))
        self.assertEqual(len(service.requests), 1, "blind to the screen: the Ctrl+D fell on a draft")
        self.go_on(path)
        self.finish(path)
        self.call("watch", env=self.later(80))
        self.assertEqual(len(service.requests), 2)
        self.assertEqual(service.requests[1][4], "-", "the last turn ended well: no message")

    def test_a_session_in_a_turn_waits_until_the_turn_ends(self):
        service = self.service("later")
        _, path = self.rollout(turn="running")
        self.tui_at_shell(path)
        answer = self.switch()
        self.assertNotIn(LEFT, answer["notes"])
        self.assertEqual(service.requests, [])
        self.finish(path)
        self.call("watch", env=self.later(80))
        self.assertEqual(len(service.requests), 1)

    def test_a_session_the_service_refuses_is_the_note_and_is_asked_again_once_its_thread_moves(self):
        service = self.service("refused others")
        _, path = self.rollout()
        self.tui_at_shell(path)
        answer = self.switch()
        self.assertEqual(len(service.requests), 1)
        self.assertIn(LEFT, answer["notes"])
        self.call("watch", env=self.later(80))
        self.assertEqual(len(service.requests), 1)
        self.go_on(path)
        self.finish(path)
        self.call("watch", env=self.later(80))
        self.assertEqual(len(service.requests), 2)

    def test_a_session_with_no_shell_to_come_back_to_is_the_note(self):
        service = self.service()
        _, path = self.rollout()
        self.tui_outside(path)
        answer = self.switch()
        self.assertIn(LEFT, answer["notes"])
        self.assertEqual(service.requests, [])

    def test_a_shell_that_finds_no_codex_gets_the_program_the_session_runs(self):
        service = self.service("later")
        _, path = self.rollout()
        pid, _ = self.tui_at_shell(path, before="PATH=/usr/bin:/bin ")
        self.switch()
        self.assertEqual(base64.b64decode(service.requests[0][5]).decode(), os.readlink(f"/proc/{pid}/exe"))


if __name__ == "__main__":
    unittest.main()
