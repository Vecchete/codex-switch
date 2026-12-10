"""The account Codex's background app server runs with, read from the server itself.

The app server answers JSON-RPC over a WebSocket on a Unix socket, the one `codex app-server daemon version` names.
It keeps the sign-in it started with until it restarts, so after a switch whose restart did not happen it still runs
on the previous account, and the Codex sessions on it meet that account's limits. `account/read` tells which account
it runs with: the watch compares it with the login in use and restarts the server when the two differ.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
from typing import Any

from .identity import Identity

TIMEOUT = 10.0
_TEXT, _CLOSE, _PING, _PONG = 0x1, 0x8, 0x9, 0xA


class _Connection:
    """One WebSocket client connection on a Unix socket: the upgrade, masked frames out, frames in."""

    def __init__(self, path: str, timeout: float) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.sock.connect(path)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(("GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        self.buffer = b""
        while b"\r\n\r\n" not in self.buffer:
            self._more()
        head, self.buffer = self.buffer.split(b"\r\n\r\n", 1)
        if not head.startswith(b"HTTP/1.1 101"):
            raise ConnectionError("the app server refused the WebSocket")

    def _more(self) -> None:
        chunk = self.sock.recv(65536)
        if not chunk:
            raise ConnectionError("the app server closed the connection")
        self.buffer += chunk

    def _take(self, count: int) -> bytes:
        while len(self.buffer) < count:
            self._more()
        taken, self.buffer = self.buffer[:count], self.buffer[count:]
        return taken

    def send(self, opcode: int, data: bytes) -> None:
        size = len(data)
        if size < 126:
            header = struct.pack("!BB", 0x80 | opcode, 0x80 | size)
        elif size < 65536:
            header = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, size)
        else:
            header = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, size)
        mask = os.urandom(4)
        self.sock.sendall(header + mask + bytes(byte ^ mask[index % 4] for index, byte in enumerate(data)))

    def receive(self) -> bytes:
        parts = []
        while True:
            first, second = self._take(2)
            size = second & 0x7F
            if size == 126:
                size = struct.unpack("!H", self._take(2))[0]
            elif size == 127:
                size = struct.unpack("!Q", self._take(8))[0]
            mask = self._take(4) if second & 0x80 else b""
            payload = self._take(size)
            if mask:
                payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
            opcode = first & 0x0F
            if opcode == _PING:
                self.send(_PONG, payload)
            elif opcode == _CLOSE:
                raise ConnectionError("the app server closed the connection")
            elif opcode != _PONG:
                parts.append(payload)
                if first & 0x80:
                    return b"".join(parts)

    def call(self, ident: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.send(_TEXT, json.dumps({"id": ident, "method": method, "params": params}).encode())
        while True:
            message = json.loads(self.receive())
            if isinstance(message, dict) and message.get("id") == ident:
                if "error" in message:
                    raise ConnectionError(f"{method}: {message['error']}")
                result = message.get("result")
                return result if isinstance(result, dict) else {}

    def close(self) -> None:
        try:
            self.send(_CLOSE, b"")
        except OSError:
            pass
        self.sock.close()


def account(path: str, timeout: float = TIMEOUT) -> dict[str, Any] | None:
    """What `account/read` answers on the app server at *path*, or None when it cannot be asked."""
    try:
        connection = _Connection(path, timeout)
    except (OSError, ValueError):
        return None
    try:
        connection.call(1, "initialize", {"clientInfo": {"name": "codex-switch", "title": "codex-switch",
                                                         "version": "1"}})
        connection.send(_TEXT, json.dumps({"method": "initialized"}).encode())
        return connection.call(2, "account/read", {"refreshToken": False})
    except (OSError, ValueError):
        return None
    finally:
        connection.close()


def runs_another(found: dict[str, Any], live: Identity | None) -> bool:
    """Whether the app server's account, as `account/read` gave it, is not the login in use. Only what tells it
    for sure: a ChatGPT account against a sign-in, or a sign-in against an API key. Two API keys or gateway keys
    look the same from the server, so they never count as different."""
    if live is None:
        return False
    held = found.get("account") if isinstance(found.get("account"), dict) else {}
    kind = held.get("type")
    if live.kind == "api-key":
        return kind == "chatgpt"
    if live.kind != "login":
        return False
    if kind != "chatgpt":
        return True
    routing = found.get("workspaceRouting") if isinstance(found.get("workspaceRouting"), dict) else {}
    server_account = str(routing.get("chatgptAccountId") or "")
    if server_account and live.account_id:
        return server_account != live.account_id
    server_email = str(held.get("email") or "").lower()
    return bool(server_email and live.email) and server_email != live.email.lower()
