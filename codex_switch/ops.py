"""What each command does, with the store's lock held by the caller."""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import shutil
import urllib.error
import urllib.request
from typing import Any

from . import PROTOCOL, VERSION, commit, daemon, files, live, models, rotation, sessions, timers, usage
from .files import Refused, mask
from .identity import api_key_auth, describe
from .store import KINDS, Store, now

KIND_LABELS = {"login": "ChatGPT sign-in", "gateway-key": "Gateway key", "api-key": "OpenAI API key"}
METHODS = [
    {"id": "chatgpt", "kind": "login", "label": "ChatGPT", "hint": "Sign in with a device code", "flow": "device",
     "groups": ["own"], "fields": []},
    {"id": "api-key", "kind": "api-key", "label": "OpenAI API key", "hint": "Billed by use", "flow": "secret",
     "groups": ["own"],
     "fields": [{"id": "secret", "label": "API key", "type": "secret", "prefix": "sk-", "placeholder": "sk-proj-…"}]},
    {"id": "gateway-key", "kind": "gateway-key", "label": "Gateway key", "hint": "An LLM gateway such as LiteLLM",
     "flow": "secret", "groups": ["own", "proxy"],
     "fields": [{"id": "secret", "label": "Key", "type": "secret"},
                {"id": "base_url", "label": "Gateway URL", "type": "url"},
                {"id": "provider", "label": "Provider entry of config.toml", "type": "text", "optional": True},
                {"id": "model", "label": "Model", "type": "text", "optional": True, "advanced": True},
                {"id": "model_reasoning_effort", "label": "Reasoning effort", "type": "text", "optional": True,
                 "advanced": True},
                {"id": "plan_mode_reasoning_effort", "label": "Reasoning effort in plan mode", "type": "text",
                 "optional": True, "advanced": True},
                {"id": "model_catalog_json", "label": "Model catalog file", "type": "text", "optional": True,
                 "advanced": True}]},
]
CAPABILITIES = ["groups", "copies", "login", "add", "renew", "usage", "auto", "five-hour", "order", "rename",
                "refresh", "set", "model-set", "owns-models", "auto-now", "dry-run", "own-values"]
#: The fields `set` changes, a gateway key's alone: its own model (default_model, which `add` calls model), its
#: efforts, its catalog, and the models it serves.
SET_FIELDS = ("default_model", "model", "model_reasoning_effort", "plan_mode_reasoning_effort", "model_catalog_json",
              "models")
REFRESH_AFTER = 7 * 86400
_KEY = re.compile(r"^[\x21-\x7e]{8,1024}$")
_MODEL = re.compile(r"^[\x21-\x7e]{1,200}$")
_EFFORT = re.compile(r"^[a-z]{1,20}$")
OPENAI = "https://api.openai.com/v1"


def protocol() -> dict[str, Any]:
    return {"versions": [PROTOCOL], "tool": {"name": "codex-switch", "version": VERSION, "commit": commit(),
                                             "harness": "codex"},
            "capabilities": CAPABILITIES, "kinds": [{"id": kind, "label": KIND_LABELS[kind]} for kind in KINDS],
            "methods": METHODS}


# Reading ---------------------------------------------------------------------------------------------------------


def live_id(store: Store) -> str | None:
    state = store.state()
    return store.group(state, state["active_group"]).get("active")


def readings(store: Store, accounts: list[dict[str, Any]], *, refresh: bool) -> dict[str, dict[str, Any]]:
    active = live_id(store)
    running = bool(daemon.running_sessions()) if refresh else False

    def one(account: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        return account["id"], usage.current(store, account, refresh=refresh, active=account["id"] == active,
                                            codex_running=running)

    if not refresh or len(accounts) < 2:
        return dict(one(account) for account in accounts)
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(accounts))) as pool:
        return dict(pool.map(one, accounts))


_WORDS = {"no-room": "No room left", "signed-out": "Signed out: sign in again", "refused": "Refused a request",
          "token-refused": "Its usage cannot be read", "unreadable": None, "unknown": None, "ok": None}


def view(store: Store, account: dict[str, Any], reading: dict[str, Any], position: int) -> dict[str, Any]:
    state = store.state()
    group = store.group(state, account["group"])
    is_live = state["active_group"] == account["group"] and group.get("active") == account["id"]
    has_room, condition, until = rotation.room(account, reading, five_hour=bool(group.get("five_hour")))
    if has_room and reading.get("state") == "unreadable":
        condition = "unreadable"
    elif has_room and reading.get("error") and "refused" in str(reading.get("error")):
        condition = "token-refused"
    words = _WORDS.get(condition)
    if condition == "no-room":
        blocked = [window["label"] for window in reading.get("windows") or []
                   if (window.get("used") or 0) >= 100 and "·" not in window.get("label", "")]
        words = f"{blocked[0]} reached" if blocked else "Over its budget"
    facts = []
    if account.get("kind") == "login":
        claims = files.jwt_claims(((account.get("auth") or {}).get("tokens") or {}).get("id_token"))
        info = claims.get("https://api.openai.com/auth") if isinstance(claims, dict) else None
        until_plan = usage.epoch((info or {}).get("chatgpt_subscription_active_until")) if isinstance(info, dict) \
            else None
        if until_plan:
            facts.append({"label": "Plan until", "at": until_plan})
        refreshed = usage.epoch((account.get("auth") or {}).get("last_refresh"))
        if refreshed:
            facts.append({"label": "Sign-in renewed", "at": refreshed})
    if account.get("kind") == "gateway-key":
        if account.get("base_url"):
            facts.append({"label": "Gateway", "value": account["base_url"]})
        if account.get("provider"):
            facts.append({"label": "Provider entry", "value": account["provider"]})
        if live.config_of(account).get("model"):
            facts.append({"label": "Model", "value": live.config_of(account)["model"]})
    facts.append({"label": "Added", "at": account.get("added_at")})
    logo = "gateway" if account.get("kind") == "gateway-key" else "openai"
    return {"id": account["id"], "name": account["name"], "group": account["group"], "kind": account["kind"],
            "position": position, "title": account.get("title") or KIND_LABELS.get(account["kind"], ""),
            "detail": account.get("detail") or "", "logo": logo, "active": is_live,
            "held": group.get("held") == account["id"], "room": has_room, "state": condition, "until": until,
            "words": words, "limits": reading.get("windows") or [], "budget": reading.get("budget"),
            "reading": {"at": reading.get("at"), "source": reading.get("source") or "", "error": reading.get("error")},
            "facts": [fact for fact in facts if fact.get("at") or fact.get("value")],
            "removable": not is_live, "renamable": True,
            "models": models.shown_models(account), "default_model": models.default_of(account)}


