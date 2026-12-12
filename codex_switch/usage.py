"""What each account has left, read from where Codex's own /status reads it, no more often than allowed.

A ChatGPT sign-in: GET https://chatgpt.com/backend-api/wham/usage with that account's own access token, its 5-hour
and weekly windows and the limits of single models. An access token that ran out is renewed first. An account not in
use has its copy in codex-switch alone. The login in use is renewed while no Codex session runs, under Codex's own
locks and only while auth.json still holds the tokens the renewal starts from: a Codex that starts or wakes later
reads auth.json again before it renews its own (the guarded reload of codex-rs/login/src/auth/manager.rs), so two
renewals never spend one refresh token. While a Codex session runs, it renews the login at its next request, and the
last reading stays without an error. A gateway key: its budget from the gateway's /key/info (LiteLLM's), with the
temporary increase the gateway adds to it until a set time. An OpenAI API key: nothing gives out its credit.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

from . import files
from .files import Refused, jwt_claims
from .store import Store, now

CHATGPT = "https://chatgpt.com/backend-api"
TOKEN_URL = "https://auth.openai.com/oauth/token"
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"   # Codex's own, codex-rs/login/src/auth/manager.rs
INTERVALS = {"login": 30, "gateway-key": 60}
ERROR_WAIT = 300
REFUSED_WAIT = 900
STALE_AFTER = 900
RENEW_BEFORE = 300


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def epoch(value: Any) -> float | None:
    number = _number(value)
    if number is not None:
        number = number / 1000 if number > 10_000_000_000 else number
        return number if number > 0 else None
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        parsed = parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def window_label(seconds: float | None, fallback: str) -> str:
    if seconds is None:
        return fallback
    hours = seconds / 3600
    if abs(hours - 5) < 0.5:
        return "5-hour limit"
    if abs(hours - 168) < 2:
        return "Weekly limit"
    if hours < 48:
        return f"{round(hours)}-hour limit"
    return f"{round(hours / 24)}-day limit"


def parse_wham(data: Any, at: float) -> list[dict[str, Any]]:
    """The windows of /wham/usage: the primary one (5 hours), the secondary one (a week), and those of the single
    models Codex lists beside them."""
    if not isinstance(data, dict):
        raise ValueError("not an object")
    nested = data.get("rate_limits") if isinstance(data.get("rate_limits"), dict) else {}
    limits = data.get("rate_limit") if isinstance(data.get("rate_limit"), dict) else nested.get("rate_limit")
    windows: list[dict[str, Any]] = []

    def read(limits: Any, prefix: str, ident: str) -> None:
        if not isinstance(limits, dict):
            return
        for key, fallback in (("primary_window", "5-hour limit"), ("secondary_window", "Weekly limit")):
            window = limits.get(key)
            if not isinstance(window, dict):
                continue
            used = _number(window.get("used_percent"))
            resets = epoch(window.get("reset_at"))
            after = _number(window.get("reset_after_seconds"))
            if resets is None and after is not None:
                resets = at + after
            if limits.get("limit_reached") and used is None:
                used = 100.0
            label = window_label(_number(window.get("limit_window_seconds")), fallback)
            windows.append({"id": f"{ident}{key.split('_')[0]}", "label": f"{prefix}{label}",
                            "used": None if used is None else round(max(0.0, min(100.0, used)), 1),
                            "resets_at": resets})

    read(limits, "", "")
    for extra in data.get("additional_rate_limits") or nested.get("additional_rate_limits") or []:
        if isinstance(extra, dict):
            name = str(extra.get("limit_name") or extra.get("metered_feature") or "").strip()
            details = extra.get("rate_limit") if isinstance(extra.get("rate_limit"), dict) else extra
            if name:
                read(details, f"{name} · ", f"{re.sub(r'[^a-z0-9]+', '-', name.lower())}-")
    if not windows:
        raise ValueError("no limit in it")
    return windows


def _request(url: str, *, headers: dict[str, str], body: Any = None, timeout: float) -> Any:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET",
                                     headers={"Accept": "application/json", "User-Agent": "codex-switch",
                                              **({"Content-Type": "application/json"} if body is not None else {}),
                                              **headers})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed https hosts
        return json.loads(response.read(1_000_000) or b"null")


class CodexRenews(LookupError):
    """The login in use is a running Codex's to renew, at its next request: not an error, the last reading stays."""


