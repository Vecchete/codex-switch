"""The cases of model sets that the switches of this family share: tests/fixtures/model_sets/cases.json, format 2, from
dev-ai's commit c5862ac4, the answers of the decision function of the program that drives them, each a list as it is,
an event and what follows: the account in use, rotation, Codex's model, whether rotation waits, and the order. A move
writes what a switch by hand to the new account writes. Each case whose "for" names
codex-switch runs here on a scratch home of its own: its list as a group of the store, the readings that give each
account its room, Codex's files as they are, its event through codex-switch's own command, and what follows read back
with `list --json` and from config.toml. A list of gateway keys alone runs in both groups.

The file's own "list", "events" and "expect" entries describe the fields. Here: an entry's room is a reading (a
sign-in's weekly window used up, a key's budget spent, an OpenAI API key that met its credit), its models a gateway
key's `models`, its default_model the model the key carries, tool_default the first model of Codex's own catalog in
models_cache.json, model the top-level `model` of config.toml, own_model the one codex-switch keeps aside. check is the
watch, use a switch by hand, rotation `auto on --now` or `auto off`, order an order of the person's, default `set ID
--field default_model=`, enter `group use`.

CODEX_SWITCH_CASES=codex-0011,codex-0014 runs some cases alone, CODEX_SWITCH_KEEP_HOMES=1 keeps the home of each case
that fails, and CODEX_SWITCH_CASES_FILE runs another copy of the cases.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from support import ROOT, SWITCH, Vendor, chatgpt

CASES = Path(os.environ.get("CODEX_SWITCH_CASES_FILE") or ROOT / "tests" / "fixtures" / "model_sets" / "cases.json")
PROVIDER = "llm"
DAY = 86400
GROUPS = ("own", "proxy")


def secret_of(ident: str, kind: str) -> str:
    return f"sk-proj-{ident.lower()}-key-0000000000" if kind == "api-key" else f"team-{ident.lower()}-key-0000000"


class Runner:
    """Scratch homes, one per case, made from a template home per group where `add` kept every account of the cases."""

    def __init__(self, cases: list[dict[str, Any]]) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="codex-switch-cases-"))
        self.vendor = Vendor()
        self.bindir = self.base / "bin"
        self.bindir.mkdir()
        wrapper = self.bindir / "codex"
        wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {ROOT / 'tests' / 'fake_codex.py'} \"$@\"\n")
        wrapper.chmod(0o755)
        self.outputs: list[str] = []
        self.secrets: set[str] = set()
        kinds: dict[str, str] = {}
        for case in cases:
            for entry in case["list"]["entries"]:
                kinds[entry["id"]] = entry["kind"]
        self.templates = {group: self.template(group, kinds) for group in GROUPS}

    def close(self, keep: bool) -> None:
        self.vendor.close()
        if not keep:
            shutil.rmtree(self.base, ignore_errors=True)

    def env(self, home: Path) -> dict[str, str]:
        fake = home / ".fake"
        fake.mkdir(exist_ok=True)
        return {"HOME": str(home), "PATH": f"{self.bindir}:/usr/bin:/bin", "LANG": "C.UTF-8",
                "FAKE_CODEX_DIR": str(fake), "CODEX_SWITCH_NO_TIMERS": "1",
                "CODEX_SWITCH_REMOTE_SOCKET": str(home / "remote.sock"),
                "CODEX_SWITCH_CHATGPT_URL": f"{self.vendor.url}/backend-api",
                "CODEX_REFRESH_TOKEN_URL_OVERRIDE": f"{self.vendor.url}/oauth/token",
                "CODEX_SWITCH_OPENAI_URL": f"{self.vendor.url}/v1", "PYTHONDONTWRITEBYTECODE": "1"}

    def switch(self, home: Path, *args: str, stdin: str = "") -> tuple[int, str, dict[str, Any] | None]:
        done = subprocess.run([sys.executable, "-I", str(SWITCH), *args, "--json"], input=stdin, capture_output=True,
                              text=True, timeout=120, env=self.env(home), cwd=str(home))
        self.outputs.append(done.stdout + done.stderr)
        try:
            answer = json.loads(done.stdout)
        except ValueError:
            answer = None
        return done.returncode, done.stdout + done.stderr, answer

    def config(self, home: Path, *, model: str | None = None, provider: bool = False, token: str = "") -> None:
        lines = []
        if model is not None:
            lines.append(f'model = "{model}"')
        if provider:
            lines.append(f'model_provider = "{PROVIDER}"')
        lines += ["", f"[model_providers.{PROVIDER}]", 'name = "LLM gateway"', f'base_url = "{self.vendor.url}/v1"']
        if token:
            lines.append(f'experimental_bearer_token = "{token}"')
        lines += ['wire_api = "responses"', ""]
        (home / ".codex" / "config.toml").write_text("\n".join(lines))

    def template(self, group: str, kinds: dict[str, str]) -> Path:
        """A home whose store keeps every account of the cases in *group*, as `add` keeps them, by their names."""
        home = self.base / f"template-{group}"
        (home / ".codex").mkdir(parents=True)
        self.config(home)
        for ident, kind in sorted(kinds.items()):
            if kind == "login":
                if group != "own":
                    continue
                stdin = json.dumps(chatgpt(f"{ident.lower()}@example.com")) + "\n"
                arguments = ("--method", "auth-json")
            elif kind == "api-key":
                if group != "own":
                    continue
                stdin = secret_of(ident, kind) + "\n"
                arguments = ("--method", "api-key")
            else:
                stdin = secret_of(ident, kind) + "\n"
                arguments = ("--method", "gateway-key", "--field", f"base_url={self.vendor.url}/v1",
                             "--field", f"provider={PROVIDER}")
            self.secrets.add(stdin.strip())
            status, said, _ = self.switch(home, "add", *arguments, "--name", ident, "--group", group, stdin=stdin)
            if status != 0:
                raise AssertionError(f"add {ident} in {group}: {said.strip()}")
        return home

    def build(self, case: dict[str, Any], group: str) -> Path:
        """The scratch home of *case* in *group*: its list as the group, Codex on the account in use."""
        listed = case["list"]
        home = Path(tempfile.mkdtemp(prefix=f"{case['id']}-{group}-", dir=self.base))
        shutil.copytree(self.templates[group], home, dirs_exist_ok=True)
        store = home / ".codex-accounts"
        kept = {}
        for path in (store / "accounts").glob("*.json"):
            account = json.loads(path.read_text())
            kept[account["name"]] = (path, account)
        wanted = [entry["id"] for entry in listed["entries"]]
        for name, (path, account) in kept.items():
            if name not in wanted:
                path.unlink()
        moment = time.time()
        far = moment + 30 * DAY
        ids = {}
        catalog: list[str] = []
        for entry in listed["entries"]:
            if entry["id"] not in kept:
                raise AssertionError(f"no {entry['kind']} {entry['id']} in group {group}")
            path, account = kept[entry["id"]]
            ids[entry["id"]] = account["id"]
            if entry.get("state", "ok") != "ok":
                raise AssertionError(f"{entry['id']}: no way to make an account {entry['state']} here")
            reading: dict[str, Any] | None
            if entry["kind"] == "gateway-key":
                account.pop("config", None)
                if entry.get("default_model"):
                    account["config"] = {"model_provider": PROVIDER, "model": entry["default_model"]}
                if isinstance(entry.get("models"), list):
                    account["models"] = list(entry["models"])
                else:
                    account.pop("models", None)
                reading = {"at": moment, "next": far, "windows": [], "source": "the gateway", "error": None,
                           "budget": {"spent": 1.0 if entry["room"] else 25.0, "max": 25.0, "currency": "USD",
                                      "resets_at": moment + 10 * DAY, "increase": 0.0, "increase_ends_at": None}}
            elif entry["kind"] == "login":
                reading = {"at": moment, "next": far, "budget": None, "source": "ChatGPT", "error": None,
                           "windows": [{"id": "primary", "label": "5-hour limit", "used": 10.0,
                                        "resets_at": moment + 3600},
                                       {"id": "secondary", "label": "Weekly limit",
                                        "used": 20.0 if entry["room"] else 100.0, "resets_at": moment + 3 * DAY}]}
                catalog += [name for name in entry.get("models") or [] if name not in catalog]
            else:
                reading = None
                if not entry["room"]:
                    account["refused_until"] = far
                catalog += [name for name in entry.get("models") or [] if name not in catalog]
            path.write_text(json.dumps(account))
            if reading is not None:
                usage = store / ".usage" / f"{account['id']}.json"
                usage.parent.mkdir(mode=0o700, exist_ok=True)
                usage.write_text(json.dumps(reading))
        default = listed.get("tool_default")
        if default:
            # Codex's own catalog: its own default first.
            catalog = [default] + [name for name in catalog if name != default]
        if catalog:
            (home / ".codex" / "models_cache.json").write_text(json.dumps(
                {"fetched_at": "2026-12-16T00:00:00Z", "client_version": "0.178.0",
                 "models": [{"slug": name, "priority": index + 1, "visibility": "list"}
                            for index, name in enumerate(catalog)]}))
        in_use = next(entry for entry in listed["entries"] if entry["id"] == listed["in_use"])
        account = kept[in_use["id"]][1]
        gateway = in_use["kind"] == "gateway-key"
        own = listed.get("own_model")
        model = listed.get("model")
        self.config(home, model=model, provider=gateway and bool(account.get("config")),
                    token=secret_of(in_use["id"], in_use["kind"]) if gateway else "")
        (home / ".codex" / "auth.json").write_text(json.dumps(account["auth"]))
        state: dict[str, Any] = {"format": 1, "active_group": group, "groups": {group: {
            "active": ids[in_use["id"]], "held": None, "auto": bool(listed["rotation"]), "five_hour": True,
            "order": [ids[entry["id"]] for entry in listed["entries"]], "kind_order": None}}}
        before: dict[str, Any] = {}
        if gateway and account.get("config"):
            before["model_provider"] = None
        if model != own or "model" in (account.get("config") or {}):
            before["model"] = own
        if before:
            state["config_before"] = before
            state["model_written"] = model
        (store / "state.json").write_text(json.dumps(state))
        return home

    def event(self, case: dict[str, Any], group: str) -> tuple[str, ...]:
        event = case["event"]
        kind = event["type"]
        if kind == "check":
            return ("watch",)
        if kind == "use":
            return ("use", event["entry"])
        if kind == "rotation":
            return ("auto", "on", "--now", "--group", group) if event.get("on") else ("auto", "off", "--group", group)
        if kind == "order":
            return ("order", "--group", group, *event["order"])
        if kind == "default":
            return ("set", event["entry"], "--field", f"default_model={event.get('model') or ''}")
        if kind == "enter":
            return ("group", "use", group)
        raise AssertionError(f"no command of codex-switch for the event {kind}")

    def state_of(self, home: Path, group: str) -> dict[str, Any]:
        status, said, listed = self.switch(home, "list", "--all-groups")
        if status != 0 or listed is None:
            raise AssertionError(f"list --json: {said.strip()[:300]}")
        name_of = {account["id"]: account["name"] for account in listed["accounts"]}
        found = next(each for each in listed["groups"] if each["name"] == group)
        text = (home / ".codex" / "config.toml").read_text().split("\n[", 1)[0]
        model = re.search(r'^model = "([^"]*)"$', text, re.M)
        return {"in_use": name_of.get(listed["active"], listed["active"]), "rotation": found["auto"],
                "model": model.group(1) if model else None, "waiting": found.get("waiting"),
                "order": [account["name"] for account in listed["accounts"] if account["group"] == group]}

    def run(self, case: dict[str, Any], group: str) -> list[str]:
        """What codex-switch did otherwise than *case* expects, in *group*: [] when nothing."""
        try:
            home = self.build(case, group)
            before = self.state_of(home, group)
        except AssertionError as error:
            return [f"setup: {error}"]
        status, said, answer = self.switch(home, *self.event(case, group))
        words = " ".join([(answer or {}).get("message") or "", *((answer or {}).get("notes") or []), said])
        try:
            found = self.state_of(home, group)
        except AssertionError as error:
            return [str(error)]
        found["moved"] = found["in_use"] != before["in_use"]
        found["changed"] = any(found[key] != before[key] for key in ("in_use", "rotation", "model", "order"))
        expect = case["expect"]
        differs = [f"{key}: expected {expect.get(key)!r}, got {value!r}" for key, value in found.items()
                   if expect.get(key) != value]
        error = ((answer or {}).get("error") or {}).get("code")
        if expect.get("refused") == "not-a-key":
            if (status, error) != (1, "invalid"):
                differs.append(f"refused: expected not-a-key, got exit {status} and {error!r}")
        elif expect.get("refused"):
            differs.append(f"refused: no command of codex-switch refuses {expect['refused']}")
        elif status != 0:
            differs.append(f"exit {status}, {error!r}: {said.strip()[:200]}")
        notes = set(expect.get("notes") or [])
        if ("rotation-off" in notes) != ("since you chose" in words):
            differs.append(f"notes: expected rotation-off {'rotation-off' in notes}, said {words.strip()[:200]!r}")
        unknown = notes - {"rotation-off", "waiting"}
        if unknown:
            differs.append(f"notes: nothing here checks {sorted(unknown)}")
        if not differs:
            shutil.rmtree(home, ignore_errors=True)
        return differs


class Cases(unittest.TestCase):
    def test_codex_switch_follows_every_case_of_model_sets(self) -> None:
        data = json.loads(CASES.read_text())
        self.assertEqual(data.get("format"), 2, f"the cases of {CASES} are of another format")
        chosen = {ident for ident in os.environ.get("CODEX_SWITCH_CASES", "").split(",") if ident}
        cases = [case for case in data["cases"] if "codex-switch" in case["for"]
                 and (not chosen or case["id"] in chosen)]
        self.assertTrue(cases, f"no case for codex-switch in {CASES}")
        runner = Runner(cases)
        keep = bool(os.environ.get("CODEX_SWITCH_KEEP_HOMES"))
        failed = []
        try:
            runs = [(case, "own") for case in cases]
            runs += [(case, "proxy") for case in cases
                     if all(entry["kind"] == "gateway-key" for entry in case["list"]["entries"])]
            jobs = int(os.environ.get("CODEX_SWITCH_TEST_JOBS") or min(8, os.cpu_count() or 1))
            with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
                for (case, group), differs in zip(runs, pool.map(lambda run: runner.run(*run), runs)):
                    if differs:
                        failed.append(f"{case['id']} in {group}, {case['title']}:\n  " + "\n  ".join(differs))
            leaked = [secret for secret in runner.secrets if any(secret in output for output in runner.outputs)]
        finally:
            runner.close(keep=keep and bool(failed))
        self.assertEqual(leaked, [], "a key in what codex-switch printed")
        self.assertEqual(failed, [], f"{len(failed)} of {len(runs)} runs differ"
                         + (f" (homes kept in {runner.base})" if keep else ""))


if __name__ == "__main__":
    unittest.main()
