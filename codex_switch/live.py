"""Codex's own files: what its login holds now, and putting an account there.

Before every command codex-switch saves what auth.json holds into the account it belongs to, told by its ChatGPT
account and user or by its key, never by which account is marked in use: Codex renews its tokens in that file, and
a Codex that started before a switch may still write there. A login no account keeps is kept as a new account of
the active group, so a sign-in made with `codex login` is never lost.

A gateway key is an API key that a provider entry of config.toml carries too, as its `experimental_bearer_token`.
codex-switch writes that one line of the entry and auth.json; the entry's other lines belong to whoever wrote them.
A gateway key added with a model carries Codex's choice of provider and model too: while it is in use, the
top-level keys of CARRIED hold its values, and the values they held before come back when an account that carries
none takes its place. Otherwise `model_provider` and the model names belong to whoever wrote them.
"""

from __future__ import annotations

import json
import re
import signal
from typing import Any

from . import files
from .files import Refused
from .identity import describe
from .store import Store, now

_SECTION = re.compile(r"^[ \t]*\[([^\]\n]+)\][ \t]*(?:#.*)?$", re.M)
_PROVIDER = re.compile(r'^model_providers\.(?:"((?:[^"\\]|\\.)*)"|([A-Za-z0-9_-]+))$')
#: The top-level keys of config.toml a gateway key may carry: Codex's provider and model while it is in use.
CARRIED = ("model_provider", "model", "model_reasoning_effort", "plan_mode_reasoning_effort", "model_catalog_json")
#: Those a person changes while it is in use, as Codex's /model does: they stay with the key.
CHOSEN = ("model", "model_reasoning_effort", "plan_mode_reasoning_effort")
#: What state.json remembers of config.toml while a key that carries a model is in use.
BEFORE = "config_before"


# config.toml, the little of it codex-switch reads ------------------------------------------------------------


def config_path():
    return files.codex_home() / "config.toml"


def config_text() -> str:
    try:
        return files.real_path(config_path()).read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return ""
    except OSError as exc:
        raise Refused("unwritable", f"{config_path()} cannot be read: {exc.strerror}.") from None


def _unquote(raw: str) -> str | None:
    raw = raw.strip()
    found = re.match(r'"((?:[^"\\]|\\.)*)"|\'([^\']*)\'', raw)
    if not found:
        return None
    if found.group(2) is not None:
        return found.group(2)
    return re.sub(r'\\(["\\])', r"\1", found.group(1))


def _value(body: str, key: str) -> str | None:
    found = re.search(rf"^[ \t]*{re.escape(key)}[ \t]*=[ \t]*(.+?)[ \t]*(?:#.*)?$", body, re.M)
    return _unquote(found.group(1)) if found else None


def top_value(text: str, key: str) -> str | None:
    first = _SECTION.search(text)
    return _value(text[: first.start()] if first else text, key)


def with_top_value(text: str, key: str, value: str | None) -> str:
    """*text* with the top-level *key* set to *value*, or without it for None, one line changed. A new key goes
    after the last top-level line, above the blank lines before the first section, and is removed from there."""
    first = _SECTION.search(text)
    top, rest = (text[: first.start()], text[first.start():]) if first else (text, "")
    line = re.compile(rf"^[ \t]*{re.escape(key)}[ \t]*=.*(?:\n|\Z)", re.M)
    new = f"{key} = {_toml_string(value)}\n" if value is not None else ""
    if line.search(top):
        return line.sub(lambda _match: new, top, count=1) + rest
    if value is None:
        return text
    body = top.rstrip("\n")
    return (body + "\n" if body else "") + new + top[len(body) + (1 if body else 0):] + rest


def sections(text: str) -> list[tuple[str, int, int]]:
    """(name, start of its body, end of its body) of every [section] of *text*."""
    found = list(_SECTION.finditer(text))
    return [(match.group(1).strip(), match.end(), found[index + 1].start() if index + 1 < len(found) else len(text))
            for index, match in enumerate(found)]


def providers(text: str) -> dict[str, tuple[int, int]]:
    named = {}
    for name, start, end in sections(text):
        found = _PROVIDER.match(name)
        if found:
            named[found.group(1) if found.group(1) is not None else found.group(2)] = (start, end)
    return named


def provider_value(text: str, provider: str, key: str) -> str | None:
    span = providers(text).get(provider)
    return _value(text[span[0]: span[1]], key) if span else None


def storage_mode() -> str:
    return (top_value(config_text(), "cli_auth_credentials_store") or "file").strip().lower()