def list_reading(store: Store, name: str, accounts: list[dict[str, Any]] | None = None, *, refresh: bool = False,
                 state: dict[str, Any] | None = None) -> tuple[models.Reading, dict[str, bool]]:
    """The list of group *name*, *accounts* in its order: its model and the accounts that serve it, and which of its
    accounts can take requests now."""
    state = state if state is not None else store.state()
    group = store.group(state, name)
    accounts = store.accounts(name) if accounts is None else accounts
    found = readings(store, accounts, refresh=refresh)
    usable = {account["id"]: rotation.room(account, found.get(account["id"], {}),
                                            five_hour=bool(group.get("five_hour")))[0] for account in accounts}
    return models.read(accounts, live.own_model(state), models.catalog()), usable


def setting(reading: models.Reading, ident: str) -> Any:
    """What rotation writes as Codex's model on the account *ident*: the list's model in its name, or the person's
    own where it writes none."""
    name = reading.names.get(ident, "")
    return live.OWN if name == "" else name


def rotation_write(reading: models.Reading, accounts: list[dict[str, Any]], state: dict[str, Any],
                   ident: str) -> tuple[Any, dict[str, str | None] | None]:
    """What a move of rotation writes on the account *ident* of the list *accounts*: the list's model in its name,
    and the efforts that go with that model, the list's first account's (a key's own, else the person's), less a
    level the catalog of *ident* does not list for that model; None for none left. The efforts are None alone when
    they are the person's own on a sign-in or an API key, which come back as they were."""
    model = setting(reading, ident)
    target = next(account for account in accounts if account["id"] == ident)
    own = live.own_efforts(state)
    first = accounts[0]
    lent = {key: live.config_of(first).get(key) for key in models.EFFORTS} if first.get("kind") == "gateway-key" \
        else own
    name = model if isinstance(model, str) else (live.own_model(state) or reading.model)
    allowed = models.levels(models.catalog_of(target), name)
    efforts = {key: value if value and (allowed is None or value in allowed) else None for key, value in lent.items()}
    if target.get("kind") != "gateway-key" and efforts == own:
        return model, None
    return model, efforts


def waiting(reading: models.Reading, usable: dict[str, bool], auto: bool) -> str | None:
    """With rotation on and no account that serves the list's model with room: that model, "" for a list without one.
    None otherwise."""
    if not auto or not reading.names or models.target(reading, usable) is not None:
        return None
    return reading.model or ""


def nothing_serves(name: str, reading: models.Reading) -> str:
    if reading.model:
        return f"No account of group {name} that serves {reading.model} has room now."
    return f"No account of group {name} has room now."


def groups_view(store: Store) -> list[dict[str, Any]]:
    state = store.state()
    counts: dict[str, int] = {}
    for account in store.accounts():
        counts[account["group"]] = counts.get(account["group"], 0) + 1
    names = sorted(set(state["groups"]) | set(counts), key=lambda name: (name != "own", name))
    shown = []
    for name in names:
        group = store.group(state, name)
        reading, usable = list_reading(store, name, state=state)
        shown.append({"name": name, "active": name == state["active_group"], "auto": bool(group["auto"]),
                      "five_hour": bool(group["five_hour"]),
                      "order": "own" if isinstance(group.get("order"), list) else "kind",
                      "accounts": counts.get(name, 0), "model": reading.model, "model_resolved": reading.resolved,
                      "serving": reading.serving, "waiting": waiting(reading, usable, bool(group["auto"]))})
    return shown


def listing(store: Store, *, group: str | None, all_groups: bool, refresh: bool) -> dict[str, Any]:
    state = store.state()
    chosen = group or state["active_group"]
    accounts = store.accounts(None if all_groups else chosen)
    found = readings(store, accounts, refresh=refresh)
    positions: dict[str, int] = {}
    shown = []
    for account in accounts:
        positions[account["group"]] = positions.get(account["group"], 0) + 1
        shown.append(view(store, account, found.get(account["id"], {}), positions[account["group"]]))
    state = store.state()
    current = store.group(state, state["active_group"])
    return {"group": chosen, "read_at": now(), "groups": groups_view(store),
            "active": current.get("active"), "held": current.get("held"), "accounts": shown}


# Switching -------------------------------------------------------------------------------------------------------


