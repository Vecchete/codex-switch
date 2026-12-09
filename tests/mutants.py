#!/usr/bin/env python3
"""Breaks one guard at a time and runs the tests that must catch it. A mutant that stays green is a guard no test
holds. Run it in a test container (tests/run-mutants.sh), never on the machine itself.

Usage: tests/mutants.py [-j JOBS] [NAME...]
"""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# (name, file, text of the file, what replaces it, the tests that must fail)
MUTANTS = [
    ("copy-back-by-active", "codex_switch/live.py",
     "    account = store.find_by_key(identity.key, state[\"active_group\"]) or store.find_by_key(identity.key)\n",
     "    account = next((found for found in store.accounts() if found[\"id\"] == store.group(state, state[\"active_group\"]).get(\"active\")), None) or store.find_by_key(identity.key)\n",
     "test_switch.CopyBack"),
    ("live-copy-of-another-group", "codex_switch/live.py",
     "    account = store.find_by_key(identity.key, state[\"active_group\"]) or store.find_by_key(identity.key)\n",
     "    account = store.find_by_key(identity.key)\n", "test_switch.Copies"),
    ("key-once-across-groups", "codex_switch/store.py",
     "        return self.find_by_key(key, None if key.startswith(\"login:\") else group)",
     "        return self.find_by_key(key)", "test_switch.Copies"),
    ("sign-in-once-per-group", "codex_switch/store.py",
     "        return self.find_by_key(key, None if key.startswith(\"login:\") else group)",
     "        return self.find_by_key(key, group)", "test_switch.Copies"),
    ("copy-moved-onto-another", "codex_switch/ops.py",
     "    if other is not None and other[\"id\"] != account[\"id\"]:\n        raise Refused(\"exists\", f\"Group",
     "    if False:\n        raise Refused(\"exists\", f\"Group", "test_switch.Copies"),
    ("carried-not-taken-back", "codex_switch/live.py",
     "        elif key in before:\n            text = with_top_value(text, key, before[key])",
     "        elif False:\n            text = with_top_value(text, key, before[key])", "test_switch.Carried"),
    ("values-before-forgotten", "codex_switch/live.py",
     "            after[key] = before[key] if key in before else top_value(text, key)",
     "            after[key] = top_value(text, key)", "test_switch.Carried"),
    ("choice-not-kept", "codex_switch/live.py",
     "        if value and value != config[key]:\n            config[key] = value",
     "        if False:\n            config[key] = value", "test_switch.Carried"),
    ("model-without-provider", "codex_switch/ops.py",
     "    if not provider:\n        raise Refused(\"invalid\", \"A model goes",
     "    if False:\n        raise Refused(\"invalid\", \"A model goes", "test_switch.Carried"),
    ("adoption-lost", "codex_switch/live.py",
     "    kind, extra = identity.kind, {}\n", "    return []\n    kind, extra = identity.kind, {}\n",
     "test_switch.Adoption"),
    ("gateway-not-recognised", "codex_switch/live.py",
     "        gateway = gateway_of(str(live.get(\"OPENAI_API_KEY\") or \"\").strip())",
     "        gateway = None", "test_switch.Adoption"),
    ("sign-in-in-codex-home", "codex_switch/signin.py",
     "        env = daemon.child_env(CODEX_HOME=str(home))", "        env = daemon.child_env()",
     "test_switch.SignIn"),
    ("sign-in-folder-left", "codex_switch/signin.py",
     "        shutil.rmtree(home, ignore_errors=True)\n        if flow.state",
     "        if flow.state", "test_switch.SignIn"),
    ("no-codex-locks", "codex_switch/files.py",
     "        for path in (codex_home() / \"auth.lock\", target.with_name(target.name + \".lock\")):",
     "        for path in ():", "test_switch.Switching"),
    ("link-replaced", "codex_switch/files.py",
     "    target = real_path(path)\n    target.parent.mkdir", "    target = path\n    target.parent.mkdir",
     "test_switch.Switching"),
    ("mode-lost", "codex_switch/files.py",
     "    file_mode = stat.S_IMODE(info.st_mode) if info else mode", "    file_mode = mode",
     "test_switch.Switching"),
    ("empty-group-taken", "codex_switch/ops.py",
     "    if not accounts:\n        raise Refused(\"empty\"", "    if False:\n        raise Refused(\"empty\"",
     "test_switch.Groups"),
    ("active-deleted", "codex_switch/ops.py",
     "    if live_id(store) == account[\"id\"]:\n        raise Refused(\"active\"",
     "    if False:\n        raise Refused(\"active\"", "test_switch.Switching"),
    ("same-key-twice", "codex_switch/ops.py",
     "        existing = store.kept_already(identity.key, group)\n        if existing is not None:\n            raise Refused(\"exists\", f\"That key",
     "        existing = None\n        if existing is not None:\n            raise Refused(\"exists\", f\"That key",
     "test_switch.Keys"),
    ("key-not-checked", "codex_switch/ops.py",
     "    \"\"\"Asks the vendor or the gateway whether it knows the key: a refusal refuses it, silence lets it in.\"\"\"\n",
     "    \"\"\"Asks the vendor or the gateway whether it knows the key: a refusal refuses it, silence lets it in.\"\"\"\n    return\n",
     "test_switch.Keys"),
    ("secret-on-the-command-line", "codex_switch/cli.py",
     "        if key == \"secret\":\n            raise Usage", "        if False:\n            raise Usage",
     "test_switch.Keys"),
    ("token-line-rewrites-the-entry", "codex_switch/live.py",
     "        body = entry.sub(lambda _match: line, body, count=1)",
     "        body = \"\\n\" + line + \"\\n\"", "test_switch.Keys"),
    ("keyring-ignored", "codex_switch/live.py",
     "    mode = storage_mode()\n    if mode == \"file\"", "    mode = \"file\"\n    if mode == \"file\"",
     "test_switch.Switching"),
    ("five-hour-ignored", "codex_switch/rotation.py",
     "        if not (_long(label) or five_hour):", "        if not _long(label):", "test_switch.Rotation"),
    ("five-hour-always", "codex_switch/rotation.py",
     "        if not (_long(label) or five_hour):", "        if False:", "test_switch.Rotation"),
    ("switch-with-room", "codex_switch/ops.py",
     "    if current is not None and rotation.room(current, found.get(current[\"id\"], {}),",
     "    if False and rotation.room(current, found.get(current[\"id\"], {}),", "test_switch.Rotation"),
    ("held-forgotten", "codex_switch/ops.py",
     "    group[\"held\"] = account[\"id\"] if by_hand and group.get(\"auto\") else None",
     "    group[\"held\"] = None", "test_switch.Rotation"),
    ("read-every-time", "codex_switch/usage.py",
     "    if refresh and every and now() >= float(reading.get(\"next\") or 0) and \\\n            now() - float(reading.get(\"at\") or 0) >= every:",
     "    if refresh and every:", "test_switch.Rotation"),
    ("renew-the-login-a-codex-renews", "codex_switch/usage.py",
     "        if active and codex_running:\n            raise CodexRenews", "        if False:\n            raise CodexRenews",
     "test_switch.Renewal"),
    ("leave-the-login-in-use-alone", "codex_switch/usage.py",
     "        if active and codex_running:\n            raise CodexRenews", "        if active:\n            raise CodexRenews",
     "test_switch.Renewal"),
    ("refresh-the-login-a-codex-renews", "codex_switch/ops.py",
     " or (account[\"id\"] == active and running):\n            continue", ":\n            continue",
     "test_switch.Renewal"),
    ("renewal-without-codex-locks", "codex_switch/usage.py",
     "        with files.CodexLocks():\n            if live.read()", "        if True:\n            if live.read()",
     "test_switch.Renewal"),
    ("renewed-tokens-kept-from-codex", "codex_switch/usage.py",
     "            live.write_auth(auth, locked=True)\n", "", "test_switch.Renewal"),
    ("renewal-of-the-login-in-use-an-error", "codex_switch/usage.py",
     "        except CodexRenews:\n            reading.update(error=None, next=now() + every)\n", "",
     "test_switch.Renewal"),
    ("refused-renewal-not-marked", "codex_switch/usage.py",
     "            account[\"signed_out\"] = now()\n", "", "test_switch.Renewal"),
    ("refresh-every-time", "codex_switch/ops.py", "REFRESH_AFTER = 7 * 86400", "REFRESH_AFTER = 0",
     "test_switch.Renewal"),
    ("app-server-not-restarted", "codex_switch/ops.py",
     "    if daemon.restart_app_server():", "    if False:", "test_switch.Switching"),
    ("renewal-of-another-account", "codex_switch/signin.py",
     "            if account.get(\"key\") != identity.key:", "            if False:", "test_switch.SignIn"),
    ("two-sign-ins", "codex_switch/signin.py",
     "    if under_way(store):\n        raise Refused(\"in-progress\"", "    if False:\n        raise Refused(\"in-progress\"",
     "test_switch.SignIn"),
    ("sign-in-never-expires", "codex_switch/signin.py",
     "        if now() > float(state.get(\"expires_at\") or 0) + 30:", "        if False:", "test_switch.SignIn"),
    ("busy-as-refused", "codex_switch/cli.py",
     "        status = 75 if refused.code == \"busy\" else 1", "        status = 1", "test_switch.Switching"),
    ("words-on-stdout", "codex_switch/cli.py",
     "    if as_json:\n        answer = {\"protocol\": PROTOCOL, \"ok\": True}",
     "    if as_json:\n        print(\"done\")\n        answer = {\"protocol\": PROTOCOL, \"ok\": True}",
     "test_switch.Envelope"),
    ("person-order-ignored", "codex_switch/store.py",
     "        if isinstance(order, list) and account[\"id\"] in order:\n            return (0, order.index(account[\"id\"]), 0.0)",
     "        if False:\n            return (0, 0, 0.0)", "test_switch.Order"),
    ("two-people-one-account", "codex_switch/identity.py",
     "        return Identity(\"login\", f\"login:{account_id}:{user}\"",
     "        return Identity(\"login\", f\"login:{account_id}\"", "test_switch.CopyBack"),
]


