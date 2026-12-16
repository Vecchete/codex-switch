"""Where things are, and how codex-switch reads and writes them without harming Codex's own files.

Codex keeps its login in $CODEX_HOME/auth.json (~/.codex/auth.json). That file may be a symbolic link, from a
dotfiles manager or a setup that shares one login between users: the link stays, and the file it names is the one
written, with its mode, owner and group kept. codex-switch's own store is a folder of its own, 0700, its files 0600.
"""

from __future__ import annotations

import base64
import errno
import fcntl
import hashlib
import json
import os
import stat
import tempfile
import time
from pathlib import Path
from typing import Any

LOCK_WAIT = 20.0


class Refused(Exception):
    """An action refused, with a code for programs and words for people: *message*, which a program shows as it is,
    and *terminal*, what a person reads at the terminal in its place, such as the command that helps; None for the
    message."""

    def __init__(self, code: str, message: str, *, terminal: str | None = None, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.terminal = terminal
        self.details = details


class Busy(Refused):
    def __init__(self) -> None:
        super().__init__("busy", "Another codex-switch is running: try again in a moment.")


def home() -> Path:
    return Path(os.environ.get("HOME") or os.path.expanduser("~"))


def store_dir() -> Path:
    return Path(os.environ.get("CODEX_SWITCH_HOME") or home() / ".codex-accounts")


def codex_home() -> Path:
    configured = os.environ.get("CODEX_HOME") or ""
    return Path(configured) if configured.startswith("/") else home() / ".codex"


def auth_path() -> Path:
    return codex_home() / "auth.json"


def ensure_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if stat.S_IMODE(path.stat().st_mode) != 0o700:
        path.chmod(0o700)


def real_path(path: Path) -> Path:
    """The file *path* names, through its symbolic links; *path* itself when it is none."""
    return Path(os.path.realpath(path)) if path.is_symlink() else path


def read_json(path: Path) -> Any:
    try:
        return json.loads(real_path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def readable(path: Path) -> bool | None:
    """None when there is no such file, False when it cannot be read, True otherwise."""
    try:
        with open(real_path(path), "rb"):
            return True
    except FileNotFoundError:
        return None
    except OSError:
        return False


def write_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    """*data* into the file *path* names: aside then renamed, with the mode, owner and group of the file it
    replaces. Where that owner or group cannot be given (a file of another user in a shared folder), in place,
    which keeps them."""
    target = real_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        info = target.stat()
    except FileNotFoundError:
        info = None
    file_mode = stat.S_IMODE(info.st_mode) if info else mode
    fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".codex-switch")
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), file_mode)
            if info is not None and (info.st_uid != os.getuid() or info.st_gid != os.getgid()):
                try:
                    os.fchown(handle.fileno(), info.st_uid, info.st_gid)
                except PermissionError:
                    raise _InPlace() from None
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except _InPlace:
        Path(temporary).unlink(missing_ok=True)
        _write_in_place(target, data)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


class _InPlace(Exception):
    pass


def _write_in_place(target: Path, data: bytes) -> None:
    fd = os.open(target, os.O_WRONLY | os.O_NOFOLLOW)
    try:
        os.ftruncate(fd, 0)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path: Path, value: Any, *, mode: int = 0o600) -> None:
    write_bytes(path, (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8"), mode=mode)


class Lock:
    """The store's lock: a file beside it, flocked; waits up to LOCK_WAIT seconds, then Busy. *name* takes another
    file of the store's folder, for a lock of its own."""

    def __init__(self, wait: float | None = None, name: str = ".lock") -> None:
        self.wait = wait if wait is not None else float(os.environ.get("CODEX_SWITCH_LOCK_WAIT") or LOCK_WAIT)
        self.name = name
        self.fd = -1

    def __enter__(self) -> "Lock":
        ensure_dir(store_dir())
        self.fd = os.open(store_dir() / self.name, os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + self.wait
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                if time.monotonic() >= deadline:
                    os.close(self.fd)
                    self.fd = -1
                    raise Busy() from None
                time.sleep(0.1)

    def __exit__(self, *_exc: object) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


class CodexLocks:
    """Codex's own locks on its login, taken as Codex takes them before it writes auth.json: `auth.lock` in its
    folder, then `auth.json.lock` beside the file auth.json names. Only those that exist: a lock file made here
    with this user's mode could keep another user's Codex out of a shared folder."""

    def __init__(self, wait: float = 5.0) -> None:
        self.wait = wait
        self.fds: list[int] = []

    def __enter__(self) -> "CodexLocks":
        target = real_path(auth_path())
        for path in (codex_home() / "auth.lock", target.with_name(target.name + ".lock")):
            fd = -1
            for flags in (os.O_RDWR, os.O_RDONLY):
                try:
                    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC)
                    break
                except FileNotFoundError:
                    break
                except OSError:
                    continue
            if fd < 0:
                continue
            self.fds.append(fd)
            deadline = time.monotonic() + self.wait
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EAGAIN, errno.EACCES) or time.monotonic() >= deadline:
                        self.__exit__()
                        raise Refused("busy", "Codex is writing its login: try again in a moment.") from None
                    time.sleep(0.02)
        return self

    def __exit__(self, *_exc: object) -> None:
        for fd in reversed(self.fds):
            try:
                os.close(fd)
            except OSError:
                pass
        self.fds = []


def mask(secret: str) -> str:
    secret = secret.strip()
    if len(secret) <= 8:
        return "…"
    head = secret[:3] if not secret.startswith("sk-") else "sk-"
    return f"{head}…{secret[-4:]}"


def fingerprint(secret: str) -> str:
    return hashlib.sha256(secret.strip().encode("utf-8")).hexdigest()[:16]


def jwt_claims(token: Any) -> dict[str, Any]:
    """The claims of a JWT, unverified: what Codex itself reads from its id token."""
    if not isinstance(token, str) or token.count(".") < 2:
        return {}
    body = token.split(".")[1]
    try:
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}