def _after_switch(store: Store, notes: list[str], *, wait: bool = False) -> None:
    """After the login in use changed: the moment is kept, Codex's app server restarts for the new login, and the
    Codex sessions follow it (sessions.py), inline for the watch, since its timer's service ends the moment it returns,
    in the background for a person. The note names the sessions nothing can bring along."""
    state = store.state()
    switched_at = now()
    state["switched_at"] = switched_at
    store.save_state(state)
    runs = sessions.at_switch(switched_at)
    if wait:
        if daemon.restart_app_server(wait=True):
            notes.append("Codex's app server restarted to take it.")
        left = sessions.follow(store, reload=True)
    else:
        if runs:
            notes.append("Codex's app server restarts to take it.")
        sessions.follow_in_background()
        left = sessions.unreachable(switched_at)
    if left:
        notes.append(f"{left} Codex session{'s' if left > 1 else ''} running started on the previous account: "
                     "each stops at its next sign-in renewal. Restart it, or `codex resume`.")


def _in_use(state: dict[str, Any], account: dict[str, Any]) -> bool:
    """Codex uses *account* now: the account in use of the active group, and auth.json holds its login."""
    group = state["groups"].get(account["group"]) or {}
    return state["active_group"] == account["group"] and group.get("active") == account["id"] \
        and live.read() == account.get("auth")


def _signed_out(account: dict[str, Any]) -> Refused:
    """The refusal of a sign-in that ended. A program shows it as it is: the command that signs it in again is for a
    person at the terminal alone."""
    ended = f"{account['name']}'s sign-in ended: sign in again"
    return Refused("signed-out", f"{ended}.", terminal=f"{ended} with `codex-switch login --renew {account['name']}`.")


def model_words(account: dict[str, Any], model: str | None, default: str = "its default model") -> str:
    """*model* as a person reads it: by the name the catalog of *account* gives it, and Codex's own default as
    *default*, its default model in a sentence whose subject is Codex."""
    return models.shown_name(models.catalog_of(account), model) if model else default


def uses(account: dict[str, Any], before: str | None, *, moved: bool) -> str | None:
    """What Codex uses from its next session, now that it runs *account* and read *before* as its model before: the
    account, when Codex *moved* to it, and the model, when it is another one than before. None when neither is new."""
    after = live.model_now()
    said = [account["name"]] if moved else []
    if not models.runs_alike(before, after):
        said.append(model_words(account, after))
    return f"Codex uses {' and '.join(said)} from its next session." if said else None


def _apply(store: Store, account: dict[str, Any], model: Any, notes: list[str], *, wait: bool = False,
           say_group: bool = True, efforts: dict[str, str | None] | None = None) -> bool:
    """Codex on *account* of its group, its group active, with *model* and *efforts* (live.put's). Returns whether
    anything changed: nothing does when Codex already uses it with those."""
    state = store.state()
    same = _in_use(state, account)
    if same and live.planned_tops(account, state, model, efforts) == live.tops():
        return False
    if account.get("signed_out"):
        raise _signed_out(account)
    live.put(store, account, state, model=model, efforts=efforts)
    if state["active_group"] != account["group"] and say_group:
        notes.append(f"Group {account['group']} is the active group now.")
    state["active_group"] = account["group"]
    group = store.group(state, account["group"])
    group["active"] = account["id"]
    group["held"] = None
    store.save_state(state)
    if not same:
        _after_switch(store, notes, wait=wait)
    return True


def route(store: Store, name: str, notes: list[str], *, wait: bool = False) -> dict[str, Any]:
    """Codex at once on the first account of group *name* that serves its list's model and has room, on that model
    in its name, also where it stays: rotation turned on, a new first account, a new model of the first one. Nothing
    moves when none has room, and a note says which model nothing serves. The message says what Codex uses from its
    next session, as uses() does: None when neither the account nor the model is new."""
    accounts = store.accounts(name)
    reading, usable = list_reading(store, name, accounts)
    ident = models.target(reading, usable)
    if ident is None:
        notes.append(nothing_serves(name, reading))
        return {"changed": False, "message": None, "notes": notes}
    account = store.get(ident)
    model, efforts = rotation_write(reading, accounts, store.state(), ident)
    before, moved = live.model_now(), not _in_use(store.state(), account)
    if not _apply(store, account, model, notes, wait=wait, efforts=efforts):
        return {"changed": False, "message": None, "notes": notes}
    return {"changed": True, "message": uses(account, before, moved=moved), "notes": notes}


def _planned_route(store: Store, name: str, accounts: list[dict[str, Any]], state: dict[str, Any]) \
        -> tuple[dict[str, Any] | None, Any, dict[str, str | None] | None, list[str]]:
    """What route() would do on group *name* were its accounts *accounts* and its state *state*: the account, the
    model, the efforts, and what it would say."""
    reading, usable = list_reading(store, name, accounts, state=state)
    ident = models.target(reading, usable)
    if ident is None:
        return None, live.KEEP, None, [nothing_serves(name, reading)]
    model, efforts = rotation_write(reading, accounts, state, ident)
    return next(account for account in accounts if account["id"] == ident), model, efforts, []


def would(store: Store, account: dict[str, Any] | None, model: Any, notes: list[str], *, group: str,
          auto: bool) -> dict[str, Any]:
    """The answer of a --dry-run: what the act would do, nothing changed. *account* is the account Codex would use,
    None for the one it uses now; *model* what live.put would write."""
    state = store.state()
    current = next((found for found in store.accounts() if found["id"] == live_id(store)), None)
    target = account or current
    switching = target is not None and not _in_use(state, target)
    before = live.model_now()
    after = live.planned_model(target, state, model) if target is not None else before
    return {"changed": False, "message": "Nothing changed: --dry-run says what it would do.", "notes": notes,
            "would": {"account": target["id"] if target else None, "name": target["name"] if target else None,
                      "group": group, "rotation": auto, "model": after, "switch": switching,
                      "sessions": sessions_would(before, after, switching)}}


