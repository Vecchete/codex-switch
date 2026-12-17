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

A move by rotation writes what a switch by hand writes (models.py): the account's own model and efforts. The model
codex-switch wrote is remembered, so that a model the person picks afterwards, as Codex's /model writes it, is told
from codex-switch's own: on a key it becomes the key's own model, on a sign-in the person's.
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
#: Codex's efforts, which go with the model they were chosen for.
EFFORTS = ("model_reasoning_effort", "plan_mode_reasoning_effort")
#: The top-level `model` codex-switch left in config.toml at its last switch, while it keeps values aside.
WRITTEN = "model_written"
#: The efforts it left there then, no pick of the person's: those an earlier codex-switch lent a key included.
EFFORTS_WRITTEN = "efforts_written"
#: The person's own values of CARRIED keys a program gave (`own`) where none is kept aside yet: each the value, None for
#: none, and what config.toml held then. The next write of the key keeps the value aside in place of what config.toml
#: holds, unless that changed since, as a pick of the person's.
OWN_VALUES = "own_values"


class _Choice:
    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return self.name


#: The model of a switch, by hand or by rotation: a key's own, else the person's own back.
KEEP = _Choice("KEEP")
#: The model Codex reads now, as it is: a new secret of the account in use changes nothing else.
SAME = _Choice("SAME")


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
        kept, aside = _keep_choices(account, state)
        if kept or changed_account:
            store.save(account)
        group = store.group(state, account["group"])
        changed = aside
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
    """What *account* carries of Codex's choice of provider and model: a gateway key's, given when it was added, or the
    default model set on a sign-in or an OpenAI API key."""
    if account.get("kind") != "gateway-key":
        model = account.get("default_model")
        return {"model": model} if isinstance(model, str) and model.strip() else {}
    config = account.get("config")
    if not isinstance(config, dict):
        return {}
    return {key: value for key, value in config.items() if key in CARRIED and isinstance(value, str) and value}


def _keep_choices(account: dict[str, Any], state: dict[str, Any]) -> tuple[bool, bool]:
    """Keeps what the person picked while *account*, the one codex-switch put, is in use, as config.toml holds it
    now: on a key that carries a model or a provider, the model and the efforts become its own, a pick of the model
    rotation runs there included; on another account with a default model of its own the model becomes that
    default, and on one without, the person's own, kept aside while codex-switch's stays written. A model
    codex-switch wrote itself is no pick. Returns whether *account* changed, and whether *state* did, which the
    caller saves."""
    before = state.get(BEFORE)
    group = state["groups"].get(account["group"]) or {}
    if not isinstance(before, dict) or state["active_group"] != account["group"] \
            or group.get("active") != account["id"]:
        return False, False
    text = config_text()
    known = WRITTEN in state
    written = state.get(WRITTEN)
    picked = known and top_value(text, "model") != written
    config = account.get("config")
    if not config_of(account) or not isinstance(config, dict):
        if picked and "model" in before:
            value = state[WRITTEN] = top_value(text, "model")
            if account.get("kind") != "gateway-key" and config_of(account):
                if value:
                    account["default_model"] = value
                else:
                    account.pop("default_model", None)
                return True, True
            before["model"] = value
            return False, True
        return False, False
    lent = state.get(EFFORTS_WRITTEN)
    changed = aside = False
    for key in CHOSEN:
        value = top_value(text, key)
        if key == "model" and known:
            if not picked or not value or value == config.get("model"):
                continue
            if "model" not in before:
                before["model"] = written
                aside = True
        elif key not in config or key not in before or not value or value == config[key] \
                or (isinstance(lent, dict) and value == lent.get(key)):
            continue
        config[key] = value
        changed = True
    return changed, aside


def _own_or(own: dict[str, Any] | None, key: str, now: str | None) -> str | None:
    """What to keep aside for *key*, which config.toml holds as *now*: the person's own value a program gave (*own*,
    OWN_VALUES), unless config.toml holds another one than it did then, else *now*."""
    given = own.get(key) if isinstance(own, dict) else None
    if isinstance(given, dict) and given.get("seen") == now:
        return given.get("value")
    return now


def carried(text: str, account: dict[str, Any], before: dict[str, Any], model: Any = KEEP,
            own: dict[str, Any] | None = None) -> tuple[str, dict[str, Any]]:
    """*text* with the values *account* carries, and the keys an earlier account carried back to what they held
    before. *model* is KEEP for the model *account* carries, else the person's own, or SAME for the one Codex reads
    now. *own* are the person's own values a program gave (OWN_VALUES), kept aside in place of what *text* holds.
    Returns it, and what to remember of the values before while *account* is in use."""
    wanted: dict[str, Any] = dict(config_of(account))
    if model is SAME:
        wanted.pop("model", None)
    after: dict[str, Any] = {}
    for key in CARRIED:
        if key == "model" and model is SAME:
            if key in before:
                after[key] = before[key]
        elif key in wanted:
            after[key] = before[key] if key in before else _own_or(own, key, top_value(text, key))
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


def tops() -> dict[str, str | None]:
    """What config.toml's top-level keys of CARRIED hold now."""
    text = config_text()
    return {key: top_value(text, key) for key in CARRIED}


def planned_tops(account: dict[str, Any], state: dict[str, Any], model: Any = KEEP) -> dict[str, str | None]:
    """What they would hold once *account* is put with *model*, nothing written."""
    before = state.get(BEFORE) if isinstance(state.get(BEFORE), dict) else {}
    text = carried(config_text(), account, before, model)[0]
    return {key: top_value(text, key) for key in CARRIED}


