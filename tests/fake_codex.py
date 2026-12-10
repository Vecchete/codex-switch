#!/usr/bin/env python3
"""A stand-in for the `codex` command, for the tests: what codex-switch runs of it, and a record of each run.

FAKE_CODEX_DIR holds its record (`calls`), and what the test decides:
    approve        the e-mail the device sign-in ends as, written by the test once it saw the code
    deny           the device sign-in fails
    daemon         the app server runs (`app-server daemon version` answers running, with app-server.sock)

Its restart takes FAKE_CODEX_RESTART_SECONDS (0.5), then writes `restarted`, and the account of auth.json in
`server-account`, which the stand-in app server of the tests answers to account/read. `queue` and `resume` are only
recorded.
"""

import base64
import json
import os
import sys
import time
from pathlib import Path

STATE = Path(os.environ["FAKE_CODEX_DIR"])
HOME = Path(os.environ.get("CODEX_HOME") or Path(os.environ["HOME"]) / ".codex")


def record(*words: str) -> None:
    with open(STATE / "calls", "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"argv": list(words), "codex_home": str(HOME)}) + "\n")


def jwt(claims: dict) -> str:
    def part(value: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


def login_for(email: str) -> dict:
    user = email.split("@")[0]
    claims = {"email": email, "exp": int(time.time()) + 3600,
              "https://api.openai.com/auth": {"chatgpt_account_id": f"acct-{user}", "chatgpt_user_id": f"user-{user}",
                                              "chatgpt_plan_type": "plus"}}
    return {"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
            "tokens": {"id_token": jwt(claims), "access_token": jwt({**claims, "token": "access", "n": 1}),
                       "refresh_token": f"refresh-{user}-1", "account_id": f"acct-{user}"},
            "last_refresh": "2026-12-09T00:00:00Z"}


def main(argv: list[str]) -> int:
    record(*argv)
    if argv[:2] == ["login", "--device-auth"]:
        print("\x1b[1mWelcome to Codex\x1b[0m\n\nFollow these steps to sign in with ChatGPT using device code "
              "authorization:\n\n1. Open this link in your browser and sign in to your account\n   "
              "\x1b[94mhttps://auth.openai.com/codex/device\x1b[0m\n\n2. Enter this one-time code "
              "\x1b[90m(expires in 15 minutes)\x1b[0m\n   \x1b[94mWXYZ-12345\x1b[0m\n", flush=True)
        deadline = time.time() + float(os.environ.get("FAKE_CODEX_WAIT", "60"))
        while time.time() < deadline:
            if (STATE / "deny").exists():
                print("Error logging in with device code: device code expired", flush=True)
                return 1
            if (STATE / "approve").exists():
                email = (STATE / "approve").read_text().strip()
                HOME.mkdir(parents=True, exist_ok=True)
                path = HOME / "auth.json"
                path.write_text(json.dumps(login_for(email), indent=2))
                path.chmod(0o600)
                print("Successfully logged in", flush=True)
                return 0
            time.sleep(0.1)
        return 1
    if argv[:3] == ["app-server", "daemon", "version"]:
        if (STATE / "daemon").exists():
            print(json.dumps({"status": "running", "version": "0.174.0",
                              "socketPath": str(STATE / "app-server.sock")}))
            return 0
        print("Error: failed to connect to app-server-control.sock", file=sys.stderr)
        return 1
    if argv[:3] == ["app-server", "daemon", "restart"]:
        time.sleep(float(os.environ.get("FAKE_CODEX_RESTART_SECONDS", "0.5")))
        try:
            tokens = json.loads((HOME / "auth.json").read_text()).get("tokens") or {}
            body = tokens["id_token"].split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
            account = {"type": "chatgpt", "email": claims["email"], "account_id": tokens["account_id"]}
        except (OSError, ValueError, KeyError, IndexError, AttributeError):
            account = {"type": "apiKey"}
        (STATE / "server-account").write_text(json.dumps(account))
        (STATE / "restarted").touch()
        return 0
    if argv[:1] == ["queue"]:
        print(f"Queued message q-1 for thread {argv[argv.index('--thread') + 1]}.")
        return 0
    if argv[:1] == ["resume"]:
        return 0
    if argv[:2] == ["login", "status"]:
        try:
            auth = json.loads((HOME / "auth.json").read_text())
        except (OSError, ValueError):
            print("Not logged in")
            return 1
        print("Logged in using ChatGPT" if auth.get("tokens") else "API key configured")
        return 0
    print(f"fake codex: {' '.join(argv)}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
