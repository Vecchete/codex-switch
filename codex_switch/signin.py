"""Signing in a new account without touching the login Codex uses.

`codex login` revokes the login it replaces, so codex-switch never runs it on Codex's own folder. A sign-in runs
in a folder of its own, a temporary CODEX_HOME that keeps its login in a file, under a pseudo-terminal, in a worker
that outlives the command that started it: `login start` writes the sign-in's state and starts the worker, which
runs `codex login --device-auth`, reads the page and the code it prints, waits until Codex ends, and keeps the
login it wrote as an account. `login state` reads the state, `login cancel` stops it. One sign-in at a time;
each ends after 15 minutes, as ChatGPT's device codes do.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import shutil
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import daemon, files, live
from .files import Refused
from .identity import describe
from .store import Store, now

FINAL = ("done", "failed", "cancelled", "expired")
SECONDS = 15 * 60
KEEP = 2 * 3600
_ID = re.compile(r"^[0-9a-f]{16}$")
LINK = re.compile(r"https://\S+/codex/device\S*")
CODE = re.compile(r"\b[A-Z0-9]{4}-[A-Z0-9]{4,6}\b")
_ESCAPES = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b[PX^_][^\x1b]*\x1b\\"
    r"|\x1b[@-Z\\-_]"
    r"|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HYPERLINK = re.compile(r"\x1b\]8;[^;\x07\x1b]*;(https://[^\x07\x1b]+)(?:\x07|\x1b\\)")
_LONG = re.compile(r"[A-Za-z0-9_\-#+=%]{24,}")
_URL = re.compile(r"https?://\S+")
#: config.toml lines a sign-in takes from Codex's own, since they decide where and how it signs in.
_CARRIED = ("chatgpt_base_url", "forced_chatgpt_workspace_id", "forced_login_method")


def clean(raw: str) -> str:
    raw = _HYPERLINK.sub(lambda found: f" {found.group(1)} ", raw)
    return _ESCAPES.sub("", raw.replace("\r\n", "\n")).replace("\r", "\n")


def masked(line: str) -> str:
    line = _URL.sub(lambda found: found.group(0).split("?", 1)[0] + ("?…" if "?" in found.group(0) else ""), line)
    return _LONG.sub("…", line)


class Console:
    """Codex under a pseudo-terminal of its own, 2000 columns wide so that no link wraps."""

    LIMIT = 1 << 20

    def __init__(self, argv: list[str], env: dict[str, str], cwd: str) -> None:
        master, slave = os.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 2000, 0, 0))
        env = {**env, "TERM": "xterm-256color", "COLUMNS": "2000", "LINES": "50"}

        def controlling() -> None:
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        try:
            self.proc = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, env=env, cwd=cwd,
                                         preexec_fn=controlling, close_fds=True)
        finally:
            os.close(slave)
        self._master = master
        self._raw = bytearray()
        self._eof = False
        self._cv = threading.Condition()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        while True:
            try:
                chunk = os.read(self._master, 65536)
            except OSError:
                chunk = b""
            with self._cv:
                if chunk and len(self._raw) < self.LIMIT:
                    self._raw += chunk
                if not chunk:
                    self._eof = True
                self._cv.notify_all()
            if not chunk:
                return

    def text(self) -> str:
        with self._cv:
            return clean(bytes(self._raw).decode("utf-8", "replace"))

    def wait(self, test: Callable[[str], Any], seconds: float, stop: Callable[[], bool]) -> Any:
        end = time.monotonic() + max(0.0, seconds)
        with self._cv:
            while True:
                value = test(clean(bytes(self._raw).decode("utf-8", "replace")))
                if value:
                    return value
                if self._eof or stop():
                    return None
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self._cv.wait(min(left, 0.5))

    def exited(self) -> bool:
        return self._eof or self.proc.poll() is not None

    def exit_code(self, seconds: float = 10) -> int | None:
        try:
            return self.proc.wait(seconds)
        except subprocess.TimeoutExpired:
            return None

    def detail(self, count: int = 4) -> list[str]:
        lines = [masked(line.strip())[:200] for line in self.text().split("\n") if re.search(r"[A-Za-z0-9]", line)]
        return lines[-count:]

    def close(self) -> None:
        if self.proc.poll() is None:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(self.proc.pid, sig)
                except OSError:
                    pass
                try:
                    self.proc.wait(5)
                    break
                except subprocess.TimeoutExpired:
                    continue
        try:
            os.close(self._master)
        except OSError:
            pass


# The state of a sign-in --------------------------------------------------------------------------------------


def _folder(store: Store, flow_id: str) -> Path:
    if not _ID.match(flow_id or ""):
        raise Refused("not-found", f"No sign-in {flow_id}.")
    return store.root / ".flows" / flow_id


def _alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as handle:
            return handle.read().rsplit(")", 1)[-1].split()[0] != "Z"
    except OSError:
        return True


def public(state: dict[str, Any]) -> dict[str, Any]:
    view = {key: state.get(key) for key in ("id", "method", "state", "url", "code", "expires_at", "words", "account")}
    if state.get("detail"):
        view["detail"] = state["detail"]
    return view


def read(store: Store, flow_id: str) -> dict[str, Any]:
    folder = _folder(store, flow_id)
    state = files.read_json(folder / "state.json")
    if not isinstance(state, dict):
        raise Refused("not-found", f"No sign-in {flow_id}.")
    if state.get("state") not in FINAL:
        if now() > float(state.get("expires_at") or 0) + 30:
            _stop(state)
            state.update(state="expired", words="The sign-in took too long. Start it again.", url=None, code=None)
            files.write_json(folder / "state.json", state)
        elif now() - float(state.get("started") or 0) > 15 and not _alive(state.get("pid")):
            state.update(state="failed", words="The sign-in stopped before it ended. Start it again.", url=None,
                         code=None)
            files.write_json(folder / "state.json", state)
    return state


def under_way(store: Store) -> list[dict[str, Any]]:
    found = []
    folder = store.root / ".flows"
    if folder.is_dir():
        for entry in sorted(folder.iterdir()):
            if _ID.match(entry.name):
                try:
                    state = read(store, entry.name)
                except Refused:
                    continue
                if state.get("state") not in FINAL:
                    found.append(state)
    return found


def _sweep(store: Store) -> None:
    folder = store.root / ".flows"
    if not folder.is_dir():
        return
    for entry in folder.iterdir():
        try:
            if _ID.match(entry.name) and now() - entry.stat().st_mtime > KEEP:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def _stop(state: dict[str, Any]) -> None:
    pid = state.get("pid")
    if _alive(pid):
        try:
            os.killpg(int(pid), signal.SIGTERM)
        except OSError:
            pass


def start(store: Store, *, method: str, name: str | None, group: str | None, switch: bool,
          renew: dict[str, Any] | None, entry: str) -> dict[str, Any]:
    """Starts a sign-in; called with the store's lock held."""
    if method != "chatgpt":
        raise Refused("not-found", f"No sign-in method {method}: chatgpt is the one.")
    if daemon.codex() is None:
        raise Refused("not-installed", "Codex is not installed here.")
    live.check_storage()
    if under_way(store):
        raise Refused("in-progress", "A sign-in is under way already: end it or cancel it first.")
    if name is not None:
        store.check_name(name)
    _sweep(store)
    flow_id = secrets.token_hex(8)
    folder = store.root / ".flows" / flow_id
    files.ensure_dir(folder.parent)
    files.ensure_dir(folder)
    started = now()
    state = {"id": flow_id, "method": method, "state": "starting", "url": None, "code": None,
             "expires_at": started + SECONDS, "words": "Starting the sign-in.", "account": None, "detail": [],
             "started": started, "pid": None, "name": name, "group": group or store.state()["active_group"],
             "switch": switch, "renew": renew["id"] if renew else None}
    files.write_json(folder / "state.json", state)
    env = {key: value for key, value in os.environ.items()}
    env["CODEX_SWITCH_HOME"] = str(store.root)
    with open(folder / "log", "ab") as log:
        os.chmod(folder / "log", 0o600)
        process = subprocess.Popen([sys.executable, "-I", entry, "login", "run", flow_id], stdin=subprocess.DEVNULL,
                                   stdout=log, stderr=log, env=env, cwd="/", start_new_session=True)
    state["pid"] = process.pid
    files.write_json(folder / "state.json", state)
    return state