def run(mutant: tuple[str, str, str, str, str]) -> tuple[str, bool, str]:
    name, target, old, new, tests = mutant
    work = Path(tempfile.mkdtemp(prefix=f"mutant-{name}-"))
    try:
        for part in ("bin", "codex_switch", "tests"):
            shutil.copytree(ROOT / part, work / part)
        path = work / target
        text = path.read_text()
        if text.count(old) != 1:
            return name, False, f"the text to break is found {text.count(old)} times in {target}"
        path.write_text(text.replace(old, new))
        done = subprocess.run([sys.executable, "-m", "unittest", *tests.split()], cwd=work / "tests",
                              capture_output=True, text=True, timeout=900,
                              env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        killed = done.returncode != 0
        return name, killed, "" if killed else "its tests stay green"
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("-j", type=int, default=4)
    parser.add_argument("names", nargs="*")
    options = parser.parse_args()
    chosen = [mutant for mutant in MUTANTS if not options.names or mutant[0] in options.names]
    survivors = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=options.j) as pool:
        for name, killed, why in pool.map(run, chosen):
            print(f"{'killed  ' if killed else 'SURVIVED'} {name}{': ' + why if why else ''}", flush=True)
            survivors += not killed
    print(f"{len(chosen) - survivors} of {len(chosen)} mutants killed")
    return 1 if survivors else 0


if __name__ == "__main__":
    sys.exit(main())