def check_storage() -> None:
    """Refuses when Codex keeps its login somewhere else than auth.json."""
    mode = storage_mode()
    if mode == "file" or (mode == "auto" and files.auth_path().exists()):
        return
    raise Refused("unsupported", f"Codex keeps its login in the system's credential store here "
                                 f"(cli_auth_credentials_store = \"{mode}\" in {config_path()}): codex-switch "
                                 "works with auth.json. Set it to \"file\" and sign in again.")


def _toml_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    escaped = re.sub(r"[\x00-\x1f\x7f]", lambda match: f"\\u{ord(match.group()):04x}", escaped)
    return f'"{escaped}"'


def with_provider_token(text: str, provider: str, token: str) -> str:
    """*text* with *token* as the `experimental_bearer_token` of the entry *provider*, nothing else changed."""
    span = providers(text).get(provider)
    if span is None:
        raise Refused("not-found", f"{config_path()} has no provider entry {provider}.")
    start, end = span
    body = text[start:end]
    line = f"experimental_bearer_token = {_toml_string(token)}"
    entry = re.compile(r"^[ \t]*experimental_bearer_token[ \t]*=.*$", re.M)
    if entry.search(body):
        body = entry.sub(lambda _match: line, body, count=1)
    else:
        body = "\n" + line + body if body.startswith("\n") or not body else "\n" + line + "\n" + body.lstrip("\n")
    return text[:start] + body + text[end:]


# auth.json -----------------------------------------------------------------------------------------------------


def read() -> dict[str, Any] | None:
    state = files.readable(files.auth_path())
    if state is None:
        return None
    if state is False:
        raise Refused("unwritable", f"{files.auth_path()} cannot be read: it belongs to another user.")
    found = files.read_json(files.auth_path())
    return found if isinstance(found, dict) else None


def gateway_of(key: str) -> tuple[str, str] | None:
    """(provider, base URL) of the provider entry that carries *key* as its token: the one config.toml uses
    first, then any other."""
    text = config_text()
    named = providers(text)
    chosen = top_value(text, "model_provider")
    for name in ([chosen] if chosen in named else []) + [name for name in named if name != chosen]:
        if provider_value(text, name, "experimental_bearer_token") == key:
            return name, provider_value(text, name, "base_url") or ""
    return None


def sync(store: Store) -> list[str]:
    """Saves the live login into its account, or keeps it as a new one. Returns what to tell the person.

    A key kept in several groups belongs to the copy of the active group. Another group's copy makes that group
    the active one."""
    live = read()
    identity = describe(live)
    if identity is None:
        return []
    state = store.state()
    account = store.find_by_key(identity.key, state["active_group"]) or store.find_by_key(identity.key)
    if account is not None:
        changed_account = account.get("auth") != live
        if changed_account:
            account["auth"] = live
            if account.get("kind") == "login":
                account.update(title=identity.title, detail=identity.detail, email=identity.email,
                               plan=identity.plan, account_id=identity.account_id)
                account.pop("signed_out", None)
        if _keep_choices(account, state) or changed_account:
            store.save(account)
        group = store.group(state, account["group"])
        changed = False
        if state["active_group"] != account["group"]:
            state["active_group"] = account["group"]
            changed = True
        if group.get("active") != account["id"]:
            group["active"] = account["id"]
            group["held"] = None
            changed = True
        if changed:
            store.save_state(state)
        return []
    kind, extra = identity.kind, {}
    if identity.kind == "api-key":
        gateway = gateway_of(str(live.get("OPENAI_API_KEY") or "").strip())
        if gateway:
            kind = "gateway-key"
            extra = {"provider": gateway[0], "base_url": gateway[1], "title": "Gateway key",
                     "detail": _gateway_detail(identity.detail, gateway[1])}
    wanted = identity.email.split("@")[0] if identity.email else ("gateway" if kind == "gateway-key" else "api-key")
    account = store.add({
        "name": store.free_name(wanted), "group": state["active_group"], "kind": kind, "key": identity.key,
        "title": identity.title, "detail": identity.detail, "email": identity.email, "plan": identity.plan,
        "account_id": identity.account_id, "auth": live, "added_at": now(), **extra,
    })
    state = store.state()
    group = store.group(state, account["group"])
    group["active"] = account["id"]
    group["held"] = None
    store.save_state(state)
    return [f"Codex's login was no account kept here: it is kept as {account['name']}."]