def cancel(store: Store, flow_id: str) -> tuple[dict[str, Any], bool]:
    folder = _folder(store, flow_id)
    state = read(store, flow_id)
    (folder / "cancel").touch(mode=0o600)
    if state.get("state") in FINAL:
        return state, False
    _stop(state)
    state.update(state="cancelled", words="Cancelled.", url=None, code=None)
    files.write_json(folder / "state.json", state)
    return state, True


# The worker ----------------------------------------------------------------------------------------------------


class Flow:
    def __init__(self, store: Store, flow_id: str) -> None:
        self.store = store
        self.folder = _folder(store, flow_id)
        found = files.read_json(self.folder / "state.json")
        if not isinstance(found, dict):
            raise Refused("not-found", f"No sign-in {flow_id}.")
        self.state = found

    def set(self, **changes: Any) -> None:
        current = files.read_json(self.folder / "state.json")
        if isinstance(current, dict) and current.get("state") in FINAL:
            self.state = current
            return
        self.state.update(changes)
        self.state["pid"] = os.getpid()
        files.write_json(self.folder / "state.json", self.state)

    def end(self, state: str, words: str, **changes: Any) -> None:
        self.set(state=state, words=words, url=None, code=None, **changes)

    def stopped(self) -> bool:
        if (self.folder / "cancel").exists() or now() > float(self.state.get("expires_at") or 0):
            return True
        current = files.read_json(self.folder / "state.json")
        return isinstance(current, dict) and current.get("state") in FINAL