def sessions_would(before: str | None, after: str | None, switching: bool) -> list[dict[str, Any]]:
    """The Codex sessions that run, and what an act would do to each: where it runs (app-server: on Codex's
    background app server; tmux, terminal: a session alone; exec: no interactive session), whether codex-switch
    brings it to the new login (reached), and the model before and after, as Codex reads it from config.toml (None:
    Codex's own default). A session keeps the model it started on until it starts again: none is reached when the
    login stays."""
    found: list[dict[str, Any]] = []
    try:
        in_tmux = shutil.which("tmux", path=daemon.search_path()) is not None
        remote = sessions.remote_installed()
        for thread in sorted(sessions.server_threads()):
            found.append({"name": thread, "where": "app-server", "reached": switching, "from": before, "to": after})
        for session in sessions.lone_sessions():
            where = ("tmux" if session["tmux"] else "terminal") if session["interactive"] else "exec"
            thread = session.get("thread") or {}
            found.append({"name": thread.get("id") or f"pid {session['pid']}", "where": where,
                          "reached": switching and sessions.reachable(session, in_tmux, remote), "from": before,
                          "to": after})
    except OSError:
        pass
    return found


def use(store: Store, wanted: str, *, by_hand: bool, dry_run: bool = False) -> dict[str, Any]:
    """Codex on *wanted*, by hand: its group's rotation turns off, and Codex starts on the account's own model, a
    gateway key's, else the person's own."""
    notes = live.sync(store)
    account = store.get(wanted)
    if account.get("signed_out"):
        raise _signed_out(account)
    state = store.state()
    group = store.group(state, account["group"])
    turned_off = by_hand and bool(group.get("auto"))
    said = [f"Rotation is off now in group {account['group']}, since you chose {account['name']} yourself."] \
        if turned_off else []
    if dry_run:
        return would(store, account, live.KEEP, notes + said, group=account["group"],
                     auto=bool(group.get("auto")) and not turned_off)
    if turned_off:
        group["auto"] = False
        group["held"] = None
        store.save_state(state)
        notes += timers.follow(any(each.get("auto") for each in store.state()["groups"].values()))
    before = live.model_now()
    changed = _apply(store, account, live.KEEP, notes)
    notes += said
    if not changed:
        return {"changed": turned_off, "message": f"{account['name']} is in use already.", "notes": notes}
    return {"changed": True, "message": uses(account, before, moved=True), "notes": notes}


def group_use(store: Store, name: str) -> dict[str, Any]:
    """Group *name* active: with rotation on there, its first account that serves its list's model and has room, on
    that model; else the account it used last, else its first, on its own model."""
    notes = live.sync(store)
    accounts = store.accounts(name)
    if not accounts:
        raise Refused("empty", f"Group {name} has no account: add one to it first.")
    state = store.state()
    group = store.group(state, name)
    chosen, model, efforts = None, live.KEEP, None
    if group.get("auto"):
        chosen, model, efforts, _said = _planned_route(store, name, accounts, state)
    if chosen is None:
        chosen, model, efforts = next((account for account in accounts if account["id"] == group.get("active")),
                                      None) or accounts[0], live.KEEP, None
    if not _apply(store, chosen, model, notes, say_group=False, efforts=efforts):
        return {"changed": False, "message": f"Group {name} is active already, on {chosen['name']}.", "notes": notes}
    return {"changed": True, "message": f"Group {name} is active, on {chosen['name']}.", "notes": notes}


def group_move(store: Store, wanted: str, name: str) -> dict[str, Any]:
    _check_group(name)
    notes = live.sync(store)
    account = store.get(wanted)
    if account["group"] == name:
        return {"changed": False, "message": f"{account['name']} is in group {name} already.", "notes": notes}
    other = store.kept_already(str(account.get("key") or ""), name) if account.get("key") else None
    if other is not None and other["id"] != account["id"]:
        raise Refused("exists", f"Group {name} keeps that key already, as {other['name']}.", account=other["id"])
    state = store.state()
    old = store.group(state, account["group"])
    was_live = state["active_group"] == account["group"] and old.get("active") == account["id"]
    for slot in ("active", "held"):
        if old.get(slot) == account["id"]:
            old[slot] = None
    for group in state["groups"].values():
        if isinstance(group.get("order"), list) and account["id"] in group["order"]:
            group["order"].remove(account["id"])
    new = store.group(state, name)
    if isinstance(new.get("order"), list):
        new["order"].append(account["id"])
    if was_live:
        state["active_group"] = name
        new["active"] = account["id"]
        new["held"] = None
        notes.append(f"Codex uses it now, so group {name} is the active group.")
    account["group"] = name
    store.save(account)
    store.save_state(state)
    return {"changed": True, "message": f"{account['name']} is in group {name} now.", "notes": notes}


# Adding ----------------------------------------------------------------------------------------------------------


def _check_group(name: str) -> None:
    if not re.match(r"^[a-z][a-z0-9-]{0,31}$", name or ""):
        raise Refused("invalid", f"{name!r} cannot be a group's name: lower-case letters, digits and -.")


def _check_key(secret: str, *, prefix: str | None) -> str:
    key = secret.strip()
    if not _KEY.match(key):
        raise Refused("invalid", "A key is one word of 8 to 1024 printable characters, with no space.")
    if prefix and (not key.startswith(prefix) or len(key) < 20):
        raise Refused("invalid", f"An OpenAI API key starts with {prefix} and is longer than that.")
    return key