def config_of(account: dict[str, Any]) -> dict[str, str]:
    """What *account* carries of Codex's choice of provider and model: a gateway key's, given when it was added."""
    config = account.get("config") if account.get("kind") == "gateway-key" else None
    if not isinstance(config, dict):
        return {}
    return {key: value for key, value in config.items() if key in CARRIED and isinstance(value, str) and value}


def _keep_choices(account: dict[str, Any], state: dict[str, Any]) -> bool:
    """Saves into *account*, the one codex-switch put and that carries a model, the model and efforts config.toml
    holds now: a person's pick while it is in use stays with it. Returns whether one changed."""
    before = state.get(BEFORE)
    config = account.get("config")
    group = state["groups"].get(account["group"]) or {}
    if not isinstance(before, dict) or not isinstance(config, dict) or not config_of(account) \
            or state["active_group"] != account["group"] or group.get("active") != account["id"]:
        return False
    text = config_text()
    changed = False
    for key in CHOSEN:
        value = top_value(text, key) if key in config and key in before else None
        if value and value != config[key]:
            config[key] = value
            changed = True
    return changed


def carried(text: str, account: dict[str, Any], before: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """*text* with the values *account* carries, and the keys an earlier account carried back to what they held
    before. Returns it, and what to remember of the values before while *account* is in use."""
    wanted = config_of(account)
    after: dict[str, Any] = {}
    for key in CARRIED:
        if key in wanted:
            after[key] = before[key] if key in before else top_value(text, key)
            text = with_top_value(text, key, wanted[key])
        elif key in before:
            text = with_top_value(text, key, before[key])
    return text, after


def _remember(store: Store, state: dict[str, Any], values: dict[str, Any]) -> None:
    if values:
        state[BEFORE] = values
    else:
        state.pop(BEFORE, None)
    store.save_state(state)


def _gateway_detail(masked: str, base_url: str) -> str:
    host = re.sub(r"^[a-z]+://([^/:]+).*$", r"\1", base_url or "")
    return f"{masked} · {host}" if host else masked


def auth_of(account: dict[str, Any]) -> dict[str, Any]:
    auth = account.get("auth")
    if isinstance(auth, dict):
        return auth
    raise Refused("internal", f"The account {account.get('name')} keeps no login.")


def put(store: Store, account: dict[str, Any], state: dict[str, Any] | None = None) -> None:
    """Make Codex use *account*: auth.json, the token of its gateway's provider entry, and the provider and model it
    carries. Both files or neither: a stop in between waits until both are written, and a failed second write puts
    the first back. *state* is the caller's copy of the store's state, which it saves after: it learns there what
    config.toml held before, which is saved before the keys change and forgotten once they hold it again."""
    check_storage()
    auth = auth_of(account)
    state = state if state is not None else store.state()
    before = state.get(BEFORE) if isinstance(state.get(BEFORE), dict) else {}
    old_text = new_text = config_text() if account.get("kind") == "gateway-key" or before else None
    if account.get("kind") == "gateway-key" and account.get("provider"):
        new_text = with_provider_token(old_text, str(account["provider"]), str(auth.get("OPENAI_API_KEY") or ""))
    after = before
    if new_text is not None:
        new_text, after = carried(new_text, account, before)
    if any(key not in before for key in after):
        _remember(store, state, {**after, **before})
    blocked = {signal.SIGTERM, signal.SIGINT, signal.SIGHUP}
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, blocked)
    try:
        with files.CodexLocks():
            if new_text is not None and new_text != old_text:
                _write(config_path(), new_text.encode("utf-8"))
            try:
                _write(files.auth_path(), _encode(auth))
            except Refused:
                if new_text is not None and new_text != old_text:
                    _write(config_path(), old_text.encode("utf-8"))
                raise
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)
    if after != state.get(BEFORE, {}):
        _remember(store, state, after)


def write_auth(auth: dict[str, Any], *, locked: bool = False) -> None:
    """auth.json alone, newer tokens of the account in use: under Codex's locks, which the caller holds when
    *locked*."""
    if locked:
        _write(files.auth_path(), _encode(auth))
        return
    with files.CodexLocks():
        _write(files.auth_path(), _encode(auth))


def _encode(auth: dict[str, Any]) -> bytes:
    return json.dumps(auth, indent=2).encode("utf-8")


def _write(path, data: bytes) -> None:
    try:
        files.write_bytes(path, data)
    except PermissionError as exc:
        raise Refused("unwritable", f"{path} cannot be written: {exc.strerror}.") from None
    except OSError as exc:
        raise Refused("unwritable", f"{path} cannot be written: {exc.strerror or exc}.") from None
