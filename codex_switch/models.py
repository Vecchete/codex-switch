"""Model sets: the model a group's list runs, which of its accounts serve that model, and under which name.

A group is a list: its accounts in their order. Its first account gives the list's model: a gateway key's own
model (its default, the one a switch to it by hand starts), else the model the person set Codex on (Codex's own
`model`), else Codex's own default on a sign-in. Rotation keeps that model: it moves only to an account that serves
it at the same version, and writes it under that account's own name, gpt-6.2-sol on a sign-in, openai/gpt-6.2-sol
behind a gateway. An account that serves another model is never chosen by rotation, and when none that serves it has
room, rotation waits and says which model nothing serves.

Two names are one model when they agree once the route of a gateway before the last /, an @... or :... after it, a
date, a revision vN and [1m] are set aside: the stem and the version numbers. gpt-6.2-sol is openai/gpt-6.2-sol, and
no gpt-6.3-sol.

A sign-in and an OpenAI API key serve OpenAI's models, by Codex's own catalog: the one Codex keeps in
$CODEX_HOME/models_cache.json, whose first model in priority is Codex's own default ("default is the highest priority
available model", codex-rs/protocol). Without that catalog they serve any model whose name is OpenAI's, under its
own name without a route, and Codex's own default is not known: a list led by a sign-in without a model of the
person's then has no model, and rotation moves by room alone, as before model sets. A gateway key serves the models
`set` gave it (`models`); without them the model it carries, its own; and a key that names no model at all serves
any model under the list's own name.

The efforts belong to the list's model too: a move of rotation writes those of the list's first account, a key's
own, or the person's own when it is a sign-in or an API key, less a level the catalog of the account it moves to does
not list for that model. With none left it writes none, and Codex runs its own effort for that model. A catalog that
does not know the model, or gives it no list of levels, drops nothing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import files

GATEWAY = "gateway-key"
#: Codex's efforts, which go with the model they were chosen for.
EFFORTS = ("model_reasoning_effort", "plan_mode_reasoning_effort")
#: The vendor a sign-in and an OpenAI API key serve, as `list --json` gives it in accounts[].models.
VENDOR = "openai"
CATALOG = "models_cache.json"
_NUMBER = re.compile(r"\d+(?:\.\d+)*")
_DAY = re.compile(r"(?:19|20)\d{6}")
_YEAR = re.compile(r"(?:19|20)\d{2}")
_TWO = re.compile(r"\d{2}")
_REVISION = re.compile(r"v\d+")
_LONGER = "[1m]"
_OPENAI = re.compile(r"^(?:gpt|codex|o\d+)(?:-|$)")


# Names -----------------------------------------------------------------------------------------------------------


def bare_name(name: str) -> str:
    """The model's own name: without [1m], the route of a gateway, an @... and a :... after it, in lower case."""
    text = name.strip()
    text = text[: -len(_LONGER)] if text.endswith(_LONGER) else text
    return text.rsplit("/", 1)[-1].split("@", 1)[0].split(":", 1)[0].strip().lower()


def name_parts(name: str) -> tuple[str, tuple[int, ...]]:
    """(the stem, the version) of the model *name*: its words but its version numbers, a date and a revision."""
    tokens = [token for token in bare_name(name).split("-") if token]
    stem: list[str] = []
    version: list[int] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if _DAY.fullmatch(token):
            pass
        elif _YEAR.fullmatch(token) and index + 1 < len(tokens) and _TWO.fullmatch(tokens[index + 1]):
            # 2026-11-01: the year and the two-digit parts after it.
            parts = 1
            while index + 1 < len(tokens) and _TWO.fullmatch(tokens[index + 1]) and parts < 3:
                index += 1
                parts += 1
        elif _NUMBER.fullmatch(token):
            version.extend(int(part) for part in token.split("."))
        elif not _REVISION.fullmatch(token):
            stem.append(token)
        index += 1
    return "-".join(stem), tuple(version)


def same_model(first: Any, second: Any) -> bool:
    """True when the names *first* and *second* are one model at one version."""
    if not isinstance(first, str) or not isinstance(second, str):
        return False
    parts = name_parts(first)
    return bool(parts[0]) and parts == name_parts(second)


def is_openai(name: str) -> bool:
    return bool(_OPENAI.match(bare_name(name)))


# Codex's own catalog ---------------------------------------------------------------------------------------------


def catalog() -> list[str] | None:
    """The models Codex offers on its vendor's sign-in, in its order: the ones its picker lists, by priority, as
    Codex last fetched them into its models_cache.json. None when that file can't be read."""
    found = files.read_json(files.codex_home() / CATALOG)
    models = found.get("models") if isinstance(found, dict) else None
    if not isinstance(models, list):
        return None
    listed = [(model.get("priority") if isinstance(model.get("priority"), (int, float)) else 1 << 30, index,
               model["slug"])
              for index, model in enumerate(models)
              if isinstance(model, dict) and isinstance(model.get("slug"), str) and model["slug"].strip()
              and model.get("visibility", "list") == "list"]
    return [slug for _priority, _index, slug in sorted(listed)] or None