def own_model(state: dict[str, Any]) -> str | None:
    """The model the person set Codex on: the one kept aside while codex-switch wrote another, else the one a program
    gave as theirs while config.toml holds what it did then, else Codex's `model` in config.toml now."""
    before = state.get(BEFORE)
    if isinstance(before, dict) and "model" in before:
        return before["model"] or None
    given = state.get(OWN_VALUES)
    return _own_or(given if isinstance(given, dict) else None, "model", top_value(config_text(), "model"))


def give_own(store: Store, values: dict[str, str | None], *, dry_run: bool = False) \
        -> tuple[bool, dict[str, str | None]]:
    """The person's own *values* of CARRIED keys, None for none, as a program gives them: in place of those kept aside,
    else kept for the next write of each key (OWN_VALUES). config.toml stays as it is. Returns whether anything
    changed, and the person's own values as codex-switch then holds them."""
    state = store.state()
    text = config_text()
    found, given = state.get(BEFORE), state.get(OWN_VALUES)
    before: dict[str, Any] = found if isinstance(found, dict) else {}
    own: dict[str, Any] = given if isinstance(given, dict) else {}
    new_before, new_own = dict(before), dict(own)
    for key, value in values.items():
        if key in new_before:
            new_before[key] = value
        else:
            new_own[key] = {"value": value, "seen": top_value(text, key)}
    changed = new_before != before or new_own != own
    if changed and not dry_run:
        if new_before:
            state[BEFORE] = new_before
        if new_own:
            state[OWN_VALUES] = new_own
        store.save_state(state)
    return changed, {key: new_before[key] if key in new_before else _own_or(new_own, key, top_value(text, key))
                     for key in CARRIED}


def model_now() -> str | None:
    """The model Codex reads now: the top-level `model` of config.toml, None for Codex's own default."""
    return top_value(config_text(), "model")


def planned_model(account: dict[str, Any], state: dict[str, Any], model: Any = KEEP) -> str | None:
    """The model Codex would read once *account* is put with *model*, nothing written."""
    before = state.get(BEFORE) if isinstance(state.get(BEFORE), dict) else {}
    return top_value(carried(config_text(), account, before, model)[0], "model")


def _in_use(store: Store, state: dict[str, Any]) -> dict[str, Any] | None:
    """The account Codex uses, as *state* has it."""
    ident = store.group(state, state["active_group"]).get("active")
    return next((account for account in store.accounts() if account["id"] == ident), None) if ident else None


def without_token_of(text: str, account: dict[str, Any]) -> str:
    """*text* with the `experimental_bearer_token` of the gateway key *account*'s provider entry emptied, where it holds
    that key: a Codex session left on the entry, which Codex resumes through the provider it started on, stops at its
    next request instead of spending a key Codex left."""
    provider = str(account.get("provider") or "")
    key = str((account.get("auth") or {}).get("OPENAI_API_KEY") or "")
    if not provider or not key or provider not in providers(text) \
            or provider_value(text, provider, "experimental_bearer_token") != key:
        return text
    return with_provider_token(text, provider, "")


def put(store: Store, account: dict[str, Any], state: dict[str, Any] | None = None, *, model: Any = KEEP) -> None:
    """Make Codex use *account*: auth.json, the token of its gateway's provider entry, and the provider, model and
    efforts it carries, or with SAME the model Codex reads now. A gateway key Codex leaves for an account of another
    provider entry, a sign-in included, has its entry's token emptied. Both files or neither: a stop in between waits
    until both are written, and a failed second write puts the first back. *state* is the caller's copy of the
    store's state, which it saves after: it learns there what config.toml held before, which is saved before the keys
    change and forgotten once they hold it again, and the model codex-switch left there."""
    check_storage()
    auth = auth_of(account)
    state = state if state is not None else store.state()
    before = state.get(BEFORE) if isinstance(state.get(BEFORE), dict) else {}
    given = state.get(OWN_VALUES)
    own: dict[str, Any] = given if isinstance(given, dict) else {}
    current = _in_use(store, state) or {}
    entry = account.get("provider") if account.get("kind") == "gateway-key" else None
    leaving = current if current.get("kind") == "gateway-key" and current.get("provider") \
        and current.get("provider") != entry else None
    if own:
        # What the account in use carries is codex-switch's in config.toml, though it wrote none of it yet when its
        # values were there already: the person's own a program gave for those keys go aside before anything moves.
        text = config_text()
        settled = {key: _own_or(own, key, top_value(text, key)) for key in config_of(current)
                   if key in own and key not in before}
        before = {**before, **settled}
    old_text = new_text = config_text() if account.get("kind") == "gateway-key" or before or leaving \
        or config_of(account) else None
    if account.get("kind") == "gateway-key" and account.get("provider"):
        new_text = with_provider_token(old_text, str(account["provider"]), str(auth.get("OPENAI_API_KEY") or ""))
    if leaving is not None:
        new_text = without_token_of(new_text, leaving)
    after = before
    if new_text is not None:
        new_text, after = carried(new_text, account, before, model, own)
    if own:
        left = {key: value for key, value in own.items() if key not in before and key not in after}
        if left:
            state[OWN_VALUES] = left
        else:
            state.pop(OWN_VALUES, None)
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
    if after:
        left = new_text if new_text is not None else config_text()
        state[WRITTEN] = top_value(left, "model")
        state[EFFORTS_WRITTEN] = {key: top_value(left, key) for key in EFFORTS}
    else:
        state.pop(WRITTEN, None)
        state.pop(EFFORTS_WRITTEN, None)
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