def _get(url: str, key: str, timeout: float = 8.0) -> Any:
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}", "Accept": "application/json",
                                                   "User-Agent": "codex-switch"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - the URL the person gave
        return json.loads(response.read(1_000_000) or b"null")


def _carried(fields: dict[str, str], provider: str) -> dict[str, str]:
    """What a gateway key carries of Codex's choice of provider and model, from the fields it is added with. A key
    added with a model, an effort or a catalog carries them, and its provider entry as `model_provider`."""
    given = {key: (fields.get(key) or "").strip() for key in live.CARRIED if key != "model_provider"}
    given = {key: value for key, value in given.items() if value}
    if not given:
        return {}
    if not provider:
        raise Refused("invalid", "A model goes with the provider entry that serves it: give --field provider=ENTRY.")
    if not _MODEL.match(given.get("model", "-")):
        raise Refused("invalid", "A model's name is one word of printable characters.")
    for key in ("model_reasoning_effort", "plan_mode_reasoning_effort"):
        if not _EFFORT.match(given.get(key, "medium")):
            raise Refused("invalid", f"{key} is one word, such as medium or high.")
    catalog = given.get("model_catalog_json")
    if catalog is not None and not (os.path.isabs(catalog) and os.path.isfile(catalog)):
        raise Refused("not-found", f"No model catalog at {catalog}: give the absolute path of a file.")
    return {"model_provider": provider, **given}


def _verify(kind: str, key: str, base_url: str | None, notes: list[str]) -> None:
    """Asks the vendor or the gateway whether it knows the key: a refusal refuses it, silence lets it in."""
    if kind == "api-key":
        urls = [f"{(os.environ.get('CODEX_SWITCH_OPENAI_URL') or OPENAI).rstrip('/')}/models"]
    else:
        base = (base_url or "").rstrip("/")
        origin = re.sub(r"^(https?://[^/]+).*$", r"\1", base)
        urls = list(dict.fromkeys([f"{base}/key/info", f"{origin}/key/info"]))
    for url in urls:
        try:
            _get(url, key)
            return
        except urllib.error.HTTPError as error:
            if error.code in (401, 403):
                raise Refused("refused", "The key was refused: it is wrong, or revoked.") from None
            if error.code == 404:
                continue
            notes.append(f"The key could not be checked: the server answered {error.code}.")
            return
        except (urllib.error.URLError, OSError, ValueError):
            notes.append("The key could not be checked: the server did not answer.")
            return
    notes.append("The key could not be checked: the gateway gives no key information.")


def add(store: Store, *, method: str, name: str | None, group: str | None, fields: dict[str, str], secret: str,
        switch: bool) -> dict[str, Any]:
    notes = live.sync(store)
    state = store.state()
    group = group or state["active_group"]
    _check_group(group)
    if method == "auth-json":
        try:
            auth = json.loads(secret)
        except ValueError:
            raise Refused("invalid", "That is no auth.json: it does not read as JSON.") from None
        identity = describe(auth)
        if identity is None:
            raise Refused("invalid", "That auth.json holds no login.")
        kind = identity.kind
        extra: dict[str, Any] = {}
    else:
        chosen = next((found for found in METHODS if found["id"] == method), None)
        if chosen is None or chosen["flow"] != "secret":
            raise Refused("not-found", f"No way to add an account named {method}: "
                                       f"{', '.join(found['id'] for found in METHODS if found['flow'] == 'secret')}.")
        if group not in chosen["groups"] and group in ("own", "proxy"):
            raise Refused("invalid", f"A {chosen['label']} cannot go to group {group}.")
        kind = chosen["kind"]
        key = _check_key(secret, prefix="sk-" if kind == "api-key" else None)
        auth = api_key_auth(key)
        identity = describe(auth)
        extra = {}
        if kind == "gateway-key":
            base_url = (fields.get("base_url") or "").strip().rstrip("/")
            if not re.match(r"^https?://[^\s/]+", base_url):
                raise Refused("invalid", "The gateway's URL starts with https:// (or http://).")
            provider = (fields.get("provider") or "").strip()
            if provider and provider not in live.providers(live.config_text()):
                raise Refused("not-found", f"{live.config_path()} has no provider entry {provider}.")
            host = re.sub(r"^[a-z]+://([^/:]+).*$", r"\1", base_url)
            extra = {"base_url": base_url, "provider": provider, "title": "Gateway key",
                     "detail": f"{mask(key)} · {host}"}
            config = _carried(fields, provider)
            if config:
                extra["config"] = config
        existing = store.kept_already(identity.key, group)
        if existing is not None:
            raise Refused("exists", f"That key is kept already in group {group}, as {existing['name']}.",
                          account=existing["id"])
        _verify(kind, key, extra.get("base_url"), notes)
    existing = store.kept_already(identity.key, group)
    if existing is not None:
        what = "login" if identity.kind == "login" else "key"
        raise Refused("exists", f"That {what} is kept already, as {existing['name']} in group {existing['group']}.",
                      account=existing["id"])
    if name is not None:
        store.check_name(name)
    wanted = name or store.free_name(identity.email.split("@")[0] if identity.email else
                                     ("gateway" if kind == "gateway-key" else "api-key"))
    account = store.add({"name": wanted, "group": group, "kind": kind, "key": identity.key,
                         "title": identity.title, "detail": identity.detail, "email": identity.email,
                         "plan": identity.plan, "account_id": identity.account_id, "auth": auth, "added_at": now(),
                         **extra})
    message = f"{account['name']} is kept, in group {group}."
    if switch:
        result = use(store, account["id"], by_hand=True)
        message += " " + result["message"]
        notes += result["notes"]
    return {"changed": True, "message": message, "account": account["id"], "notes": notes}


