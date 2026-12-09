"""What a Codex login is: its kind, whose it is, and how two copies of it are told apart."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .files import fingerprint, jwt_claims, mask

PLANS = {"plus": "Plus", "pro": "Pro", "team": "Business", "business": "Business", "enterprise": "Enterprise",
         "edu": "Edu", "free": "Free", "go": "Go"}


@dataclass
class Identity:
    kind: str          # login | api-key
    key: str           # what tells two copies apart: the ChatGPT account and user, or the key's fingerprint
    title: str
    detail: str
    email: str = ""
    plan: str = ""
    account_id: str = ""


def tokens_of(auth: Any) -> dict[str, Any]:
    tokens = auth.get("tokens") if isinstance(auth, dict) else None
    if not isinstance(tokens, dict) or not (tokens.get("refresh_token") or tokens.get("access_token")):
        return {}
    return tokens


def api_key_of(auth: Any) -> str:
    key = auth.get("OPENAI_API_KEY") if isinstance(auth, dict) else None
    return key.strip() if isinstance(key, str) else ""


def describe(auth: Any) -> Identity | None:
    """The identity of the content of an auth.json, or None when it holds no login."""
    if not isinstance(auth, dict):
        return None
    tokens = tokens_of(auth)
    if tokens and auth.get("auth_mode") != "apikey":
        claims = jwt_claims(tokens.get("id_token"))
        info = claims.get("https://api.openai.com/auth")
        info = info if isinstance(info, dict) else {}
        account_id = str(tokens.get("account_id") or info.get("chatgpt_account_id") or "")
        user = str(info.get("chatgpt_user_id") or info.get("user_id") or claims.get("sub") or claims.get("email") or "")
        email = str(claims.get("email") or "")
        plan = str(info.get("chatgpt_plan_type") or "")
        title = f"ChatGPT {PLANS.get(plan, plan.capitalize())}".strip()
        return Identity("login", f"login:{account_id}:{user}", title, email, email, plan, account_id)
    key = api_key_of(auth)
    if key:
        return Identity("api-key", f"api-key:{fingerprint(key)}", "OpenAI API key", mask(key))
    return None


def api_key_auth(key: str) -> dict[str, Any]:
    """An auth.json that holds an API key, as `codex login --with-api-key` writes it."""
    return {"auth_mode": "apikey", "OPENAI_API_KEY": key}