def _scratch_config(home: Path) -> None:
    """A config.toml that keeps the sign-in in auth.json, with the lines of Codex's own that decide where to sign
    in."""
    lines = ['cli_auth_credentials_store = "file"']
    text = live.config_text()
    for key in _CARRIED:
        value = live.top_value(text, key)
        if value is not None:
            lines.append(f"{key} = {live._toml_string(value)}")
    files.write_bytes(home / "config.toml", ("\n".join(lines) + "\n").encode("utf-8"))


def _keep(flow: Flow, auth: dict[str, Any]) -> None:
    """The login the sign-in wrote, kept as an account: a new one, or the one it renews."""
    from . import ops

    identity = describe(auth)
    if identity is None or identity.kind != "login":
        return flow.end("failed", "Codex wrote no ChatGPT sign-in.")
    with files.Lock(wait=120):
        store = flow.store
        live.sync(store)
        wanted = flow.state.get("renew")
        kept = store.find_by_key(identity.key)
        if wanted:
            try:
                account = store.get(str(wanted))
            except Refused:
                return flow.end("failed", "The account to sign in again is no longer kept.")
            if account.get("key") != identity.key:
                who = identity.email or "another ChatGPT account"
                return flow.end("failed", f"That was {who}, not {account.get('detail') or account['name']}: "
                                          "sign in with the account to renew.")
        else:
            account = kept
        if account is not None:
            account.update(auth=auth, title=identity.title, detail=identity.detail, email=identity.email,
                           plan=identity.plan, account_id=identity.account_id)
            account.pop("signed_out", None)
            store.save(account)
            state = store.state()
            if store.group(state, account["group"]).get("active") == account["id"] \
                    and state["active_group"] == account["group"]:
                live.put(store, account, model=live.SAME)
                daemon.restart_app_server()
            words = f"{account['name']} is signed in again." if wanted else \
                f"That account is kept already, as {account['name']}: its sign-in is renewed."
            return flow.end("done", words, account=account["id"])
        name = flow.state.get("name") or store.free_name(identity.email.split("@")[0] if identity.email else "chatgpt")
        account = store.add({"name": name, "group": flow.state.get("group") or store.state()["active_group"],
                             "kind": "login", "key": identity.key, "title": identity.title,
                             "detail": identity.detail, "email": identity.email, "plan": identity.plan,
                             "account_id": identity.account_id, "auth": auth, "added_at": now()})
        words = f"Signed in as {identity.email or account['name']}, kept as {account['name']}."
        if flow.state.get("switch"):
            result = ops.use(store, account["id"], by_hand=True)
            words += " " + result["message"]
        flow.end("done", words, account=account["id"])