def renew(store: Store, wanted: str, secret: str) -> dict[str, Any]:
    notes = live.sync(store)
    account = store.get(wanted)
    if account["kind"] == "login":
        raise Refused("usage", f"{account['name']} is a sign-in: `codex-switch login start --renew "
                               f"{account['id']}` signs in again.")
    key = _check_key(secret, prefix="sk-" if account["kind"] == "api-key" else None)
    auth = api_key_auth(key)
    identity = describe(auth)
    if identity.key == account.get("key"):
        return {"changed": False, "message": f"{account['name']} has that key already.", "notes": notes}
    other = store.kept_already(identity.key, account["group"])
    if other is not None:
        raise Refused("exists", f"That key is kept already in group {account['group']}, as {other['name']}.",
                      account=other["id"])
    _verify(account["kind"], key, account.get("base_url"), notes)
    account.update(auth=auth, key=identity.key)
    host = re.sub(r"^[a-z]+://([^/:]+).*$", r"\1", account.get("base_url") or "")
    account["detail"] = f"{mask(key)} · {host}" if account["kind"] == "gateway-key" and host else mask(key)
    account.pop("refused_until", None)
    store.save(account)
    store.usage_path(account["id"]).unlink(missing_ok=True)
    if live_id(store) == account["id"]:
        # The new key alone: the model Codex runs, rotation's own included, stays.
        live.put(store, account, model=live.SAME)
        _after_switch(store, notes)
    return {"changed": True, "message": f"{account['name']} has its new key.", "notes": notes}


def set_fields(store: Store, wanted: str, fields: dict[str, str], *, dry_run: bool = False) -> dict[str, Any]:
    """Changes a gateway key's model fields: its own model (default_model, the one a switch to it by hand starts),
    its efforts, its catalog and the models it serves (models, a JSON array of names). An empty value takes the field
    away. Then, in the active group, the model that applies at once: with rotation on the list's, a new first key's
    included; with rotation off the key's new own model, when Codex uses it. A change of the key's own model alone
    says what Codex uses from its next session, else what the key starts."""
    notes = live.sync(store)
    account = store.get(wanted)
    if not fields:
        raise Refused("usage", "Usage: codex-switch set NAME --field K=V...")
    unknown = [key for key in fields if key not in SET_FIELDS]
    if unknown:
        raise Refused("invalid", f"set changes {', '.join(SET_FIELDS)}, not {unknown[0]}.")
    if account.get("kind") != "gateway-key":
        raise Refused("invalid", f"{account['name']} is a {KIND_LABELS.get(account.get('kind'), 'login')}: only a "
                                 "gateway key keeps a model of its own.")
    given = {("model" if key == "default_model" else key): value.strip() for key, value in fields.items()}
    if "default_model" in fields and "model" in fields and fields["default_model"].strip() != fields["model"].strip():
        raise Refused("invalid", "default_model and model are the same field: give one.")
    changed = json.loads(json.dumps(account))
    config = dict(changed.get("config") or {})
    for key, value in given.items():
        if key == "models":
            if not value:
                changed.pop("models", None)
                continue
            try:
                names = json.loads(value)
            except ValueError:
                names = None
            if not isinstance(names, list) or not all(isinstance(name, str) and _MODEL.match(name) for name in names):
                raise Refused("invalid", 'models is a JSON array of model names, such as ["openai/gpt-6.2-sol"].')
            changed["models"] = list(dict.fromkeys(names))
            continue
        if not value:
            config.pop(key, None)
        elif key == "model" and not _MODEL.match(value):
            raise Refused("invalid", "A model's name is one word of printable characters.")
        elif key in ("model_reasoning_effort", "plan_mode_reasoning_effort") and not _EFFORT.match(value):
            raise Refused("invalid", f"{key} is one word, such as medium or high.")
        elif key == "model_catalog_json" and not (os.path.isabs(value) and os.path.isfile(value)):
            raise Refused("not-found", f"No model catalog at {value}: give the absolute path of a file.")
        else:
            config[key] = value
    config.pop("model_provider", None)
    if config:
        if not changed.get("provider"):
            raise Refused("invalid", "A model goes with the provider entry that serves it: keep the key again with "
                                     "--field provider=ENTRY.")
        changed["config"] = {"model_provider": changed["provider"], **config}
    else:
        changed.pop("config", None)
    differs = changed != account
    state = store.state()
    group = store.group(state, account["group"])
    active = state["active_group"] == account["group"]
    if dry_run:
        accounts = [changed if each["id"] == account["id"] else each for each in store.accounts(account["group"])]
        target, model, said = (None, live.KEEP, [])
        if active and group.get("auto"):
            target, model, _efforts, said = _planned_route(store, account["group"], accounts, state)
        elif active and group.get("active") == account["id"]:
            target = changed
        return would(store, target, model, notes + said, group=account["group"], auto=bool(group.get("auto")))
    own_model = set(fields) <= {"default_model", "model"}
    # What a switch to the key by hand starts: its own model, else the person's own, else Codex's default.
    started = model_words(changed, live.planned_model(changed, state, live.KEEP), "Codex's default model")
    starts = f"{account['name']} starts {started}."
    if not differs:
        return {"changed": False, "message": starts if own_model else f"{account['name']} has those already.",
                "notes": notes}
    store.save(changed)
    said = None
    if active and group.get("auto"):
        # D2: a new own model of the first key is the list's model now; rotation goes where it is served.
        said = route(store, account["group"], notes)["message"]
    elif active and group.get("active") == account["id"]:
        # D3: Codex uses the key by hand: its new own model applies at once.
        before = live.model_now()
        if _apply(store, changed, live.KEEP, notes):
            said = uses(changed, before, moved=False)
    if own_model:
        return {"changed": True, "message": said or starts, "notes": notes}
    return {"changed": True, "message": f"{account['name']} is changed.", "notes": notes + ([said] if said else [])}