def token_expired(auth: dict[str, Any], margin: float = RENEW_BEFORE) -> bool:
    tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
    expires = epoch(jwt_claims(tokens.get("access_token")).get("exp"))
    return expires is not None and expires <= now() + margin


def renewed(store: Store, account: dict[str, Any], *, timeout: float = 20.0) -> dict[str, Any]:
    """The login of *account* with new tokens from its refresh token, as Codex renews them: a new copy, nothing kept
    yet. A refusal marks the account signed out."""
    auth = json.loads(json.dumps(account.get("auth") if isinstance(account.get("auth"), dict) else {}))
    tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
    refresh = tokens.get("refresh_token")
    if not refresh:
        raise LookupError("it has no refresh token: sign in again")
    url = os.environ.get("CODEX_REFRESH_TOKEN_URL_OVERRIDE") or TOKEN_URL
    client = os.environ.get("CODEX_APP_SERVER_LOGIN_CLIENT_ID") or CLIENT_ID
    try:
        answer = _request(url, headers={}, timeout=timeout,
                          body={"client_id": client, "grant_type": "refresh_token", "refresh_token": refresh})
    except urllib.error.HTTPError as error:
        if error.code in (400, 401):
            account["signed_out"] = now()
            store.save(account)
            raise Refused("signed-out", f"{account['name']}'s sign-in was refused: sign in again.") from None
        raise
    if not isinstance(answer, dict) or not answer.get("access_token"):
        raise ValueError("no access token in the answer")
    for key in ("id_token", "access_token", "refresh_token"):
        if answer.get(key):
            tokens[key] = answer[key]
    auth["tokens"] = tokens
    auth["last_refresh"] = datetime.fromtimestamp(now(), timezone.utc).isoformat().replace("+00:00", "Z")
    return auth


def _keep(store: Store, account: dict[str, Any], auth: dict[str, Any]) -> dict[str, Any]:
    account["auth"] = auth
    account.pop("signed_out", None)
    store.save(account)
    return account


def renew(store: Store, account: dict[str, Any], *, timeout: float = 20.0) -> dict[str, Any]:
    """Renews the access token of *account* with its refresh token, as Codex does, and keeps the new tokens."""
    return _keep(store, account, renewed(store, account, timeout=timeout))


def renew_live(store: Store, account: dict[str, Any], *, timeout: float = 20.0) -> dict[str, Any]:
    """Renews the login in use, under Codex's locks and only while auth.json still holds it: a login Codex renewed or
    replaced meanwhile is Codex's, and live.sync() takes it at the next command. auth.json is written before the
    account's copy, so a sync never puts the spent tokens back."""
    from . import live

    try:
        with files.CodexLocks():
            if live.read() != account.get("auth"):
                raise CodexRenews("Codex changed its login meanwhile")
            if not os.access(files.real_path(files.auth_path()).parent, os.W_OK):
                raise CodexRenews("Codex's login cannot be written here")
            auth = renewed(store, account, timeout=timeout)
            live.write_auth(auth, locked=True)
    except Refused as refused:
        if refused.code != "busy":
            raise
        raise CodexRenews("Codex is writing its login") from None
    return _keep(store, account, auth)


def read_login(store: Store, account: dict[str, Any], *, active: bool, codex_running: bool,
               timeout: float) -> list[dict[str, Any]]:
    auth = account.get("auth") if isinstance(account.get("auth"), dict) else {}
    if token_expired(auth):
        if active and codex_running:
            raise CodexRenews("a running Codex renews it at its next request")
        account = renew_live(store, account, timeout=timeout) if active else renew(store, account, timeout=timeout)
        auth = account["auth"]
    tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
    headers = {"Authorization": f"Bearer {tokens.get('access_token')}", "originator": "codex_cli_rs"}
    if tokens.get("account_id"):
        headers["ChatGPT-Account-Id"] = str(tokens["account_id"])
    base = (os.environ.get("CODEX_SWITCH_CHATGPT_URL") or CHATGPT).rstrip("/")
    return parse_wham(_request(f"{base}/wham/usage", headers=headers, timeout=timeout), now())