def run(store: Store, flow_id: str) -> int:
    flow = Flow(store, flow_id)

    def stop(_signal: int, _frame: Any) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    home = flow.folder / "home"
    console: Console | None = None
    try:
        files.ensure_dir(home)
        _scratch_config(home)
        program = daemon.codex()
        if not program:
            return flow.end("failed", "Codex is not installed here.") or 0
        env = daemon.child_env(CODEX_HOME=str(home))
        for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_AUTH_JSON"):
            env.pop(key, None)
        console = Console([program, "login", "--device-auth"], env, str(home))

        def link_and_code(text: str) -> tuple[str, str] | None:
            link = LINK.search(text)
            code = CODE.search(text, link.end()) if link else None
            return (link.group(0), code.group(0)) if link and code else None

        got = console.wait(link_and_code, 60, flow.stopped)
        if not got:
            text = console.text().lower()
            if "device" in text and ("enable" in text or "not allowed" in text or "disabled" in text):
                return flow.end("failed", "ChatGPT refuses device code sign-in for this account: allow it in "
                                          "ChatGPT's security settings, then start again.",
                                detail=console.detail()) or 0
            if not flow.stopped():
                flow.end("failed", "Codex did not show a sign-in page and code.", detail=console.detail())
            return 0
        flow.set(state="device-code", url=got[0], code=got[1],
                 words="Open the page, sign in to ChatGPT and enter the code.")
        console.wait(lambda _text: None, max(0.0, float(flow.state["expires_at"]) - now()), flow.stopped)
        if not console.exited():
            if not flow.stopped() or now() > float(flow.state["expires_at"]):
                flow.end("expired", "The code expired before the sign-in ended. Start again when you are ready.")
            return 0
        flow.set(state="working", words="Keeping the sign-in.")
        auth = files.read_json(home / "auth.json")
        if console.exit_code() == 0 and isinstance(auth, dict):
            _keep(flow, auth)
        else:
            flow.end("failed", "Codex did not save a sign-in.", detail=console.detail())
    except SystemExit:
        if flow.state.get("state") not in FINAL:
            flow.end("cancelled", "Cancelled.")
    except Refused as refused:
        flow.end("failed", refused.message)
    except Exception as exc:  # noqa: BLE001 - a sign-in that breaks says so, never hangs
        flow.end("failed", f"The sign-in stopped: {exc.__class__.__name__}.")
    finally:
        if console is not None:
            console.close()
        shutil.rmtree(home, ignore_errors=True)
        if flow.state.get("state") not in FINAL:
            flow.end("failed", "The sign-in ended without a login.")
    return 0


def follow(store: Store, flow_id: str, out: Callable[[str], None]) -> dict[str, Any]:
    """For a person in a terminal: show the page and the code, then wait for the end."""
    shown = None
    try:
        while True:
            state = read(store, flow_id)
            if state.get("state") == "device-code" and shown != state.get("code"):
                out(f"Open {state['url']}\nand enter the code {state['code']}. It expires in 15 minutes.")
                shown = state.get("code")
            if state.get("state") in FINAL:
                return state
            time.sleep(1)
    except KeyboardInterrupt:
        state, _changed = cancel(store, flow_id)
        return state


def dumps(state: dict[str, Any]) -> str:
    return json.dumps(public(state))