def own_values(store: Store, fields: dict[str, str], *, dry_run: bool = False) -> dict[str, Any]:
    """The person's own provider, model, efforts and catalog of Codex, as a program that wrote its own in config.toml
    gives them: codex-switch keeps them aside in place of what it keeps there, or of what config.toml holds at its next
    write of each, and puts them back when an account that carries none takes Codex's place. An empty value is none.
    config.toml stays as it is."""
    notes = live.sync(store)
    if not fields:
        raise Refused("usage", "Usage: codex-switch own --field K=V...")
    unknown = [key for key in fields if key not in live.CARRIED]
    if unknown:
        raise Refused("invalid", f"own takes {', '.join(live.CARRIED)}, not {unknown[0]}.")
    values: dict[str, str | None] = {}
    for key, raw in fields.items():
        value = raw.strip()
        if not value:
            values[key] = None
        elif key in ("model", "model_provider") and not _MODEL.match(value):
            raise Refused("invalid", f"{key} is one word of printable characters.")
        elif key in models.EFFORTS and not _EFFORT.match(value):
            raise Refused("invalid", f"{key} is one word, such as medium or high.")
        elif key == "model_catalog_json" and not (os.path.isabs(value) and os.path.isfile(value)):
            raise Refused("not-found", f"No model catalog at {value}: give the absolute path of a file.")
        else:
            values[key] = value
    changed, held = live.give_own(store, values, dry_run=dry_run)
    message = "codex-switch keeps these as your own." if changed else "codex-switch keeps these as your own already."
    return {"changed": changed, "message": message, "own": held, "notes": notes}


def delete(store: Store, wanted: str) -> dict[str, Any]:
    notes = live.sync(store)
    account = store.get(wanted)
    if live_id(store) == account["id"]:
        raise Refused("active", f"Codex uses {account['name']}: switch to another account first.")
    store.delete(account)
    return {"changed": True, "message": f"{account['name']} is forgotten here. Nothing was revoked.", "notes": notes}


def rename(store: Store, wanted: str, new: str) -> dict[str, Any]:
    notes = live.sync(store)
    account = store.get(wanted)
    if account["name"] == new:
        return {"changed": False, "message": f"{new} has that name already.", "notes": notes}
    store.check_name(new, exclude=account["id"])
    old = account["name"]
    account["name"] = new
    store.save(account)
    return {"changed": True, "message": f"{old} is {new} now.", "notes": notes}


def order(store: Store, *, group: str | None, ids: list[str], by_kind: list[str] | None,
          dry_run: bool = False) -> dict[str, Any]:
    notes = live.sync(store)
    state = store.state()
    name = group or state["active_group"]
    settings = store.group(state, name)
    accounts = store.accounts(name)
    if by_kind is not None:
        unknown = [kind for kind in by_kind if kind not in KINDS]
        if unknown:
            raise Refused("invalid", f"No kind {unknown[0]}: {', '.join(KINDS)}.")
        before = (settings.get("order"), settings.get("kind_order"))
        settings["order"] = None
        settings["kind_order"] = list(dict.fromkeys(by_kind)) or None
        changed = before != (settings["order"], settings["kind_order"])
    elif ids:
        chosen = []
        for wanted in ids:
            account = store.get(wanted)
            if account["group"] != name:
                raise Refused("invalid", f"{account['name']} is in group {account['group']}, not {name}.")
            if account["id"] not in chosen:
                chosen.append(account["id"])
        new = chosen + [account["id"] for account in accounts if account["id"] not in chosen]
        changed = settings.get("order") != new
        settings["order"] = new
    else:
        changed = False
    if dry_run:
        ordered = sorted(accounts, key=lambda account: store.position(state, account))
        account, model, _efforts, said = _planned_route(store, name, ordered, state) \
            if settings.get("auto") and name == state["active_group"] else (None, live.KEEP, None, [])
        answer = would(store, account, model, notes + said, group=name, auto=bool(settings.get("auto")))
        answer["order"] = [found["id"] for found in ordered]
        return answer
    if changed:
        store.save_state(state)
    if changed and settings.get("auto") and name == store.state()["active_group"]:
        # A new first account with rotation on: its model is the list's now.
        said = route(store, name, notes)["message"]
        if said:
            notes.append(said)
    shown = [account["name"] for account in store.accounts(name)]
    kind = "your order" if isinstance(store.group(store.state(), name).get("order"), list) else "kind"
    return {"changed": changed, "message": f"Group {name}, by {kind}: {', '.join(shown) or 'no account'}.",
            "notes": notes, "order": [account["id"] for account in store.accounts(name)]}


