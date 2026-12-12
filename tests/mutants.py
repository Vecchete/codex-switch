#!/usr/bin/env python3
"""Breaks one guard at a time and runs the tests that must catch it. A mutant that stays green is a guard no test
holds. Run it in a test container (tests/run-mutants.sh), never on the machine itself. --root runs the mutants of the
service of root instead, whose tests run as root with CAP_SYS_ADMIN and CAP_SYS_PTRACE.

Usage: tests/mutants.py [-j JOBS] [--root] [NAME...]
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
    # LiteLLM's temporary increase of a key's budget counts until it ends; /key/info gives max_budget without it.
    ("budget-increase-ignored", "codex_switch/usage.py",
     "    return {**budget, \"max\": base + increase if lasting else base,", "    return {**budget, \"max\": base,",
     "test_switch.Budgets"),
    ("budget-increase-forever", "codex_switch/usage.py", " and ends is not None and ends > now()\n",
     " and ends is not None\n", "test_switch.Budgets"),
    ("budget-increase-unread", "codex_switch/usage.py", "        found = bool(increase) and ends is not None\n",
     "        found = False\n", "test_switch.Budgets"),
    ("budget-increase-without-its-end", "codex_switch/usage.py", "        found = bool(increase) and ends is not None\n",
     "        found = bool(increase)\n        ends = ends or now() + 86400\n", "test_switch.Budgets"),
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
     "    if daemon.restart_app_server(wait=True):\n        notes.append(\"Codex's app server restarted to take it.\")\n"
     "    sessions.keep_following(store)",
     "    if False:\n        notes.append(\"Codex's app server restarted to take it.\")\n    sessions.keep_following(store)",
     "test_switch.Switching"),
    ("nothing-follows-a-switch-by-hand", "codex_switch/ops.py",
     "        sessions.follow_in_background()\n", "", "test_sessions.CarryOn"),
    ("message-before-the-restart", "codex_switch/ops.py",
     "        if daemon.restart_app_server(wait=True):\n            notes.append(\"Codex's app server restarted to take it.\")\n"
     "        left = sessions.follow(store, reload=True)",
     "        left = sessions.follow(store, reload=True)\n        if daemon.restart_app_server(wait=True):\n"
     "            notes.append(\"Codex's app server restarted to take it.\")", "test_sessions.CarryOn"),
    ("message-for-a-thread-that-went-on", "codex_switch/sessions.py",
     "        if thread[\"turn\"] != \"limited\" or thread[\"turn_id\"] != entry.get(\"turn\"):",
     "        if False:", "test_sessions.CarryOn"),
    ("session-of-another-codex-home", "codex_switch/sessions.py",
     " and os.path.realpath(link).startswith(folder)]", "]", "test_sessions.Restart"),
    ("message-for-a-sub-agent", "codex_switch/sessions.py",
     "               if thread[\"turn\"] == \"limited\" and not thread[\"subagent\"]\n",
     "               if thread[\"turn\"] == \"limited\"\n", "test_sessions.CarryOn"),
    ("message-for-a-limit-after-the-switch", "codex_switch/sessions.py",
     "               and (thread[\"stopped_at\"] or 0) <= switched_at}", "}", "test_sessions.CarryOn"),
    ("message-twice", "codex_switch/sessions.py",
     "        for thread_id in list(done) + gone:", "        for thread_id in gone:", "test_sessions.CarryOn"),
    ("note-counts-sessions-on-the-app-server", "codex_switch/sessions.py",
     "        rollouts = held(pid)\n        if not rollouts:\n            continue\n", "        rollouts = held(pid)\n",
     "test_sessions.Note"),
    ("note-forgets-sessions-outside-tmux", "codex_switch/ops.py",
     "    if left:\n        notes.append(f\"{left} Codex session", "    if False:\n        notes.append(f\"{left} Codex session",
     "test_sessions.Note"),
    ("keys-in-a-draft", "codex_switch/sessions.py",
     "    plain = \"\".join(text for text, _dim in segments)\n",
     "    return True\n    plain = \"\".join(text for text, _dim in segments)\n", "test_sessions.Restart"),
    ("keys-while-a-turn-runs", "codex_switch/sessions.py",
     "    if thread[\"turn\"] == \"running\" or (thread[\"turn\"] is None and not thread[\"whole\"]):",
     "    if thread[\"turn\"] is None and not thread[\"whole\"]:", "test_sessions.Restart"),
    ("restart-a-session-of-the-new-account", "codex_switch/sessions.py",
     "        if session[\"start\"] is None or session[\"start\"] >= switched_at:\n            continue\n        if not _reachable(",
     "        if session[\"start\"] is None:\n            continue\n        if not _reachable(", "test_sessions.Restart"),
    ("resume-in-another-folder", "codex_switch/sessions.py",
     "        words += [\"-C\", thread[\"cwd\"]]\n", "        pass\n", "test_sessions.Restart"),
    ("second-ctrl-d-to-the-shell", "codex_switch/sessions.py",
     "    if _wait(lambda: not _alive(session[\"pid\"]), 0.4):\n        return True\n",
     "    time.sleep(0.3)\n    _tmux(socket, \"send-keys\", \"-t\", pane, \"C-d\")\n", "test_sessions.Restart"),
    ("no-second-ctrl-d", "codex_switch/sessions.py",
     "        _tmux(socket, \"send-keys\", \"-t\", pane, \"C-d\")\n    return _wait(",
     "        pass\n    return _wait(", "test_sessions.Restart"),
    ("resume-without-the-message", "codex_switch/sessions.py",
     "        words.append(CARRY_ON.replace(\"\\n\", \" \"))\n", "        pass\n", "test_sessions.Restart"),
    ("no-ctrl-u-in-tmux", "codex_switch/sessions.py",
     "        done = _tmux(socket, \"send-keys\", \"-t\", pane, \"C-u\") is not None\n", "        done = True\n",
     "test_sessions.Restart"),
    ("outside-tmux-left-with-the-service", "codex_switch/sessions.py",
     "    return remote and _shell_of(session) is not None\n", "    return False\n", "test_sessions.Outside"),
    ("ctrl-d-again-over-a-draft", "codex_switch/sessions.py",
     "    if answered.get(\"written_at\") == thread[\"written_at\"]:\n", "    if False:\n", "test_sessions.Outside"),
    ("refused-again-and-again", "codex_switch/sessions.py", "        elif not passing:\n",
     "        elif answer == \"later\":\n", "test_sessions.Outside"),
    ("note-counts-sessions-the-service-brings-back", "codex_switch/sessions.py",
     "               and not _reachable(session, in_tmux, remote))",
     "               and not _reachable(session, in_tmux, False))", "test_sessions.Outside"),
    ("service-asked-during-a-turn", "codex_switch/sessions.py",
     "    if not _foreground(session[\"pid\"]) or not _quiet(thread):\n        return \"later\"\n",
     "    if not _foreground(session[\"pid\"]):\n        return \"later\"\n", "test_sessions.Outside"),
    ("message-not-carried-outside-tmux", "codex_switch/sessions.py", "{'c' if carried else '-'}", "-",
     "test_sessions.Outside"),
    ("the-program-the-shell-cannot-find", "codex_switch/sessions.py",
     "    if path and shutil.which(\"codex\", path=path):\n        return \"codex\"\n",
     "    if True:\n        return \"codex\"\n", "test_sessions.Outside"),
    ("service-socket-never-started", "install.sh", "    systemctl enable --now codex-switch-remote.socket >/dev/null 2>&1 \\\n",
     "    true >/dev/null 2>&1 \\\n", "test_install.Root"),
    ("service-socket-not-restarted", "install.sh", "        systemctl restart codex-switch-remote.socket\n",
     "        true\n", "test_install.Root"),
    ("older-service-unsaid", "install.sh",
     "if root_differs; then\n    printf 'The codex-switch-remote service differs",
     "if false; then\n    printf 'The codex-switch-remote service differs", "test_install.Root"),
    ("check-root-misses-an-older-file", "install.sh",
     "        elif ! cmp -s \"$source\" \"$destination\"; then\n            printf 'differs: %s\\n'",
     "        elif false; then\n            printf 'differs: %s\\n'", "test_install.Root"),
    ("check-root-misses-a-stopped-socket", "install.sh",
     "    if [ \"$state\" = 0 ] && ! { systemctl is-enabled", "    if false && ! { systemctl is-enabled",
     "test_install.Root"),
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

# The service of root: each check it makes before a key, and what it types.
_KEYS, _KEYS_TESTS = "share/root/remote-keys.py", "test_remote_keys.RemoteKeys"
ROOT_MUTANTS = [(name, _KEYS, old, new, _KEYS_TESTS) for name, old, new in [
    ("keys-for-another-user", "    if found[\"uids\"] != {uid}:\n        raise Refused(\"user\")",
     "    if False:\n        raise Refused(\"user\")"),
    ("keys-for-a-pid-taken-again", "    if found is None or found[\"start\"] != start:\n        raise Refused(\"process\")",
     "    if found is None:\n        raise Refused(\"process\")"),
    ("keys-for-another-program", "    if not (found[\"name\"] == \"codex\" or found[\"name\"].startswith(\"codex-\")):",
     "    if False:"),
    ("a-thread-the-session-does-not-run", "            if match is None or match.group(1) != thread:",
     "            if match is None:"),
    ("a-sub-agents-thread", "        if source is not None and not isinstance(source, str):\n            raise Refused(\"thread\")",
     "        if False:\n            raise Refused(\"thread\")"),
    ("any-program-typed",
     "    if not printable(program) or not (program == \"codex\" or (program == runs and program.startswith(\"/\"))):",
     "    if not printable(program):"),
    ("no-job-control", " or shell[\"pgrp\"] == found[\"pgrp\"]:", ":"),
    ("keys-on-a-terminal-of-another-user", " \\\n                or info.st_uid != uid:", ":"),
    ("key-in-a-line-mode", "        if termios.tcgetattr(fd)[3] & (termios.ICANON | termios.ECHO):", "        if False:"),
    ("key-on-a-terminal-of-others", "        if users_on(found[\"tty\"], leader) != {uid}:", "        if False:"),
    ("key-in-the-background",
     "        if not in_front(session[\"pid\"], session[\"start\"], terminal, session[\"pgrp\"]):\n"
     "            raise Refused(\"foreground\")", "        if False:\n            raise Refused(\"foreground\")"),
    ("a-second-ctrl-d", "        press(fd, CTRL_D)\n",
     "        press(fd, CTRL_D)\n        time.sleep(0.5)\n        if not gone(session[\"pid\"], session[\"start\"]):\n"
     "            press(fd, CTRL_D)\n"),
    ("line-for-a-codex-that-did-not-end",
     "        if not until(lambda: gone(session[\"pid\"], session[\"start\"]), QUIT):\n            return \"later\"",
     "        if False:\n            return \"later\""),
    ("line-before-the-shell-waits", "        if not until(back, BACK, SETTLE) or users_on(", "        if users_on("),
    ("no-ctrl-u", "\"line\": CTRL_U + shlex.join(words)", "\"line\": shlex.join(words)"),
    ("resume-in-the-shells-folder", "    words += ([\"-C\", folder] if folder != here else []) + [thread]",
     "    words += [thread]"),
    ("resume-without-no-daemon", "([\"--no-daemon\"] if \"--no-daemon\" in argv[1:] else [])", "[]"),
    ("resume-without-the-message", " + ([CARRY_ON] if carry else [])", ""),
    ("no-pause-between-requests",
     "            if os.path.exists(mark) and time.time() - os.stat(mark).st_mtime < AGAIN:", "            if False:"),
]]


def run(mutant: tuple[str, str, str, str, str]) -> tuple[str, bool, str]:
    name, target, old, new, tests = mutant
    work = Path(tempfile.mkdtemp(prefix=f"mutant-{name}-"))
    try:
        for part in ("bin", "codex_switch", "share", "tests"):
            shutil.copytree(ROOT / part, work / part)
        shutil.copy2(ROOT / "install.sh", work / "install.sh")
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
    parser.add_argument("--root", action="store_true")
    parser.add_argument("names", nargs="*")
    options = parser.parse_args()
    chosen = [mutant for mutant in (ROOT_MUTANTS if options.root else MUTANTS)
              if not options.names or mutant[0] in options.names]
    survivors = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=options.j) as pool:
        for name, killed, why in pool.map(run, chosen):
            print(f"{'killed  ' if killed else 'SURVIVED'} {name}{': ' + why if why else ''}", flush=True)
            survivors += not killed
    print(f"{len(chosen) - survivors} of {len(chosen)} mutants killed")
    return 1 if survivors else 0


if __name__ == "__main__":
    sys.exit(main())
