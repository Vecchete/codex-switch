"""What the tests share: a throwaway home with a stand-in Codex, a stand-in for the vendor's servers, and the
switch run as a person or a program runs it. Nothing here reads or writes the machine's own Codex or store."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import http.server
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SWITCH = Path(os.environ.get("CODEX_SWITCH_UNDER_TEST") or ROOT / "bin" / "codex-switch")


def jwt(claims: dict[str, Any]) -> str:
    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


def chatgpt(email: str, *, plan: str = "pro", expires_in: float = 3600, generation: int = 1,
            account: str | None = None, last_refresh: str = "2026-12-09T00:00:00Z") -> dict[str, Any]:
    """A ChatGPT login as Codex keeps it in auth.json, its tokens made up."""
    user = email.split("@")[0]
    account = account or f"acct-{user}"
    claims = {"email": email, "exp": int(time.time() + expires_in),
              "https://api.openai.com/auth": {"chatgpt_account_id": account, "chatgpt_user_id": f"user-{user}",
                                              "chatgpt_plan_type": plan}}
    access = jwt({"exp": int(time.time() + expires_in), "tok": f"access-{user}-{generation}"})
    return {"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
            "tokens": {"id_token": jwt(claims), "access_token": access,
                       "refresh_token": f"refresh-{user}-{generation}", "account_id": account},
            "last_refresh": last_refresh}


def api_key(key: str) -> dict[str, Any]:
    return {"auth_mode": "apikey", "OPENAI_API_KEY": key}


def who(token: str) -> str:
    """The name a made-up access token carries, or the token itself."""
    if token.count(".") == 2:
        body = token.split(".")[1]
        try:
            return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))).get("tok") or token
        except ValueError:
            return token
    return token


class Vendor:
    """The vendor's servers as the tests set them: usage per access token, token renewals per refresh token,
    keys the API refuses, and gateway budgets per key. Every request is recorded."""

    def __init__(self) -> None:
        self.usage: dict[str, Any] = {}
        self.usage_status: dict[str, int] = {}
        self.renewals: dict[str, dict[str, Any]] = {}
        self.bad_keys: set[str] = set()
        self.budgets: dict[str, Any] = {}
        self.requests: list[tuple[str, str, str]] = []
        vendor = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                pass

            def _answer(self, status: int, body: Any) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                token = who((self.headers.get("Authorization") or "").removeprefix("Bearer "))
                vendor.requests.append(("GET", self.path, token))
                if self.path.endswith("/wham/usage"):
                    status = vendor.usage_status.get(token, 200 if token in vendor.usage else 401)
                    return self._answer(status, vendor.usage.get(token, {"error": "unknown token"}))
                if self.path.endswith("/models"):
                    return self._answer(401 if token in vendor.bad_keys else 200, {"data": []})
                if self.path.endswith("/key/info"):
                    if token in vendor.bad_keys:
                        return self._answer(401, {"error": "invalid key"})
                    if token in vendor.budgets:
                        return self._answer(200, {"info": vendor.budgets[token]})
                    return self._answer(404, {"error": "not here"})
                self._answer(404, {})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                vendor.requests.append(("POST", self.path, body.get("refresh_token", "")))
                answer = vendor.renewals.get(body.get("refresh_token", ""))
                if self.path.endswith("/oauth/token") and answer is not None:
                    return self._answer(200, answer)
                self._answer(401, {"error": {"code": "refresh_token_invalidated"}})

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def windows(self, token: str, five_hour: float, week: float, *, reset_in: float = 3600) -> None:
        now = time.time()
        self.usage[token] = {"rate_limit": {
            "primary_window": {"used_percent": five_hour, "limit_window_seconds": 18000, "reset_at": now + reset_in},
            "secondary_window": {"used_percent": week, "limit_window_seconds": 604800,
                                 "reset_at": now + 5 * reset_in}}}


class AppServer:
    """A stand-in for Codex's background app server where fake_codex.py says it listens: JSON-RPC over a WebSocket
    on a Unix socket, account/read answering the account written in `server-account`. It pings before its first
    answer, sends a notification before each, and splits each answer in two frames, as a real server may."""

    def __init__(self, state: Path) -> None:
        self.state = state
        self.path = state / "app-server.sock"
        self.methods: list[str] = []
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(self.path))
        self.listener.listen(8)
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self) -> None:
        self.listener.close()
        self.path.unlink(missing_ok=True)

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _account(self) -> dict[str, Any]:
        try:
            held = json.loads((self.state / "server-account").read_text())
        except (OSError, ValueError):
            return {"account": None, "requiresOpenaiAuth": True, "userId": None, "workspaceRouting": None}
        if held.get("type") != "chatgpt":
            return {"account": {"type": held.get("type")}, "requiresOpenaiAuth": True, "userId": None,
                    "workspaceRouting": None}
        return {"account": {"type": "chatgpt", "email": held["email"], "planType": "plus"},
                "requiresOpenaiAuth": True, "userId": f"user-{held['email'].split('@')[0]}",
                "workspaceRouting": {"chatgptAccountId": held.get("account_id")}}

    def _one(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(10)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                data += chunk
            head, data = data.split(b"\r\n\r\n", 1)
            key = next(line.split(b":", 1)[1].strip() for line in head.split(b"\r\n")
                       if line.lower().startswith(b"sec-websocket-key:"))
            accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                         b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n")
            pinged = False
            while True:
                while len(data) < 2:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    data += chunk
                size, offset = data[1] & 0x7F, 2
                if size == 126:
                    size, offset = struct.unpack("!H", data[2:4])[0], 4
                while len(data) < offset + 4 + size:
                    data += conn.recv(65536)
                mask, payload = data[offset:offset + 4], data[offset + 4:offset + 4 + size]
                opcode, data = data[0] & 0x0F, data[offset + 4 + size:]
                if opcode == 0x8:
                    return
                if opcode != 0x1:
                    continue
                message = json.loads(bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload)))
                self.methods.append(message.get("method"))
                if "id" not in message:
                    continue
                if not pinged:
                    conn.sendall(b"\x89\x02hi")
                    pinged = True
                result = ({"userAgent": "codex/0.174.0"} if message["method"] == "initialize" else
                          self._account() if message["method"] == "account/read" else {})
                note = json.dumps({"method": "account/updated", "params": {}}).encode()
                answer = json.dumps({"id": message["id"], "result": result}).encode()
                half = len(answer) // 2
                for first, chunk in ((0x81, note), (0x01, answer[:half]), (0x80, answer[half:])):
                    size_bytes = (bytes([len(chunk)]) if len(chunk) < 126 else
                                  bytes([126]) + struct.pack("!H", len(chunk)))
                    conn.sendall(bytes([first]) + size_bytes + chunk)


class Rig(unittest.TestCase):
    """A test with its own home: HOME, CODEX_HOME, the store, a stand-in codex on PATH and a stand-in vendor."""

    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="codex-switch-test-"))
        self.home = self.base / "home"
        self.codex_home = self.home / ".codex"
        self.codex_home.mkdir(parents=True)
        self.store = self.home / ".codex-accounts"
        self.fake = self.base / "fake"
        self.fake.mkdir()
        bindir = self.base / "bin"
        bindir.mkdir()
        wrapper = bindir / "codex"
        wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {ROOT / 'tests' / 'fake_codex.py'} \"$@\"\n")
        wrapper.chmod(0o755)
        self.vendor = Vendor()
        # CODEX_SWITCH_REMOTE_SOCKET: no service of root but the one a test starts there.
        self.env = {"HOME": str(self.home), "PATH": f"{bindir}:/usr/bin:/bin", "LANG": "C.UTF-8",
                    "FAKE_CODEX_DIR": str(self.fake), "CODEX_SWITCH_NO_TIMERS": "1", "FAKE_CODEX_WAIT": "30",
                    "CODEX_SWITCH_REMOTE_SOCKET": str(self.base / "remote.sock"),
                    "CODEX_SWITCH_CHATGPT_URL": f"{self.vendor.url}/backend-api",
                    "CODEX_REFRESH_TOKEN_URL_OVERRIDE": f"{self.vendor.url}/oauth/token",
                    "CODEX_SWITCH_OPENAI_URL": f"{self.vendor.url}/v1"}

    def tearDown(self) -> None:
        self.vendor.close()
        for line in self._flows():
            try:
                os.killpg(int(line), 15)
            except (OSError, ValueError):
                pass
        shutil.rmtree(self.base, ignore_errors=True)

    def _flows(self) -> list[str]:
        found = []
        for state in (self.store / ".flows").glob("*/state.json") if (self.store / ".flows").is_dir() else []:
            try:
                pid = json.loads(state.read_text()).get("pid")
            except (OSError, ValueError):
                continue
            if pid:
                found.append(str(pid))
        return found

    # Running the switch ----------------------------------------------------------------------------------------

    def run_switch(self, *args: str, stdin: str | None = None, env: dict[str, str] | None = None,
                   timeout: float = 60) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-I", str(SWITCH), *args], input=stdin if stdin is not None else "",
                              capture_output=True, text=True, timeout=timeout, env={**self.env, **(env or {})},
                              cwd=str(self.base))

    def call(self, *args: str, stdin: str | None = None, status: int = 0,
             env: dict[str, str] | None = None) -> dict[str, Any]:
        """The switch run as a program runs it: one JSON object on stdout, the exit status asked."""
        done = self.run_switch(*args, "--json", stdin=stdin, env=env)
        lines = [line for line in done.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, f"one JSON line, not {done.stdout!r} (stderr {done.stderr!r})")
        answer = json.loads(lines[0])
        self.assertEqual(answer.get("protocol"), 1)
        self.assertEqual(done.returncode, status, f"{args}: {answer} {done.stderr}")
        self.assertEqual(answer["ok"], status == 0, answer)
        if status:
            self.assertIn(answer["error"]["code"], {
                "usage", "busy", "not-found", "exists", "invalid", "refused", "not-installed", "unwritable",
                "in-progress", "expired", "active", "empty", "signed-out", "unsupported", "internal"})
            self.assertTrue(answer["error"]["message"])
        return answer

    # Codex's files ----------------------------------------------------------------------------------------------

    @property
    def auth_path(self) -> Path:
        return self.codex_home / "auth.json"

    def set_live(self, auth: dict[str, Any]) -> None:
        self.auth_path.write_text(json.dumps(auth, indent=2))
        self.auth_path.chmod(0o600)

    def live(self) -> dict[str, Any] | None:
        try:
            return json.loads(self.auth_path.read_text())
        except FileNotFoundError:
            return None

    def accounts(self, *extra: str) -> dict[str, dict[str, Any]]:
        return {account["name"]: account for account in self.call("list", "--all-groups", *extra)["accounts"]}

    def kept(self, name: str) -> dict[str, Any]:
        for path in (self.store / "accounts").glob("*.json"):
            account = json.loads(path.read_text())
            if account["name"] == name:
                return account
        raise AssertionError(f"no account {name}")

    def calls(self) -> list[list[str]]:
        try:
            return [json.loads(line)["argv"] for line in (self.fake / "calls").read_text().splitlines()]
        except FileNotFoundError:
            return []

    def hold(self, path: Path) -> int:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.addCleanup(os.close, fd)
        return fd

    def later(self, seconds: float = 40) -> dict[str, str]:
        """An environment whose clock runs *seconds* ahead: past the vendor's reading interval."""
        return {"CODEX_SWITCH_NOW": str(time.time() + seconds)}

    def wait_for(self, test, seconds: float = 20.0, step: float = 0.2):
        end = time.time() + seconds
        while time.time() < end:
            value = test()
            if value:
                return value
            time.sleep(step)
        self.fail("waited in vain")