def read_budget(account: dict[str, Any], *, timeout: float) -> dict[str, Any]:
    key = (account.get("auth") or {}).get("OPENAI_API_KEY") or ""
    base = str(account.get("base_url") or "").rstrip("/")
    if not base or not key:
        raise LookupError("no gateway URL to read")
    origin = re.sub(r"^(https?://[^/]+).*$", r"\1", base)
    last: Exception | None = None
    for url in dict.fromkeys([f"{base}/key/info", f"{origin}/key/info"]):
        try:
            data = _request(url, headers={"Authorization": f"Bearer {key}"}, timeout=timeout)
        except urllib.error.HTTPError as error:
            last = error
            if error.code == 404:
                continue
            raise
        info = data.get("info") if isinstance(data, dict) and isinstance(data.get("info"), dict) else data
        if not isinstance(info, dict):
            raise ValueError("no key info")
        spent = _number(info.get("spend")) or 0.0
        budget = _number(info.get("max_budget"))
        # LiteLLM's temporary increase: in the key's metadata, added to max_budget until its end, a time in UTC when it
        # names no zone, while /key/info goes on giving max_budget without it.
        metadata = info.get("metadata") if isinstance(info.get("metadata"), dict) else {}
        increase = _number(metadata.get("temp_budget_increase"))
        expiry = metadata.get("temp_budget_expiry")
        ends = epoch(expiry) if isinstance(expiry, str) else None
        found = bool(increase) and ends is not None
        return {"spent": round(spent, 2), "max": budget, "currency": "USD",
                "resets_at": epoch(info.get("budget_reset_at")),
                "increase": increase if found else 0.0, "increase_ends_at": ends if found else None}
    raise last or LookupError("the gateway gives no key info")


def budget_now(budget: Any) -> dict[str, Any] | None:
    """A key's budget as the switch shows it and counts it: max is what the key may spend now, with the temporary
    increase of its gateway while it lasts, which increase and increase_ends_at say, 0 and None without one."""
    if not isinstance(budget, dict):
        return None
    base = _number(budget.get("max"))
    increase = _number(budget.get("increase")) or 0.0
    ends = _number(budget.get("increase_ends_at"))
    lasting = base is not None and bool(increase) and ends is not None and ends > now()
    return {**budget, "max": base + increase if lasting else base, "increase": increase if lasting else 0.0,
            "increase_ends_at": ends if lasting else None}


def _words(error: BaseException) -> tuple[str, int]:
    if isinstance(error, Refused):
        return error.message, ERROR_WAIT
    if isinstance(error, urllib.error.HTTPError):
        if error.code == 429:
            return "the vendor asks to read less often", REFUSED_WAIT
        if error.code in (401, 403):
            return "the vendor refused the login", ERROR_WAIT
        return f"the vendor answered {error.code}", ERROR_WAIT
    if isinstance(error, LookupError):
        return str(error) or "nothing to read", ERROR_WAIT
    if isinstance(error, (urllib.error.URLError, OSError, TimeoutError)):
        return "the vendor did not answer", ERROR_WAIT
    return "the vendor's answer could not be read", ERROR_WAIT


def current(store: Store, account: dict[str, Any], *, refresh: bool, active: bool, codex_running: bool,
            timeout: float = 8.0) -> dict[str, Any]:
    """The account's last reading, read again first when *refresh* and it is due."""
    path = store.usage_path(account["id"])
    found = files.read_json(path)
    reading = found if isinstance(found, dict) else {}
    kind = account.get("kind")
    every = INTERVALS.get(kind)
    if refresh and every and now() >= float(reading.get("next") or 0) and \
            now() - float(reading.get("at") or 0) >= every:
        try:
            if kind == "login":
                reading.update(windows=read_login(store, account, active=active, codex_running=codex_running,
                                                  timeout=timeout), budget=None, source="ChatGPT")
            else:
                reading.update(budget=read_budget(account, timeout=timeout), windows=[], source="the gateway")
            reading.update(at=now(), error=None, next=now() + every)
        except CodexRenews:
            reading.update(error=None, next=now() + every)
        except Exception as error:  # noqa: BLE001 - a failed reading keeps the last one
            words, wait = _words(error)
            reading.update(error=words, next=now() + wait)
        files.ensure_dir(path.parent)
        files.write_json(path, reading)
    at = float(reading.get("at") or 0)
    if kind == "api-key":
        state = "unreadable"
    elif at and now() - at <= max(STALE_AFTER, 3 * (every or 60)):
        state = "ok"
    elif at:
        state = "stale"
    else:
        state = "error" if reading.get("error") else "waiting"
    return {"state": state, "at": at or None, "windows": reading.get("windows") or [],
            "budget": budget_now(reading.get("budget")), "source": reading.get("source") or "",
            "error": reading.get("error")}
