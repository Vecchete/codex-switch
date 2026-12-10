"""What each command does, with the store's lock held by the caller."""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import urllib.error
import urllib.request
from typing import Any

from . import PROTOCOL, VERSION, commit, daemon, files, live, rotation, sessions, timers, usage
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
                "refresh"]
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
            "removable": not is_live, "renamable": True}


def groups_view(store: Store) -> list[dict[str, Any]]:
    state = store.state()
    counts: dict[str, int] = {}
    for account in store.accounts():
        counts[account["group"]] = counts.get(account["group"], 0) + 1
    names = sorted(set(state["groups"]) | set(counts), key=lambda name: (name != "own", name))
    return [{"name": name, "active": name == state["active_group"], "auto": bool(store.group(state, name)["auto"]),
             "five_hour": bool(store.group(state, name)["five_hour"]),
             "order": "own" if isinstance(store.group(state, name).get("order"), list) else "kind",
             "accounts": counts.get(name, 0)} for name in names]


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


def use(store: Store, wanted: str, *, by_hand: bool) -> dict[str, Any]:
    notes = live.sync(store)
    account = store.get(wanted)
    if account.get("signed_out"):
        raise Refused("signed-out", f"{account['name']}'s sign-in ended: sign in again with "
                                    f"`codex-switch login start --renew {account['id']}`.")
    state = store.state()
    group = store.group(state, account["group"])
    current = live.read()
    if state["active_group"] == account["group"] and group.get("active") == account["id"] \
            and current == account.get("auth"):
        if by_hand and group.get("auto") and group.get("held") != account["id"]:
            group["held"] = account["id"]
            store.save_state(state)
        return {"changed": False, "message": f"Codex uses {account['name']} already.", "notes": notes}
    live.put(store, account, state)
    moved = state["active_group"] != account["group"]
    state["active_group"] = account["group"]
    group["active"] = account["id"]
    group["held"] = account["id"] if by_hand and group.get("auto") else None
    store.save_state(state)
    if moved:
        notes.append(f"Group {account['group']} is the active group now.")
    _after_switch(store, notes)
    return {"changed": True, "message": f"Codex uses {account['name']} from its next session.", "notes": notes}


def group_use(store: Store, name: str) -> dict[str, Any]:
    notes = live.sync(store)
    accounts = store.accounts(name)
    if not accounts:
        raise Refused("empty", f"Group {name} has no account: add one to it first.")
    state = store.state()
    group = store.group(state, name)
    chosen = None
    if group.get("auto"):
        chosen = rotation.best(store, name, readings(store, accounts, refresh=False))
    if chosen is None:
        chosen = next((account for account in accounts if account["id"] == group.get("active")), None) or accounts[0]
    if state["active_group"] == name and group.get("active") == chosen["id"] and live.read() == chosen.get("auth"):
        return {"changed": False, "message": f"Group {name} is active already, on {chosen['name']}.", "notes": notes}
    if chosen.get("signed_out"):
        raise Refused("signed-out", f"{chosen['name']}'s sign-in ended: sign in again first.")
    live.put(store, chosen, state)
    state["active_group"] = name
    group["active"] = chosen["id"]
    group["held"] = None
    store.save_state(state)
    _after_switch(store, notes)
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
        live.put(store, account)
        _after_switch(store, notes)
    return {"changed": True, "message": f"{account['name']} has its new key.", "notes": notes}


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


def order(store: Store, *, group: str | None, ids: list[str], by_kind: list[str] | None) -> dict[str, Any]:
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
    if changed:
        store.save_state(state)
    shown = [account["name"] for account in store.accounts(name)]
    kind = "your order" if isinstance(store.group(store.state(), name).get("order"), list) else "kind"
    return {"changed": changed, "message": f"Group {name}, by {kind}: {', '.join(shown) or 'no account'}.",
            "notes": notes, "order": [account["id"] for account in store.accounts(name)]}


def auto(store: Store, *, group: str | None, setting: str, value: bool | None) -> dict[str, Any]:
    state = store.state()
    name = group or state["active_group"]
    _check_group(name)
    settings = store.group(state, name)
    words = {"auto": "Rotation", "five_hour": "The 5-hour limit"}[setting]
    if value is None:
        shown = "on" if settings.get(setting) else "off"
        return {"changed": False, "message": f"{words} is {shown} in group {name}.", "notes": [],
                "auto": settings.get("auto"), "five_hour": settings.get("five_hour")}
    changed = bool(settings.get(setting)) != value
    settings[setting] = value
    if setting == "auto" and not value:
        settings["held"] = None
    store.save_state(state)
    notes: list[str] = []
    if setting == "auto":
        notes += timers.follow(any(group.get("auto") for group in store.state()["groups"].values()))
    if value and name == store.state()["active_group"]:
        result = watch(store)
        if result["changed"]:
            notes.append(result["message"])
    shown = "on" if value else "off"
    if setting == "five_hour":
        message = f"{words} counts in group {name}." if value else f"{words} does not count in group {name}."
    else:
        message = f"{words} is {shown} in group {name}."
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
    state = store.state()
    name = state["active_group"]
    group = store.group(state, name)
    if not group.get("auto"):
        return {"changed": False, "message": f"Rotation is off in group {name}.", "notes": notes}
    accounts = store.accounts(name)
    found = readings(store, accounts, refresh=True)
    current = next((account for account in accounts if account["id"] == group.get("active")), None)
    if current is not None and rotation.room(current, found.get(current["id"], {}),
                                             five_hour=bool(group.get("five_hour")))[0]:
        return {"changed": False, "message": f"{current['name']} has room.", "notes": notes}
    chosen = rotation.best(store, name, found)
    if chosen is None:
        return {"changed": False, "message": f"No account of group {name} has room now.", "notes": notes}
    if current is not None and chosen["id"] == current["id"]:
        return {"changed": False, "message": f"{current['name']} has room.", "notes": notes}
    live.put(store, chosen)
    state = store.state()
    group = store.group(state, name)
    group["active"] = chosen["id"]
    group["held"] = None
    store.save_state(state)
    left = f"{current['name']} has no room left: " if current is not None else ""
    _after_switch(store, notes, wait=True)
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