def _entry(path: Any, model: str | None) -> dict[str, Any] | None:
    """The entry of *model* in the catalog at *path*, in Codex's form of a catalog (models[], each with its slug):
    the one of its slug, else the one of the same model. None when it can't be read or does not know the model."""
    found = files.read_json(Path(path)) if isinstance(path, (str, Path)) and str(path) and model else None
    entries = found.get("models") if isinstance(found, dict) else None
    if not isinstance(entries, list):
        return None
    entries = [entry for entry in entries if isinstance(entry, dict) and isinstance(entry.get("slug"), str)]
    return next((entry for entry in entries if entry["slug"] == model), None) \
        or next((entry for entry in entries if same_model(entry["slug"], model)), None)


def levels(path: Any, model: str | None) -> set[str] | None:
    """The reasoning levels the catalog at *path* lists for *model*, its supported_reasoning_levels: an empty set for
    a model it gives none, None when it can't be read, does not know the model, or gives it no list."""
    entry = _entry(path, model)
    listed = entry.get("supported_reasoning_levels") if entry else None
    if not isinstance(listed, list):
        return None
    return {str(level.get("effort") if isinstance(level, dict) else level) for level in listed
            if (level.get("effort") if isinstance(level, dict) else level)}


def shown_name(path: Any, model: str) -> str:
    """The name people know *model* by: the display_name the catalog at *path* gives it, else its own."""
    entry = _entry(path, model)
    name = entry.get("display_name") if entry else None
    return name.strip() if isinstance(name, str) and name.strip() else model


def catalog_of(account: dict[str, Any]) -> Any:
    """The catalog Codex reads the models of *account* from: a gateway key's own model_catalog_json, else Codex's."""
    config = account.get("config") if account.get("kind") == GATEWAY else None
    path = config.get("model_catalog_json") if isinstance(config, dict) else None
    return path if isinstance(path, str) and path.strip() else files.codex_home() / CATALOG


def codex_default(names: list[str] | None) -> str | None:
    """Codex's own default on a sign-in: the first model of its catalog *names*."""
    return names[0] if names else None


def runs_alike(before: str | None, after: str | None) -> bool:
    """True when Codex runs one model at one version with *before* and with *after* as its `model`, None standing for
    Codex's own default, the first of its catalog."""
    default = codex_default(catalog())
    first, second = before or default, after or default
    return first == second or same_model(first, second)


# A list ----------------------------------------------------------------------------------------------------------


def default_of(account: dict[str, Any]) -> str | None:
    """A gateway key's own model, the one a switch to it by hand starts: the model it carries."""
    config = account.get("config") if account.get("kind") == GATEWAY else None
    model = config.get("model") if isinstance(config, dict) else None
    return model if isinstance(model, str) and model.strip() else None


def models_of(account: dict[str, Any]) -> list[str] | None:
    """The names of the models a gateway key serves: as `set` gave them, else its own model alone. None for any other
    account and for a key that names none."""
    if account.get("kind") != GATEWAY:
        return None
    models = account.get("models")
    if not isinstance(models, list):
        own = default_of(account)
        return [own] if own else None
    return [name for name in models if isinstance(name, str) and name.strip()]


def shown_models(account: dict[str, Any]) -> list[str]:
    """accounts[].models of `list --json`: the names a gateway key serves, else the vendor whose models it serves."""
    return models_of(account) or [VENDOR]


@dataclass
class Reading:
    """The list's model, where it comes from (default: the first account's own model; own: the person's; none:
    Codex's own default), what it is exactly on the first account, and for each account that serves it the name it
    takes for it: "" where nothing is written, the person's own model or Codex's default running there as it is."""

    model: str | None
    source: str | None
    resolved: str | None
    names: dict[str, str] = field(default_factory=dict)
    serving: list[str] = field(default_factory=list)


def list_model(accounts: list[dict[str, Any]], own: str | None, default: str | None) -> tuple[str | None, str | None]:
    if not accounts:
        return None, None
    first = default_of(accounts[0])
    if first:
        return first, "default"
    if own:
        return own, "own"
    if default:
        return default, "none"
    return None, None


def served_name(account: dict[str, Any], model: str, source: str, names: list[str] | None) -> str | None:
    """The name *account* takes for the list's *model*: "" when nothing is written, None when it doesn't serve it at
    that version. *names* is Codex's own catalog, for a sign-in and an OpenAI API key."""
    if account.get("kind") == GATEWAY:
        listed = models_of(account)
    else:
        listed = names
        if listed is None:
            # Without Codex's catalog: any of OpenAI's models, under its own name.
            if not is_openai(model):
                return None
            listed = [bare_name(model)]
    if listed is None:
        name: str | None = model
    else:
        name = model if model in listed else next((each for each in listed if same_model(each, model)), None)
    if name is None:
        return None
    if name == model and (source == "own" or (source == "none" and not default_of(account))):
        return ""
    return name


def read(accounts: list[dict[str, Any]], own: str | None, names: list[str] | None) -> Reading:
    """The list's model, what it is on the first account, and the accounts that serve it, in their order."""
    if not accounts:
        return Reading(None, None, None)
    model, source = list_model(accounts, own, codex_default(names))
    if model is None or source is None:
        every = {account["id"]: "" for account in accounts}
        return Reading(None, None, None, every, list(every))
    found = {accounts[0]["id"]: "" if source in ("own", "none") else model}
    for account in accounts[1:]:
        name = served_name(account, model, source, names)
        if name is not None:
            found[account["id"]] = name
    return Reading(model, source, model, found, [account["id"] for account in accounts if account["id"] in found])


def target(reading: Reading, usable: dict[str, bool]) -> str | None:
    """The account rotation takes: the first that serves the list's model and has room, None when none."""
    return next((ident for ident in reading.serving if usable.get(ident)), None)