def auto(store: Store, *, group: str | None, setting: str, value: bool | None,
         dry_run: bool = False) -> dict[str, Any]:
    """Rotation, or the 5-hour limit, on or off in a group. Rotation turned on in the active group moves Codex at
    once to the first account that serves the list's model and has room, on that model."""
    state = store.state()
    name = group or state["active_group"]
    _check_group(name)
    settings = store.group(state, name)
    words = {"auto": "Rotation", "five_hour": "The 5-hour limit"}[setting]
    if value is None:
        shown = "on" if settings.get(setting) else "off"
        return {"changed": False, "message": f"{words} is {shown} in group {name}.", "notes": [],
                "auto": settings.get("auto"), "five_hour": settings.get("five_hour")}
    if dry_run:
        if setting != "auto" or not value or name != state["active_group"]:
            return would(store, None, live.KEEP, [], group=name,
                         auto=value if setting == "auto" else bool(settings.get("auto")))
        account, model, _efforts, said = _planned_route(store, name, store.accounts(name), state)
        return would(store, account, model, said, group=name, auto=True)
    changed = bool(settings.get(setting)) != value
    settings[setting] = value
    if setting == "auto" and not value:
        settings["held"] = None
    store.save_state(state)
    notes: list[str] = []
    said = None
    if setting == "auto":
        notes += timers.follow(any(group.get("auto") for group in store.state()["groups"].values()))
    if value and setting == "auto" and name == store.state()["active_group"]:
        notes += live.sync(store)
        result = route(store, name, notes)
        changed = changed or result["changed"]
        said = result["message"]
    elif value and name == store.state()["active_group"]:
        result = watch(store)
        if result["changed"]:
            notes.append(result["message"])
    shown = "on" if value else "off"
    if setting == "five_hour":
        message = f"{words} counts in group {name}." if value else f"{words} does not count in group {name}."
    else:
        # A program shows these words as they are, where the name of a group means nothing.
        message = f"{words} is {shown}." + (f" {said}" if said else "")
    return {"changed": changed, "message": message, "notes": notes}


# Rotation and renewals -------------------------------------------------------------------------------------------


def watch(store: Store) -> dict[str, Any]:
    """One look at the active group: with rotation on and no room left on the account in use, the best one. Then
    Codex's app server, when it runs on another account than the one in use, and the Codex sessions a switch left to
    bring along."""
    notes = live.sync(store)
    result = _rotate(store, notes)
    if not result["changed"]:
        healed = daemon.heal(live.read())
        if healed:
            notes.append(healed)
        sessions.follow(store, reload=bool(healed))
    return result


def follow_switch(store: Store) -> dict[str, Any]:
    """`codex-switch watch sessions`, which a switch by hand starts in the background: Codex's app server restarts for
    the new login, then the Codex sessions follow it (sessions.keep_following)."""
    notes = []
    if daemon.restart_app_server(wait=True):
        notes.append("Codex's app server restarted to take it.")
    sessions.keep_following(store)
    return {"changed": False, "message": "The Codex sessions followed the switch.", "notes": notes}


def _rotate(store: Store, notes: list[str]) -> dict[str, Any]:
    """Rotation's look at the active group: the first account that serves the list's model and has room, when it is
    another one than the account in use, on the list's model in its name; nothing is written where Codex stays. By
    kind, the account in use stays while it has room and serves that model, ahead of the others of its kind."""
    state = store.state()
    name = state["active_group"]
    group = store.group(state, name)
    if not group.get("auto"):
        return {"changed": False, "message": f"Rotation is off in group {name}.", "notes": notes}
    accounts = store.accounts(name)
    reading, usable = list_reading(store, name, accounts, refresh=True)
    ident = models.target(reading, usable)
    current = next((account for account in accounts if account["id"] == group.get("active")), None)
    if ident is None:
        return {"changed": False, "message": nothing_serves(name, reading), "notes": notes}
    chosen = next(account for account in accounts if account["id"] == ident)
    if current is not None and not isinstance(group.get("order"), list) and usable.get(current["id"]) \
            and current["id"] in reading.names and current.get("kind") == chosen.get("kind"):
        chosen = current
    if current is not None and chosen["id"] == current["id"]:
        return {"changed": False, "message": f"{current['name']} has room.", "notes": notes}
    model, efforts = rotation_write(reading, accounts, state, chosen["id"])
    _apply(store, chosen, model, notes, wait=True, efforts=efforts)
    left = f"{current['name']} has no room left: " if current is not None and not usable.get(current["id"]) else ""
    return {"changed": True, "message": f"{left}Codex uses {chosen['name']} from its next session.",
            "notes": notes}


def refresh(store: Store) -> dict[str, Any]:
    """Renews the sign-ins last renewed more than a week ago, so a refresh token is never too old. The login in use
    too while no Codex session runs; a session that runs renews it at its next request."""
    notes = live.sync(store)
    active = live_id(store)
    running = bool(daemon.running_sessions())
    renewed = []
    for account in store.accounts():
        if account.get("kind") != "login" or account.get("signed_out") or (account["id"] == active and running):
            continue
        last = usage.epoch((account.get("auth") or {}).get("last_refresh")) or 0
        if now() - last < REFRESH_AFTER:
            continue
        try:
            account = usage.renew_live(store, account) if account["id"] == active else usage.renew(store, account)
        except usage.CodexRenews:
            continue
        except Refused as refused:
            notes.append(refused.message)
            continue
        except Exception as error:  # noqa: BLE001 - one account's failure never stops the others
            notes.append(f"{account['name']}: its sign-in could not be renewed ({error.__class__.__name__}).")
            continue
        renewed.append(account["name"])
    message = f"Renewed {', '.join(renewed)}." if renewed else "No sign-in needed renewing."
    return {"changed": bool(renewed), "message": message, "notes": notes}
