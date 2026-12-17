"""codex-switch end to end: each test runs the command in a home of its own, as a person or a program would."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import time
import unittest
from pathlib import Path

from support import ROOT, AppServer, Rig, api_key, chatgpt

GATEWAY_CONFIG = """model = "gpt-5-codex"
model_provider = "gateway"

[model_providers.gateway]
name = "Team gateway"
base_url = "{0}/v1"
experimental_bearer_token = "{1}"
wire_api = "responses"

[mcp_servers.docs]
command = "docs-server"
"""


CARRIED_CONFIG = """model = "gpt-5.5"
model_reasoning_effort = "high"

[model_providers.llm]
name = "LLM gateway"
base_url = "{0}/v1"
experimental_bearer_token = "{1}"
wire_api = "responses"
"""


OTHER_ENTRY = """
[model_providers.other]
name = "Other gateway"
base_url = "{0}/v1"
wire_api = "responses"
"""


def team(which: str) -> str:
    """A made-up gateway key of team *which*."""
    return f"team-{which}-key-" + "0" * 7


def gateway_config(url: str, which: str) -> str:
    return GATEWAY_CONFIG.format(url, team(which))


class Adoption(Rig):
    def test_the_login_codex_has_is_kept_at_the_first_run(self):
        self.set_live(chatgpt("ana@example.com"))
        listed = self.call("list")
        self.assertEqual([account["name"] for account in listed["accounts"]], ["ana"])
        account = listed["accounts"][0]
        self.assertTrue(account["active"])
        self.assertEqual((account["kind"], account["title"], account["detail"]), ("login", "ChatGPT Pro",
                                                                                   "ana@example.com"))
        self.assertEqual(listed["active"], account["id"])
        self.assertIn("kept as ana", " ".join(listed["notes"]))
        again = self.call("list")
        self.assertEqual(again["notes"], [])

    def test_an_api_key_is_kept_masked(self):
        self.set_live(api_key("sk-proj-abcdefghijklmnop1234"))
        account = self.call("list")["accounts"][0]
        self.assertEqual((account["kind"], account["detail"]), ("api-key", "sk-…1234"))
        self.assertNotIn("abcdefghijklmnop", json.dumps(self.call("list")))

    def test_a_key_a_provider_entry_carries_is_a_gateway_key(self):
        (self.codex_home / "config.toml").write_text(gateway_config("https://gw.example.com", "x"))
        self.set_live(api_key(team("x")))
        account = self.call("list")["accounts"][0]
        self.assertEqual((account["kind"], account["logo"], account["title"]), ("gateway-key", "gateway",
                                                                                "Gateway key"))
        kept = self.kept(account["name"])
        self.assertEqual((kept["provider"], kept["base_url"]), ("gateway", "https://gw.example.com/v1"))

    def test_nothing_to_keep_without_a_login(self):
        listed = self.call("list")
        self.assertEqual((listed["accounts"], listed["active"]), ([], None))


class CopyBack(Rig):
    def test_tokens_codex_renewed_go_back_to_their_account(self):
        self.set_live(chatgpt("ana@example.com"))
        self.call("list")
        self.set_live(chatgpt("ana@example.com", generation=2))
        self.call("list")
        self.assertEqual(self.kept("ana")["auth"]["tokens"]["refresh_token"], "refresh-ana-2")

    def test_a_late_write_lands_in_the_account_it_belongs_to(self):
        self.set_live(chatgpt("ana@example.com"))
        self.call("list")
        self.call("add", "--method", "api-key", "--name", "ci", "--switch", stdin="sk-proj-cikey00000000000000\n")
        self.assertEqual(self.live()["OPENAI_API_KEY"], "sk-proj-cikey00000000000000")
        # A Codex that started on ana renews its tokens and writes them after the switch.
        self.set_live(chatgpt("ana@example.com", generation=3))
        listed = self.call("list")
        self.assertEqual(self.kept("ana")["auth"]["tokens"]["refresh_token"], "refresh-ana-3")
        self.assertEqual(self.kept("ci")["auth"], api_key("sk-proj-cikey00000000000000"))
        self.assertEqual(listed["active"], self.kept("ana")["id"], "the file says ana: Codex uses ana")

    def test_two_people_of_one_workspace_are_two_accounts(self):
        self.set_live(chatgpt("ana@example.com", account="acct-team"))
        self.call("list")
        self.set_live(chatgpt("bob@example.com", account="acct-team"))
        self.assertEqual(sorted(self.accounts()), ["ana", "bob"])


class Switching(Rig):
    def setUp(self):
        super().setUp()
        self.set_live(chatgpt("ana@example.com"))
        self.call("list")
        self.set_live(chatgpt("bob@example.com", plan="plus"))
        self.call("list")

    def test_use_puts_the_account_in_auth_json(self):
        answer = self.call("use", "ana")
        self.assertTrue(answer["changed"])
        self.assertEqual(self.live()["tokens"]["refresh_token"], "refresh-ana-1")
        self.assertEqual(stat.S_IMODE(self.auth_path.stat().st_mode), 0o600)
        self.assertTrue(self.accounts()["ana"]["active"])
        self.assertFalse(self.call("use", "ana")["changed"])

    def test_a_name_alone_switches(self):
        done = self.run_switch("ana")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("ana", done.stdout)
        self.assertEqual(self.live()["tokens"]["account_id"], "acct-ana")

    def test_an_unknown_account_is_refused_and_nothing_changes(self):
        before = self.auth_path.read_bytes()
        answer = self.call("use", "carol", status=1)
        self.assertEqual(answer["error"]["code"], "not-found")
        self.assertEqual(self.auth_path.read_bytes(), before)

    def test_a_signed_out_account_is_refused(self):
        account = self.kept("ana")
        account["signed_out"] = time.time()
        (self.store / "accounts" / f"{account['id']}.json").write_text(json.dumps(account))
        self.assertEqual(self.call("use", "ana", status=1)["error"]["code"], "signed-out")

    def test_the_link_stays_and_the_file_it_names_is_written(self):
        real = self.base / "shared" / "auth.json"
        real.parent.mkdir()
        real.write_text(self.auth_path.read_text())
        real.chmod(0o640)
        self.auth_path.unlink()
        self.auth_path.symlink_to(real)
        self.call("use", "ana")
        self.assertTrue(self.auth_path.is_symlink())
        self.assertEqual(json.loads(real.read_text())["tokens"]["account_id"], "acct-ana")
        self.assertEqual(stat.S_IMODE(real.stat().st_mode), 0o640)

    def test_the_app_server_restarts_when_it_runs(self):
        (self.fake / "daemon").touch()
        self.call("use", "ana")
        self.wait_for(lambda: ["app-server", "daemon", "restart"] in self.calls())

    def test_the_app_server_is_left_alone_when_it_does_not_run(self):
        self.call("use", "ana")
        time.sleep(0.5)
        self.assertNotIn(["app-server", "daemon", "restart"], self.calls())

    def serve(self, account: dict | None) -> AppServer:
        """The app server runs, on *account*, as it started, and answers account/read."""
        (self.fake / "daemon").touch()
        if account is not None:
            (self.fake / "server-account").write_text(json.dumps(account))
        server = AppServer(self.fake)
        self.addCleanup(server.close)
        return server

    def test_the_watch_restarts_an_app_server_left_on_another_account(self):
        server = self.serve({"type": "chatgpt", "email": "ana@example.com", "account_id": "acct-ana"})
        answer = self.call("watch")
        self.assertFalse(answer["changed"])
        self.assertIn("account/read", server.methods)
        self.assertTrue((self.fake / "restarted").exists(), "the watch waits for the restart")
        self.assertIn("Codex's app server ran on another account than the one in use: it restarted to take it.",
                      answer["notes"])
        self.assertEqual(json.loads((self.fake / "server-account").read_text())["account_id"], "acct-bob")
        self.call("watch")
        self.assertEqual(self.calls().count(["app-server", "daemon", "restart"]), 1, "once on the right account")

    def test_the_e_mail_tells_the_account_when_the_server_gives_no_account_id(self):
        self.serve({"type": "chatgpt", "email": "ANA@example.com", "account_id": None})
        self.call("watch")
        self.assertIn(["app-server", "daemon", "restart"], self.calls())

    def test_an_app_server_on_the_account_in_use_is_left_alone(self):
        server = self.serve({"type": "chatgpt", "email": "bob@example.com", "account_id": "acct-bob"})
        self.assertEqual(self.call("watch")["notes"], [])
        self.assertIn("account/read", server.methods)
        self.assertNotIn(["app-server", "daemon", "restart"], self.calls())

    def test_an_app_server_signed_out_or_on_an_api_key_restarts_for_a_sign_in(self):
        self.serve(None)
        self.call("watch")
        self.assertIn(["app-server", "daemon", "restart"], self.calls())
        (self.fake / "calls").unlink()
        (self.fake / "server-account").write_text(json.dumps({"type": "apiKey"}))
        self.call("watch")
        self.assertIn(["app-server", "daemon", "restart"], self.calls())

    def test_an_app_server_that_cannot_be_asked_is_left_alone(self):
        (self.fake / "daemon").touch()
        self.call("watch")
        self.assertNotIn(["app-server", "daemon", "restart"], self.calls())

    def test_two_api_keys_look_the_same_to_the_app_server(self):
        self.set_live(api_key("sk-proj-cikey00000000000000"))
        self.serve({"type": "apiKey"})
        self.call("watch")
        self.assertNotIn(["app-server", "daemon", "restart"], self.calls())

    def test_the_restart_runs_in_a_scope_of_its_own_of_the_users_systemd(self):
        bindir = Path(self.env["PATH"].split(":")[0])
        (bindir / "systemctl").write_text("#!/bin/sh\nexit 0\n")
        (bindir / "systemd-run").write_text(
            f"#!/bin/sh\necho \"$*\" >>{self.fake}/systemd-run\n"
            "while [ \"$1\" != -- ]; do shift; done\nshift\nexec \"$@\"\n")
        for name in ("systemctl", "systemd-run"):
            (bindir / name).chmod(0o755)
        (self.fake / "daemon").touch()
        self.call("use", "ana", env={"CODEX_SWITCH_NO_TIMERS": ""})
        self.wait_for(lambda: (self.fake / "restarted").exists())
        scope = (self.fake / "systemd-run").read_text()
        self.assertTrue(scope.startswith("--user --scope "), scope)
        self.assertTrue(scope.rstrip().endswith("app-server daemon restart"), scope)

    def test_codex_writing_its_login_holds_the_switch(self):
        (self.codex_home / "auth.json.lock").touch()
        self.hold(self.codex_home / "auth.json.lock")
        before = self.auth_path.read_bytes()
        answer = self.call("use", "ana", status=75)
        self.assertEqual(answer["error"]["code"], "busy")
        self.assertEqual(self.auth_path.read_bytes(), before)

    def test_another_switch_running_answers_busy(self):
        (self.store / ".lock").touch()
        self.hold(self.store / ".lock")
        answer = self.call("use", "ana", status=75, env={"CODEX_SWITCH_LOCK_WAIT": "0.5"})
        self.assertEqual(answer["error"]["code"], "busy")

    def test_a_login_kept_in_the_keyring_is_refused(self):
        (self.codex_home / "config.toml").write_text('cli_auth_credentials_store = "keyring"\n')
        self.assertEqual(self.call("use", "ana", status=1)["error"]["code"], "unsupported")

    def test_delete_refuses_the_account_in_use_and_forgets_another(self):
        self.assertEqual(self.call("delete", "bob", status=1)["error"]["code"], "active")
        answer = self.call("delete", "ana")
        self.assertIn("Nothing was revoked", answer["message"])
        self.assertEqual(sorted(self.accounts()), ["bob"])

    def test_rename_keeps_the_id_and_refuses_a_command_word(self):
        before = self.kept("ana")["id"]
        self.call("rename", "ana", "work")
        self.assertEqual(self.kept("work")["id"], before)
        self.assertEqual(self.call("rename", "work", "list", status=1)["error"]["code"], "invalid")
        self.assertEqual(self.call("rename", "work", "bob", status=1)["error"]["code"], "exists")
        self.call("use", before)


class Keys(Rig):
    def test_a_key_comes_from_stdin_and_is_checked(self):
        answer = self.call("add", "--method", "api-key", "--name", "ci", stdin="sk-proj-goodkey0000000000\n")
        self.assertTrue(answer["changed"])
        self.assertIn(("GET", "/v1/models", "sk-proj-goodkey0000000000"), self.vendor.requests)
        self.assertIsNone(self.live(), "add never switches without --switch")

    def test_a_refused_key_is_not_kept(self):
        self.vendor.bad_keys.add("sk-proj-revoked000000000000")
        answer = self.call("add", "--method", "api-key", stdin="sk-proj-revoked000000000000\n", status=1)
        self.assertEqual(answer["error"]["code"], "refused")
        self.assertEqual(self.call("list")["accounts"], [])

    def test_a_key_that_does_not_look_right_is_refused(self):
        for bad in ("not-an-openai-key-000000", "sk-short", "sk-proj with space 0000000"):
            self.assertEqual(self.call("add", "--method", "api-key", stdin=bad + "\n", status=1)["error"]["code"],
                             "invalid")

    def test_a_key_kept_already_names_its_account(self):
        first = self.call("add", "--method", "api-key", "--name", "ci", stdin="sk-proj-goodkey0000000000\n")
        answer = self.call("add", "--method", "api-key", "--name", "ci2", stdin="sk-proj-goodkey0000000000\n",
                           status=1)
        self.assertEqual((answer["error"]["code"], answer["error"]["account"]), ("exists", first["account"]))
        checks = [request for request in self.vendor.requests if request[1] == "/v1/models"]
        self.assertEqual(len(checks), 1, "a key kept already is refused before anyone is asked")

    def test_a_secret_on_the_command_line_is_refused(self):
        self.assertEqual(self.call("add", "--method", "api-key", "--field", "secret=sk-proj-x", status=2)
                         ["error"]["code"], "usage")

    def test_renew_gives_the_key_account_its_new_key(self):
        self.call("add", "--method", "api-key", "--name", "ci", "--switch", stdin="sk-proj-oldkey00000000000\n")
        self.call("renew", "ci", stdin="sk-proj-newkey00000000000\n")
        self.assertEqual(self.live()["OPENAI_API_KEY"], "sk-proj-newkey00000000000")
        self.assertEqual(self.accounts()["ci"]["detail"], "sk-…0000")

    def test_a_gateway_key_writes_its_token_line_and_nothing_else(self):
        config = self.codex_home / "config.toml"
        config.write_text(gateway_config(self.vendor.url, "a"))
        self.set_live(api_key(team("a")))
        self.call("list")
        self.vendor.budgets[team("b")] = {"spend": 12.5, "max_budget": 50}
        self.call("add", "--method", "gateway-key", "--name", "team-b", "--field", f"base_url={self.vendor.url}/v1",
                  "--field", "provider=gateway", "--switch", stdin=team("b") + "\n")
        expected = gateway_config(self.vendor.url, "b")
        self.assertEqual(config.read_text(), expected)
        self.assertEqual(self.live(), api_key(team("b")))
        listed = self.accounts("--refresh")
        self.assertEqual(listed["team-b"]["budget"]["spent"], 12.5)
        self.call("use", "gateway")
        self.assertEqual(config.read_text(), gateway_config(self.vendor.url, "a"))

    def test_a_key_left_for_a_sign_in_or_a_key_of_another_entry_has_its_token_line_emptied(self):
        config = self.codex_home / "config.toml"
        original = gateway_config(self.vendor.url, "a") + OTHER_ENTRY.format(self.vendor.url)
        config.write_text(original)
        self.set_live(api_key(team("a")))
        self.call("list")
        self.call("add", "--method", "auth-json", stdin=json.dumps(chatgpt("ana@example.com")) + "\n")
        self.call("use", "ana")
        self.assertEqual(config.read_text(), original.replace(team("a"), ""),
                         "a session left on the entry breaks at its next request instead of spending the key")
        self.call("use", "gateway")
        self.assertEqual(config.read_text(), original, "its token back with the key")
        self.vendor.budgets[team("c")] = {"spend": 1.0, "max_budget": 50}
        self.call("add", "--method", "gateway-key", "--name", "team-c", "--field", f"base_url={self.vendor.url}/v1",
                  "--field", "provider=other", "--switch", stdin=team("c") + "\n")
        tokens = dict(re.findall(r'\[model_providers\.(\w+)\][^\[]*?experimental_bearer_token = "([^"]*)"',
                                 config.read_text()))
        self.assertEqual(tokens, {"gateway": "", "other": team("c")})

    def test_a_gateway_key_for_a_missing_entry_is_refused(self):
        answer = self.call("add", "--method", "gateway-key", "--field", "base_url=https://gw.example.com",
                           "--field", "provider=nowhere", stdin=team("z") + "\n", status=1)
        self.assertEqual(answer["error"]["code"], "not-found")


class Groups(Rig):
    def setUp(self):
        super().setUp()
        self.set_live(chatgpt("ana@example.com"))
        self.call("list")
        self.vendor.budgets["sk-proxy-a000000000000000"] = {"spend": 1.0, "max_budget": None}
        self.call("add", "--method", "gateway-key", "--name", "proxy-a", "--group", "proxy",
                  "--field", f"base_url={self.vendor.url}", stdin="sk-proxy-a000000000000000\n")

    def test_group_use_switches_to_the_group_and_back(self):
        self.call("group", "use", "proxy")
        self.assertEqual(self.live(), api_key("sk-proxy-a000000000000000"))
        self.call("group", "use", "own")
        self.assertEqual(self.live()["tokens"]["account_id"], "acct-ana")
        self.assertFalse(self.call("group", "use", "own")["changed"])

    def test_an_empty_group_is_refused_and_nothing_changes(self):
        before = self.auth_path.read_bytes()
        self.assertEqual(self.call("group", "use", "spare", status=1)["error"]["code"], "empty")
        self.assertEqual(self.auth_path.read_bytes(), before)

    def test_moving_the_account_in_use_takes_its_group_along(self):
        ana = self.kept("ana")["id"]
        self.call("group", "move", "ana", "proxy")
        groups = {group["name"]: group for group in self.call("group")["groups"]}
        self.assertTrue(groups["proxy"]["active"])
        self.assertEqual(self.call("list")["active"], ana)

    def test_list_shows_one_group_or_all(self):
        self.assertEqual([a["name"] for a in self.call("list")["accounts"]], ["ana"])
        self.assertEqual([a["name"] for a in self.call("list", "--group", "proxy")["accounts"]], ["proxy-a"])
        self.assertEqual(sorted(self.accounts()), ["ana", "proxy-a"])

    def test_a_switch_to_an_account_of_another_group_moves_the_group(self):
        answer = self.call("use", "proxy-a")
        self.assertIn("proxy is the active group", " ".join(answer["notes"]))


class Copies(Rig):
    """A key may be kept once in each group, as a gateway's key in a locked list and in the person's own."""

    def setUp(self):
        super().setUp()
        self.vendor.budgets[team("p")] = {"spend": 1.0, "max_budget": None}

    def add_key(self, group: str, name: str, which: str = "p", status: int = 0) -> dict:
        return self.call("add", "--method", "gateway-key", "--name", name, "--group", group,
                         "--field", f"base_url={self.vendor.url}", stdin=team(which) + "\n", status=status)

    def test_the_same_key_is_kept_once_in_each_group(self):
        self.assertIn("copies", self.call("protocol")["capabilities"], "a program learns it may add a copy")
        own = self.add_key("own", "llm")["account"]
        proxy = self.add_key("proxy", "llm-proxy")["account"]
        self.assertNotEqual(own, proxy)
        again = self.add_key("proxy", "llm-proxy-2", status=1)
        self.assertEqual((again["error"]["code"], again["error"]["account"]), ("exists", proxy))
        self.assertEqual(sorted(self.accounts()), ["llm", "llm-proxy"])

    def test_a_sign_in_is_kept_once(self):
        self.set_live(chatgpt("ana@example.com"))
        ana = self.call("list")["accounts"][0]["id"]
        answer = self.call("add", "--method", "auth-json", "--group", "proxy",
                           stdin=json.dumps(chatgpt("ana@example.com", generation=2)) + "\n", status=1)
        self.assertEqual((answer["error"]["code"], answer["error"]["account"]), ("exists", ana))

    def test_the_key_in_use_is_the_copy_of_the_active_group(self):
        proxy = self.add_key("proxy", "llm-proxy")["account"]
        own = self.add_key("own", "llm")["account"]
        self.call("use", "llm")
        listed = self.call("list")
        self.assertEqual((listed["group"], listed["active"]), ("own", own))
        self.call("group", "use", "proxy")
        listed = self.call("list")
        self.assertEqual((listed["group"], listed["active"]), ("proxy", proxy))
        self.call("group", "use", "own")
        self.assertEqual(self.call("list")["active"], own)

    def test_a_copy_is_never_moved_onto_another(self):
        own = self.add_key("own", "llm")["account"]
        proxy = self.add_key("proxy", "llm-proxy")["account"]
        answer = self.call("group", "move", own, "proxy", status=1)
        self.assertEqual((answer["error"]["code"], answer["error"]["account"]), ("exists", proxy))

    def test_forgetting_one_copy_keeps_the_other(self):
        self.add_key("own", "llm")
        self.add_key("proxy", "llm-proxy")
        self.call("use", "llm")
        self.call("delete", "llm-proxy")
        self.assertEqual(sorted(self.accounts()), ["llm"])
        self.assertEqual(self.live(), api_key(team("p")))

    def test_a_new_key_is_refused_only_in_a_group_that_keeps_it(self):
        self.add_key("own", "llm")
        self.add_key("proxy", "llm-proxy")
        other = self.add_key("own", "other", which="q")["account"]
        answer = self.call("renew", "llm", stdin=team("q") + "\n", status=1)
        self.assertEqual((answer["error"]["code"], answer["error"]["account"]), ("exists", other))
        self.call("renew", "llm-proxy", stdin=team("q") + "\n")
        self.assertEqual(self.kept("llm-proxy")["key"], self.kept("other")["key"])


class Carried(Rig):
    """A gateway key may carry Codex's choice of provider and model, so that a switch to it is complete."""

    def setUp(self):
        super().setUp()
        self.config = self.codex_home / "config.toml"
        self.original = CARRIED_CONFIG.format(self.vendor.url, team("p"))
        self.config.write_text(self.original)
        self.catalog = self.base / "catalog.json"
        self.catalog.write_text('{"models": []}')
        self.vendor.budgets[team("p")] = {"spend": 1.0, "max_budget": None}
        self.set_live(chatgpt("ana@example.com"))
        self.call("list")

    def add_key(self, *extra: str, group: str = "own", name: str = "llm", carry: bool = True,
                status: int = 0) -> dict:
        fields = ["--field", f"base_url={self.vendor.url}/v1", "--field", "provider=llm"]
        if carry:
            fields += ["--field", "model=gateway-model", "--field", "model_reasoning_effort=medium",
                       "--field", "plan_mode_reasoning_effort=medium", "--field", f"model_catalog_json={self.catalog}"]
        return self.call("add", "--method", "gateway-key", "--name", name, "--group", group, *fields, *extra,
                         stdin=team("p") + "\n", status=status)

    def top(self) -> dict[str, str]:
        """The top-level keys of config.toml, before its first section."""
        return dict(re.findall(r'^(\w+) = "([^"]*)"$', self.config.read_text().split("\n[", 1)[0], re.M))

    def carried(self) -> dict[str, str]:
        return {"model_provider": "llm", "model": "gateway-model", "model_reasoning_effort": "medium",
                "plan_mode_reasoning_effort": "medium", "model_catalog_json": str(self.catalog)}

    def test_a_switch_to_the_key_brings_its_provider_and_model_and_takes_them_back(self):
        self.add_key("--switch")
        self.assertEqual(self.top(), self.carried())
        self.assertEqual(self.live(), api_key(team("p")))
        self.call("use", "ana")
        self.assertEqual(self.config.read_text(), self.original.replace(team("p"), ""), "and the key's token too")
        self.assertEqual(self.live()["tokens"]["account_id"], "acct-ana")

    def test_rotation_reaches_a_key_whatever_it_serves_whole_on_its_own_values(self):
        self.add_key()
        self.assertEqual(self.accounts()["llm"]["models"], ["gateway-model"], "a key without models serves its own")
        self.vendor.windows("access-ana-1", 10, 20)
        self.call("auto", "on")
        self.vendor.windows("access-ana-1", 100, 40)
        self.assertTrue(self.call("watch", env=self.later())["changed"])
        self.assertEqual(self.top(), self.carried(), "its provider, model, efforts and catalog, as a switch by hand")
        self.assertIsNone(self.call("group")["groups"][0]["waiting"])
        self.vendor.windows("access-ana-1", 10, 40)
        self.assertTrue(self.call("watch", env=self.later(80))["changed"])
        self.assertEqual(self.config.read_text(), self.original.replace(team("p"), ""),
                         "back on the sign-in: the person's values, and no token of the key left")

    def test_a_model_picked_on_the_key_stays_with_it(self):
        self.add_key("--switch")
        self.config.write_text(self.config.read_text().replace('"gateway-model"', '"gateway-other"'))
        self.call("use", "ana")
        self.assertEqual(self.top()["model"], "gpt-5.5")
        self.call("use", "llm")
        self.assertEqual(self.top()["model"], "gateway-other")

    def test_from_key_to_key_the_values_before_stay(self):
        self.add_key("--switch")
        self.vendor.budgets[team("q")] = {"spend": 1.0, "max_budget": None}
        self.call("add", "--method", "gateway-key", "--name", "llm-2", "--field", f"base_url={self.vendor.url}/v1",
                  "--field", "provider=llm", "--field", "model=gateway-model-2", "--switch", stdin=team("q") + "\n")
        self.assertEqual(self.top(), {"model": "gateway-model-2", "model_reasoning_effort": "high",
                                      "model_provider": "llm"})
        self.call("use", "ana")
        self.assertEqual(self.config.read_text(), self.original.replace(team("p"), ""),
                         "one entry for both keys: it had llm-2's token, which goes with it")

    def test_a_model_picked_on_a_sign_in_comes_back_to_it(self):
        self.config.write_text(self.original.replace('"gpt-5.5"', '"gpt-5.5-mini"'))
        self.add_key("--switch")
        self.call("use", "ana")
        self.assertEqual(self.top(), {"model": "gpt-5.5-mini", "model_reasoning_effort": "high"})

    def test_the_copy_of_another_group_takes_nothing_along(self):
        self.add_key("--switch")
        self.add_key(group="proxy", name="llm-proxy", carry=False)
        self.call("group", "use", "proxy")
        self.assertEqual(self.config.read_text(), self.original)
        self.assertEqual(self.live(), api_key(team("p")))
        self.call("group", "use", "own")
        self.assertEqual(self.top(), self.carried())

    def test_a_model_needs_the_provider_entry_that_serves_it(self):
        answer = self.call("add", "--method", "gateway-key", "--field", f"base_url={self.vendor.url}/v1",
                           "--field", "model=gateway-model", stdin=team("p") + "\n", status=1)
        self.assertEqual(answer["error"]["code"], "invalid")
        self.assertEqual(self.config.read_text(), self.original)

    def test_a_catalog_that_is_no_file_is_refused(self):
        self.catalog.unlink()
        self.assertEqual(self.add_key(status=1)["error"]["code"], "not-found")

    def test_the_model_shows_and_programs_learn_the_fields(self):
        self.add_key()
        facts = {fact["label"]: fact.get("value") for fact in self.accounts()["llm"]["facts"]}
        self.assertEqual(facts["Model"], "gateway-model")
        method = next(found for found in self.call("protocol")["methods"] if found["id"] == "gateway-key")
        fields = {field["id"]: field for field in method["fields"]}
        for key in ("model", "model_reasoning_effort", "plan_mode_reasoning_effort", "model_catalog_json"):
            self.assertEqual((fields[key].get("optional"), fields[key].get("advanced")), (True, True), key)


class Order(Rig):
    def setUp(self):
        super().setUp()
        for key, name in (("sk-proj-k1000000000000000", "k1"), ("sk-proj-k2000000000000000", "k2")):
            self.call("add", "--method", "api-key", "--name", name, stdin=key + "\n")
        self.set_live(chatgpt("ana@example.com"))

    def test_by_kind_sign_ins_come_first(self):
        self.assertEqual([a["name"] for a in self.call("list")["accounts"]], ["ana", "k1", "k2"])

    def test_the_persons_order_and_back_to_kind(self):
        answer = self.call("order", "k2", "ana")
        self.assertEqual([a["name"] for a in self.call("list")["accounts"]], ["k2", "ana", "k1"])
        self.assertTrue(answer["changed"])
        self.assertFalse(self.call("order", "k2", "ana")["changed"])
        self.call("order", "--by-kind", "api-key")
        self.assertEqual([a["name"] for a in self.call("list")["accounts"]], ["k1", "k2", "ana"])
        self.assertEqual([a["position"] for a in self.call("list")["accounts"]], [1, 2, 3])


class Rotation(Rig):
    def setUp(self):
        super().setUp()
        self.set_live(chatgpt("ana@example.com"))
        self.call("list")
        self.set_live(chatgpt("bob@example.com"))
        self.call("list")
        self.call("use", "ana")
        self.vendor.windows("access-ana-1", 10, 20)
        self.vendor.windows("access-bob-1", 10, 20)

    def test_rotation_is_off_until_asked_and_the_5_hour_limit_counts_by_default(self):
        group = self.call("group")["groups"][0]
        self.assertEqual((group["auto"], group["five_hour"]), (False, True))
        self.vendor.windows("access-ana-1", 100, 20)
        self.assertFalse(self.call("watch")["changed"])

    def test_no_room_left_moves_on_to_the_next_account(self):
        self.call("auto", "on")
        self.vendor.windows("access-ana-1", 100, 40)
        answer = self.call("watch", env=self.later())
        self.assertTrue(answer["changed"], answer)
        self.assertEqual(self.live()["tokens"]["account_id"], "acct-bob")
        listed = self.accounts()
        self.assertEqual((listed["ana"]["room"], listed["ana"]["state"]), (False, "no-room"))
        self.assertEqual(listed["ana"]["words"], "5-hour limit reached")
        self.assertIsNotNone(listed["ana"]["until"])

    def test_a_move_of_the_watch_waits_for_the_app_server_to_restart(self):
        (self.fake / "daemon").touch()
        self.call("auto", "on")
        self.vendor.windows("access-ana-1", 100, 40)
        answer = self.call("watch", env=self.later())
        self.assertTrue(answer["changed"], answer)
        self.assertTrue((self.fake / "restarted").exists(), "restarted before the watch returned")
        self.assertIn("Codex's app server restarted to take it.", answer["notes"])

    def test_without_the_5_hour_limit_only_the_week_counts(self):
        self.call("auto", "on")
        self.call("auto", "5-hour", "off")
        self.vendor.windows("access-ana-1", 100, 40)
        self.assertFalse(self.call("watch", env=self.later(40))["changed"])
        self.vendor.windows("access-ana-1", 100, 100)
        self.assertTrue(self.call("watch", env=self.later(80))["changed"])

    def test_with_room_on_the_account_in_use_nothing_moves(self):
        self.call("auto", "on")
        self.assertFalse(self.call("watch")["changed"])
        self.assertEqual(self.live()["tokens"]["account_id"], "acct-ana")

    def test_rotation_keeps_to_the_first_account_with_room_in_the_order(self):
        self.call("order", "bob", "ana")
        self.assertEqual(self.live()["tokens"]["account_id"], "acct-ana", "with rotation off an order moves nothing")
        self.assertTrue(self.call("auto", "on")["changed"])
        self.assertEqual(self.live()["tokens"]["account_id"], "acct-bob", "rotation on goes to the first at once")
        self.vendor.windows("access-bob-1", 100, 40)
        self.assertTrue(self.call("watch", env=self.later())["changed"])
        self.assertEqual(self.live()["tokens"]["account_id"], "acct-ana")
        self.vendor.windows("access-bob-1", 10, 40)
        self.assertTrue(self.call("watch", env=self.later(80))["changed"], "back to bob once it has room again")
        self.assertEqual(self.live()["tokens"]["account_id"], "acct-bob")

    def test_by_kind_the_account_in_use_stays_while_it_has_room(self):
        self.call("auto", "on")
        self.vendor.windows("access-ana-1", 100, 40)
        self.assertTrue(self.call("watch", env=self.later())["changed"])
        self.vendor.windows("access-ana-1", 10, 40)
        self.assertFalse(self.call("watch", env=self.later(80))["changed"], "bob has room: a sign-in as ana is")
        self.assertEqual(self.live()["tokens"]["account_id"], "acct-bob")

    def test_no_account_with_room_stays_where_it_is(self):
        self.call("auto", "on")
        self.vendor.windows("access-ana-1", 100, 40)
        self.vendor.windows("access-bob-1", 100, 40)
        answer = self.call("watch", env=self.later())
        self.assertFalse(answer["changed"])
        self.assertEqual(self.live()["tokens"]["account_id"], "acct-ana")

    def test_a_switch_by_hand_turns_rotation_off_and_says_so(self):
        self.call("auto", "on")
        answer = self.call("use", "bob")
        self.assertIn("Rotation is off now in group own, since you chose bob yourself.", answer["notes"])
        self.assertFalse(self.call("group")["groups"][0]["auto"])
        self.assertIsNone(self.call("list")["held"])
        self.vendor.windows("access-bob-1", 100, 40)
        self.assertFalse(self.call("watch", env=self.later())["changed"], "rotation stays off")
        self.assertEqual(self.call("use", "bob")["notes"], [], "said once, when it turned off")
        done = self.run_switch("ana")
        self.assertNotIn("Rotation is off now", done.stdout, "rotation was off already")

    def test_the_vendor_is_read_no_more_often_than_its_rule(self):
        self.call("list", "--refresh")
        self.call("list", "--refresh")
        reads = [request for request in self.vendor.requests if request[1].endswith("/wham/usage")]
        self.assertEqual(len(reads), 2, "one reading per account")


class Budgets(Rig):
    """A gateway key's budget with the temporary increase LiteLLM adds to it until a set time, which /key/info gives in
    the key's metadata beside a max_budget without it."""

    def setUp(self):
        super().setUp()
        self.set_live(chatgpt("ana@example.com"))
        self.call("list")
        for which in ("a", "b"):
            self.vendor.budgets[team(which)] = {"spend": 1.0, "max_budget": 50}
            self.call("add", "--method", "gateway-key", "--name", f"key-{which}", "--group", "proxy",
                      "--field", f"base_url={self.vendor.url}", stdin=team(which) + "\n")

    def spent(self, which: str, *, increase: float | None = None, ends_in: float = 86400) -> None:
        """Key *which* past its budget of 50, with an increase that ends in *ends_in* seconds, in UTC without a zone."""
        info: dict = {"spend": 75.0, "max_budget": 50, "budget_reset_at": "2099-01-01T00:00:00+00:00"}
        if increase is not None:
            info["metadata"] = {"temp_budget_increase": increase, "temp_budget_expiry": time.strftime(
                "%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() + ends_in))}
        self.vendor.budgets[team(which)] = info

    def key_a(self, *args: str, env: dict[str, str] | None = None) -> dict:
        return next(account for account in self.call("list", "--all-groups", *args, env=env)["accounts"]
                    if account["name"] == "key-a")

    def test_an_increase_counts_while_it_lasts(self):
        self.spent("a", increase=50)
        listed = self.key_a("--refresh")
        self.assertEqual((listed["room"], listed["state"], listed["words"]), (True, "ok", None))
        self.assertEqual((listed["budget"]["spent"], listed["budget"]["max"], listed["budget"]["increase"]),
                         (75.0, 100.0, 50.0))
        self.assertAlmostEqual(listed["budget"]["increase_ends_at"], time.time() + 86400, delta=60)
        self.assertIn("$75.00 of $100.00", self.run_switch("list", "--group", "proxy").stdout)

    def test_once_the_increase_ends_the_budget_alone_counts(self):
        self.spent("a", increase=50, ends_in=30)
        self.assertTrue(self.key_a("--refresh")["room"])
        listed = self.key_a(env=self.later(40))
        self.assertEqual((listed["room"], listed["state"], listed["words"]), (False, "no-room", "Over its budget"))
        self.assertEqual((listed["budget"]["max"], listed["budget"]["increase"], listed["budget"]["increase_ends_at"]),
                         (50.0, 0.0, None))

    def test_an_increase_already_over_or_without_its_end_counts_not(self):
        self.spent("a", increase=50, ends_in=-60)
        listed = self.key_a("--refresh")
        self.assertEqual((listed["room"], listed["budget"]["max"]), (False, 50.0))
        self.vendor.budgets[team("a")]["metadata"] = {"temp_budget_increase": 50}
        listed = self.key_a("--refresh", env=self.later(120))
        self.assertEqual((listed["room"], listed["budget"]["max"]), (False, 50.0))

    def test_rotation_keeps_a_key_with_an_increase_and_leaves_it_once_over(self):
        self.call("group", "use", "proxy")
        self.call("auto", "on")
        self.spent("a", increase=50, ends_in=60)
        self.assertFalse(self.call("watch", env=self.later())["changed"])
        self.assertEqual(self.live(), api_key(team("a")))
        answer = self.call("watch", env=self.later(130))
        self.assertTrue(answer["changed"], answer)
        self.assertEqual(self.live(), api_key(team("b")))


MODEL_SETS_CONFIG = """[model_providers.llm]
name = "LLM gateway"
base_url = "{0}/v1"
wire_api = "responses"
"""
TERRA, SOL, LUNA = "openai/gpt-6.1-terra", "openai/gpt-6.2-sol", "openai/gpt-6-luna"
HYDROGEN = "vertex_ai/gemini-4-hydrogen"
EVERY = [SOL, TERRA, LUNA, HYDROGEN]


class ModelSets(Rig):
    """A group is a list: rotation uses its first account with room, whatever models it serves, and starts that
    account's own model there, as a switch by hand to it does (dev-ai's model sets, R8'). A switch by hand turns
    rotation off. The model a key gives is the default of new sessions: one set while the key is in use applies at
    once, and moves nothing else."""

    def setUp(self):
        super().setUp()
        self.config = self.codex_home / "config.toml"
        self.config.write_text(MODEL_SETS_CONFIG.format(self.vendor.url))
        for which, default, served in (("1", TERRA, EVERY), ("2", HYDROGEN, EVERY), ("3", SOL, [SOL, LUNA])):
            self.vendor.budgets[team(which)] = {"spend": 1.0, "max_budget": 50}
            self.call("add", "--method", "gateway-key", "--name", f"team{which}", "--group", "proxy",
                      "--field", f"base_url={self.vendor.url}/v1", "--field", "provider=llm",
                      "--field", f"model={default}", stdin=team(which) + "\n")
            self.call("set", f"team{which}", "--field", f"models={json.dumps(served)}")
        self.call("group", "use", "proxy")

    def model(self) -> str | None:
        found = re.search(r'^model = "([^"]*)"$', self.config.read_text().split("\n[", 1)[0], re.M)
        return found.group(1) if found else None

    def spend(self, which: str) -> None:
        self.vendor.budgets[team(which)] = {"spend": 60.0, "max_budget": 50}

    def group(self) -> dict:
        return next(group for group in self.call("group")["groups"] if group["name"] == "proxy")

    def ids(self) -> dict[str, str]:
        return {name: account["id"] for name, account in self.accounts().items()}

    def in_use(self) -> str:
        return {ident: name for name, ident in self.ids().items()}[self.call("list")["active"]]

    def test_list_gives_no_model_of_a_list_and_waits_for_nothing(self):
        group, listed = self.group(), self.accounts()
        self.assertFalse({"model", "model_resolved", "serving"} & set(group), group)
        self.assertIsNone(group["waiting"])
        self.assertEqual((listed["team3"]["default_model"], listed["team3"]["models"]), (SOL, [SOL, LUNA]))
        self.assertEqual((self.in_use(), self.model()), ("team1", TERRA), "a group used: its first key on its model")
        capabilities = set(self.call("protocol")["capabilities"])
        self.assertTrue({"set", "session-models", "owns-models", "auto-now", "dry-run"} <= capabilities, capabilities)
        self.assertNotIn("model-set", capabilities)

    def test_rotation_starts_the_own_model_of_the_next_key(self):
        self.call("auto", "on", "--now")
        self.spend("1")
        answer = self.call("watch", env=self.later(70))
        self.assertTrue(answer["changed"], answer)
        self.assertEqual((self.in_use(), self.model()), ("team2", HYDROGEN), "team2's own model, not Terra")

    def test_rotation_goes_to_the_next_key_with_room_whatever_it_serves_and_waits_when_none_has(self):
        self.call("auto", "on", "--now")
        self.spend("1")
        self.spend("2")
        self.assertTrue(self.call("watch", env=self.later(70))["changed"])
        self.assertEqual((self.in_use(), self.model(), self.group()["waiting"]), ("team3", SOL, None))
        self.spend("3")
        answer = self.call("watch", env=self.later(140))
        self.assertFalse(answer["changed"])
        self.assertEqual(answer["message"], "No account of group proxy has room now.")
        self.assertEqual((self.in_use(), self.model(), self.group()["waiting"]), ("team3", SOL, ""))
        self.call("use", "team3")
        self.assertIsNone(self.group()["waiting"], "rotation off waits for nothing")

    def test_a_switch_by_hand_starts_the_key_own_model_and_turns_rotation_off(self):
        self.call("auto", "on", "--now")
        answer = self.call("use", "team3")
        self.assertIn("Rotation is off now in group proxy, since you chose team3 yourself.", answer["notes"])
        self.assertEqual((self.in_use(), self.model(), self.group()["auto"]), ("team3", SOL, False))

    def test_rotation_turned_on_goes_at_once_to_the_first_with_room_and_nowhere_else(self):
        self.call("use", "team3")
        self.assertTrue(self.call("auto", "on", "--now")["changed"])
        self.assertEqual((self.in_use(), self.model()), ("team1", TERRA))
        self.call("use", "team2")
        self.assertEqual(self.model(), HYDROGEN)
        self.spend("1")
        self.call("list", "--refresh", env=self.later(70))
        self.assertTrue(self.call("auto", "on", "--now")["changed"])
        self.assertEqual((self.in_use(), self.model()), ("team2", HYDROGEN), "where Codex stays nothing changes")
        self.assertEqual(self.call("auto", "on", status=0)["changed"], False)
        self.assertEqual(self.call("auto", "off", "--now", status=2)["error"]["code"], "usage")

    def test_a_new_first_key_takes_codex_at_once_with_rotation_on_alone(self):
        self.call("order", "--group", "proxy", "team3")
        self.assertEqual((self.in_use(), self.model()), ("team1", TERRA), "rotation off: nothing moves")
        self.call("order", "--group", "proxy", "team1")
        self.call("auto", "on", "--now")
        self.call("order", "--group", "proxy", "team2")
        self.assertEqual((self.in_use(), self.model()), ("team2", HYDROGEN))
        self.call("order", "--group", "proxy", "team3")
        self.assertEqual((self.in_use(), self.model()), ("team3", SOL))

    def test_a_new_model_of_the_key_in_use_applies_at_once_and_another_key_waits_for_its_use(self):
        self.call("auto", "on", "--now")
        self.call("set", "team1", "--field", f"default_model={LUNA}")
        self.assertEqual((self.in_use(), self.model()), ("team1", LUNA))
        self.spend("1")
        self.call("watch", env=self.later(70))
        self.assertEqual((self.in_use(), self.model()), ("team2", HYDROGEN))
        self.call("set", "team1", "--field", f"default_model={SOL}")
        self.assertEqual((self.in_use(), self.model()), ("team2", HYDROGEN), "another key's model counts at its use")

    def test_a_new_model_of_the_key_used_by_hand_applies_at_once(self):
        self.call("use", "team3")
        self.call("set", "team3", "--field", f"default_model={LUNA}")
        self.assertEqual(self.model(), LUNA)
        self.call("set", "team3", "--field", "default_model=")
        self.assertIsNone(self.model(), "its own model taken away: the person's, none here")
        self.assertIsNone(self.accounts()["team3"]["default_model"])

    def test_a_new_model_of_the_key_rotation_runs_applies_at_once_too(self):
        self.call("auto", "on", "--now")
        self.spend("1")
        self.call("watch", env=self.later(70))
        self.call("set", "team2", "--field", f"default_model={LUNA}")
        self.assertEqual((self.in_use(), self.model()), ("team2", LUNA))
        self.call("set", "team2", "--field", f"models={json.dumps([LUNA, HYDROGEN])}")
        self.assertEqual((self.in_use(), self.model()), ("team2", LUNA), "the models it serves change no model")

    def test_a_new_secret_of_the_key_in_use_keeps_the_model_codex_runs(self):
        self.call("auto", "on", "--now")
        self.spend("1")
        self.call("watch", env=self.later(70))
        self.vendor.budgets[team("5")] = {"spend": 1.0, "max_budget": 50}
        self.call("renew", "team2", stdin=team("5") + "\n")
        self.assertEqual((self.in_use(), self.model()), ("team2", HYDROGEN), "the new key alone")
        self.assertEqual(self.live(), api_key(team("5")))

    def test_a_model_picked_on_a_key_becomes_its_own(self):
        self.call("auto", "on", "--now")
        self.spend("1")
        self.call("watch", env=self.later(70))
        self.call("list")
        self.assertEqual(self.kept("team2")["config"]["model"], HYDROGEN)
        self.config.write_text(self.config.read_text().replace(f'"{HYDROGEN}"', f'"{TERRA}"'))
        self.call("list")
        self.assertEqual(self.kept("team2")["config"]["model"], TERRA,
                         "the person's pick is team2's own now, though Codex ran Terra on team1 before")

    def test_what_an_earlier_rotation_wrote_is_no_pick_and_a_new_secret_keeps_it(self):
        self.call("auto", "on", "--now")
        self.spend("1")
        self.call("watch", env=self.later(70))
        # An earlier codex-switch wrote its list's model on team2, another than team2's own.
        self.config.write_text(self.config.read_text().replace(f'"{HYDROGEN}"', f'"{TERRA}"'))
        state = json.loads((self.store / "state.json").read_text())
        state["model_written"] = TERRA
        (self.store / "state.json").write_text(json.dumps(state))
        self.call("list")
        self.assertEqual(self.kept("team2")["config"]["model"], HYDROGEN, "that rotation's Terra is no pick")
        self.vendor.budgets[team("5")] = {"spend": 1.0, "max_budget": 50}
        self.call("renew", "team2", stdin=team("5") + "\n")
        self.assertEqual(self.model(), TERRA, "a new secret changes nothing else")
        self.call("use", "team2")
        self.assertEqual(self.model(), HYDROGEN, "a switch: team2's own")
        self.config.write_text(self.config.read_text().replace(f'"{HYDROGEN}"', f'"{TERRA}"'))
        self.call("list")
        self.assertEqual(self.kept("team2")["config"]["model"], TERRA, "Terra picked now is a pick")

    def test_set_changes_a_key_model_fields_alone(self):
        for field in ("base_url=https://elsewhere.example.com", "provider=other", "models=not-json", "models=[1]",
                      "model_reasoning_effort=Very High"):
            self.assertEqual(self.call("set", "team1", "--field", field, status=1)["error"]["code"], "invalid", field)
        self.assertEqual(self.call("set", "team1", "--field", "secret=x", status=2)["error"]["code"], "usage")
        self.assertEqual(self.call("set", "team1", status=2)["error"]["code"], "usage")
        self.call("add", "--method", "auth-json", "--group", "own", stdin=json.dumps(chatgpt("ana@example.com")) + "\n")
        for field in (f"default_model={SOL}", f"models={json.dumps([SOL])}"):
            answer = self.call("set", "ana", "--field", field, status=1)
            self.assertEqual(answer["error"]["code"], "invalid",
                             "a sign-in takes a default_model alone, and none of a gateway's")
        self.vendor.budgets[team("4")] = {"spend": 1.0, "max_budget": 50}
        self.call("add", "--method", "gateway-key", "--name", "bare", "--group", "own",
                  "--field", f"base_url={self.vendor.url}/v1", stdin=team("4") + "\n")
        answer = self.call("set", "bare", "--field", f"default_model={SOL}", status=1)
        self.assertEqual(answer["error"]["code"], "invalid", "a model goes with its provider entry")
        self.assertTrue(self.call("set", "bare", "--field", f"models={json.dumps([SOL])}")["changed"])
        self.assertFalse(self.call("set", "bare", "--field", f"models={json.dumps([SOL])}")["changed"])
        self.assertEqual(self.accounts()["bare"]["models"], [SOL])
        self.call("set", "bare", "--field", "models=")
        self.assertEqual(self.accounts()["bare"]["models"], ["openai"], "a key that names nothing")

    def test_a_dry_run_says_what_it_would_do_and_changes_nothing(self):
        self.call("auto", "on", "--now")
        before = (self.config.read_bytes(), (self.store / "state.json").read_bytes(), self.auth_path.read_bytes())
        ids = self.ids()
        use = self.call("use", "team3", "--dry-run")
        self.assertEqual((use["changed"], use["would"]["account"], use["would"]["model"], use["would"]["rotation"],
                          use["would"]["switch"]), (False, ids["team3"], SOL, False, True))
        self.assertIsInstance(use["would"]["sessions"], list)
        self.assertIn("Rotation is off now in group proxy, since you chose team3 yourself.", use["notes"])
        order = self.call("order", "--group", "proxy", "team3", "--dry-run")
        self.assertEqual((order["would"]["account"], order["would"]["model"]), (ids["team3"], SOL))
        self.assertEqual(order["order"], [ids["team3"], ids["team1"], ids["team2"]])
        default = self.call("set", "team1", "--field", f"default_model={LUNA}", "--dry-run")
        self.assertEqual((default["would"]["account"], default["would"]["model"]), (ids["team1"], LUNA))
        self.assertEqual(self.call("auto", "on", "--now", "--dry-run")["would"]["model"], TERRA)
        self.assertEqual((self.config.read_bytes(), (self.store / "state.json").read_bytes(),
                          self.auth_path.read_bytes()), before)
        self.assertEqual(self.call("list", "--dry-run", status=2)["error"]["code"], "usage")
        done = self.run_switch("use", "team3", "--dry-run")
        self.assertIn("Codex would use team3, on openai/gpt-6.2-sol, rotation off.", done.stdout)


class CodexCatalog(Rig):
    """A sign-in runs the person's own model, else Codex's own default, the first model of Codex's catalog; rotation
    starts it there as a switch by hand does."""

    def setUp(self):
        super().setUp()
        self.config = self.codex_home / "config.toml"
        self.config.write_text(MODEL_SETS_CONFIG.format(self.vendor.url))
        (self.codex_home / "models_cache.json").write_text(json.dumps({"models": [
            {"slug": "gpt-6.1-terra", "priority": 4, "visibility": "list"},
            {"slug": "gpt-6.2-sol", "priority": 2, "visibility": "list"},
            {"slug": "gpt-hidden", "priority": 1, "visibility": "hide"}]}))
        self.set_live(chatgpt("ana@example.com"))
        self.call("list")
        self.vendor.budgets[team("1")] = {"spend": 1.0, "max_budget": 50}
        self.call("add", "--method", "gateway-key", "--name", "team1", "--field", f"base_url={self.vendor.url}/v1",
                  "--field", "provider=llm", "--field", f"model={TERRA}", stdin=team("1") + "\n")
        self.call("set", "team1", "--field", f"models={json.dumps([SOL, TERRA])}")
        self.vendor.windows("access-ana-1", 10, 20)

    def model(self) -> str | None:
        found = re.search(r'^model = "([^"]*)"$', self.config.read_text().split("\n[", 1)[0], re.M)
        return found.group(1) if found else None

    def test_codex_own_default_is_the_first_model_its_catalog_lists(self):
        self.call("set", "team1", "--field", f"default_model={SOL}")
        self.assertEqual(self.call("use", "team1")["message"], "Codex uses team1 from its next session.",
                         "Sol, listed first by priority, hidden models left out: Codex ran it on the sign-in already")

    def test_rotation_starts_the_own_model_of_each_account(self):
        self.assertEqual(self.accounts()["ana"]["models"], ["gpt-6.2-sol", "gpt-6.1-terra"], "Codex's catalog")
        self.call("auto", "on", "--now")
        self.assertIsNone(self.model(), "on the sign-in, Codex's own default, nothing written")
        self.vendor.windows("access-ana-1", 100, 40)
        self.assertTrue(self.call("watch", env=self.later())["changed"])
        self.assertEqual(self.model(), TERRA, "the key's own model")
        self.vendor.windows("access-ana-1", 10, 40)
        self.assertTrue(self.call("watch", env=self.later(80))["changed"])
        self.assertIsNone(self.model(), "back on the sign-in: Codex's own default, nothing written")

    def test_a_sign_in_again_keeps_the_model_codex_runs(self):
        self.config.write_text('model = "gpt-6.1-terra"\n' + self.config.read_text())
        self.call("list")
        self.call("use", "team1")
        self.call("order", "team1", "ana")
        self.call("auto", "on", "--now")
        self.vendor.budgets[team("1")] = {"spend": 60.0, "max_budget": 50}
        self.assertTrue(self.call("watch", env=self.later(70))["changed"])
        self.assertEqual(self.model(), "gpt-6.1-terra", "the person's own model on their sign-in")
        flow = self.call("login", "start", "--renew", "ana")["flow"]
        self.wait_for(lambda: self.call("login", "state", flow["id"])["flow"]["state"] == "device-code")
        (self.fake / "approve").write_text("ana@example.com")
        self.wait_for(lambda: self.call("login", "state", flow["id"])["flow"]["state"] == "done")
        self.assertEqual(self.model(), "gpt-6.1-terra")

    def test_what_an_earlier_rotation_wrote_on_a_sign_in_stays_till_a_switch_and_a_pick_is_the_persons(self):
        # An earlier codex-switch wrote its list's model on the sign-in, the person's none kept aside.
        self.config.write_text('model = "gpt-6.2-sol"\n' + self.config.read_text())
        state = json.loads((self.store / "state.json").read_text())
        state.update(config_before={"model": None}, model_written="gpt-6.2-sol")
        (self.store / "state.json").write_text(json.dumps(state))
        flow = self.call("login", "start", "--renew", "ana")["flow"]
        self.wait_for(lambda: self.call("login", "state", flow["id"])["flow"]["state"] == "device-code")
        (self.fake / "approve").write_text("ana@example.com")
        self.wait_for(lambda: self.call("login", "state", flow["id"])["flow"]["state"] == "done")
        self.assertEqual(self.model(), "gpt-6.2-sol", "a sign-in again changes nothing else")
        self.config.write_text(self.config.read_text().replace('"gpt-6.2-sol"', '"gpt-6.1-terra"'))
        self.call("list")
        self.call("use", "team1")
        self.call("use", "ana")
        self.assertEqual(self.model(), "gpt-6.1-terra", "the person's pick on the sign-in is their own")

    def test_a_model_picked_on_a_sign_in_is_the_persons_and_rotation_starts_it_there(self):
        self.call("use", "team1")
        self.call("order", "team1", "ana")
        self.call("auto", "on", "--now")
        self.assertEqual(self.model(), TERRA)
        self.vendor.budgets[team("1")] = {"spend": 60.0, "max_budget": 50}
        self.assertTrue(self.call("watch", env=self.later(70))["changed"])
        self.assertIsNone(self.model())
        self.config.write_text('model = "gpt-6.2-sol"\n' + self.config.read_text())
        self.call("list")
        self.vendor.budgets[team("1")] = {"spend": 1.0, "max_budget": 50}
        self.call("use", "team1")
        self.call("use", "ana")
        self.assertEqual(self.model(), "gpt-6.2-sol", "the model picked on the sign-in is the person's own")
        self.call("list", "--refresh", env=self.later(140))
        self.call("auto", "on", "--now")
        self.assertEqual(self.model(), TERRA, "team1 first with room again: its own model")
        self.vendor.budgets[team("1")] = {"spend": 60.0, "max_budget": 50}
        self.assertTrue(self.call("watch", env=self.later(210))["changed"])
        self.assertEqual(self.model(), "gpt-6.2-sol", "and the person's own back on their sign-in")


class AccountModels(Rig):
    """Every account has a default model of its own, the one a session opened while it is in use starts with: a key's,
    or the one set on a sign-in, a model of Codex's catalog. A switch to the account, by hand or by rotation, writes
    it, else the person's own; running sessions are never moved."""

    def setUp(self):
        super().setUp()
        self.config = self.codex_home / "config.toml"
        self.config.write_text(MODEL_SETS_CONFIG.format(self.vendor.url))
        (self.codex_home / "models_cache.json").write_text(json.dumps({"models": [
            {"slug": "gpt-6.2-sol", "priority": 1, "visibility": "list"},
            {"slug": "gpt-6.1-terra", "priority": 2, "visibility": "list"}]}))
        self.set_live(chatgpt("ana@example.com"))
        self.call("list")
        self.vendor.windows("access-ana-1", 10, 20)
        self.vendor.budgets[team("1")] = {"spend": 1.0, "max_budget": 50}
        self.call("add", "--method", "gateway-key", "--name", "team1", "--field", f"base_url={self.vendor.url}/v1",
                  "--field", "provider=llm", "--field", f"model={TERRA}", stdin=team("1") + "\n")
        self.call("set", "team1", "--field", f"models={json.dumps([SOL, TERRA])}")

    def model(self) -> str | None:
        found = re.search(r'^model = "([^"]*)"$', self.config.read_text().split("\n[", 1)[0], re.M)
        return found.group(1) if found else None

    def test_list_gives_each_account_its_models_its_default_and_what_a_session_starts(self):
        listed = self.accounts()
        self.assertEqual((listed["ana"]["models"], listed["ana"]["default_model"], listed["ana"]["starts"]),
                         (["gpt-6.2-sol", "gpt-6.1-terra"], None, "gpt-6.2-sol"), "Codex's catalog, and its default")
        self.assertEqual((listed["team1"]["models"], listed["team1"]["default_model"], listed["team1"]["starts"]),
                         ([SOL, TERRA], TERRA, TERRA))
        self.assertIn("account-models", self.call("protocol")["capabilities"])
        self.config.write_text('model = "gpt-6.1-terra"\n' + self.config.read_text())
        self.assertEqual((self.accounts()["ana"]["starts"], self.accounts()["team1"]["starts"]),
                         ("gpt-6.1-terra", TERRA), "the person's own model, where the account has none")

    def test_a_default_set_on_a_sign_in_applies_at_once_and_at_each_switch_to_it(self):
        answer = self.call("set", "ana", "--field", "default_model=gpt-6.1-terra")
        self.assertEqual((answer["message"], self.model()), ("Codex uses gpt-6.1-terra from its next session.",
                                                            "gpt-6.1-terra"))
        self.assertEqual((self.accounts()["ana"]["default_model"], self.accounts()["ana"]["starts"]),
                         ("gpt-6.1-terra", "gpt-6.1-terra"))
        self.assertEqual(self.call("set", "ana", "--field", "default_model=gpt-6.9-nova", status=1)["error"]["code"],
                         "invalid", "a model outside the account's models")
        self.call("use", "team1")
        self.assertEqual(self.model(), TERRA)
        self.call("order", "team1", "ana")
        self.call("auto", "on", "--now")
        self.vendor.budgets[team("1")] = {"spend": 60.0, "max_budget": 50}
        self.assertTrue(self.call("watch", env=self.later(70))["changed"])
        self.assertEqual(self.model(), "gpt-6.1-terra", "rotation writes the default of the account it goes to")
        self.call("set", "ana", "--field", "default_model=")
        self.assertEqual((self.model(), self.accounts()["ana"]["default_model"]), (None, None),
                         "taken away: the person's own, none here")

    def test_a_pick_on_a_sign_in_with_a_default_becomes_that_default_which_a_new_login_keeps(self):
        self.call("set", "ana", "--field", "default_model=gpt-6.1-terra")
        self.config.write_text(self.config.read_text().replace('"gpt-6.1-terra"', '"gpt-6.2-sol"'))
        self.call("list")
        self.assertEqual(self.kept("ana")["default_model"], "gpt-6.2-sol", "the person's pick is ana's default now")
        login = chatgpt("ana@example.com", generation=2)
        self.set_live(login)
        self.call("list")
        self.assertEqual((self.kept("ana")["auth"], self.kept("ana")["default_model"]), (login, "gpt-6.2-sol"),
                         "the login saved again, its default kept")
        self.call("use", "team1")
        self.call("use", "ana")
        self.assertEqual(self.model(), "gpt-6.2-sol")


class Efforts(Rig):
    """A move of rotation starts the account's own model and efforts, as a switch by hand to it does: a key's, else
    the person's own. That account's provider and catalog come with it."""

    def setUp(self):
        super().setUp()
        self.config = self.codex_home / "config.toml"
        self.config.write_text(MODEL_SETS_CONFIG.format(self.vendor.url))
        self.catalog = self.base / "catalog.json"
        self.catalog.write_text(json.dumps({"models": [{"slug": TERRA}]}))

    def add_key(self, which: str, model: str, efforts: tuple[str, str], catalog: bool = False,
                group: str = "proxy") -> None:
        self.vendor.budgets[team(which)] = {"spend": 1.0, "max_budget": 50}
        fields = ["--field", f"base_url={self.vendor.url}/v1", "--field", "provider=llm", "--field", f"model={model}",
                  "--field", f"model_reasoning_effort={efforts[0]}",
                  "--field", f"plan_mode_reasoning_effort={efforts[1]}"]
        if catalog:
            fields += ["--field", f"model_catalog_json={self.catalog}"]
        self.call("add", "--method", "gateway-key", "--name", f"team{which}", "--group", group, *fields,
                  stdin=team(which) + "\n")
        self.call("set", f"team{which}", "--field", f"models={json.dumps(EVERY)}")

    def top(self) -> dict[str, str]:
        return dict(re.findall(r'^(\w+) = "([^"]*)"$', self.config.read_text().split("\n[", 1)[0], re.M))

    def spend(self, which: str) -> None:
        self.vendor.budgets[team(which)] = {"spend": 60.0, "max_budget": 50}

    def test_a_move_starts_the_key_own_model_and_efforts(self):
        self.add_key("1", TERRA, ("xhigh", "high"), catalog=True)
        self.add_key("2", HYDROGEN, ("low", "low"))
        self.call("group", "use", "proxy")
        self.call("auto", "on", "--now")
        self.assertEqual(self.top(), {"model": TERRA, "model_provider": "llm", "model_reasoning_effort": "xhigh",
                                      "plan_mode_reasoning_effort": "high", "model_catalog_json": str(self.catalog)})
        self.spend("1")
        self.assertTrue(self.call("watch", env=self.later(70))["changed"])
        self.assertEqual(self.top(), {"model": HYDROGEN, "model_provider": "llm", "model_reasoning_effort": "low",
                                      "plan_mode_reasoning_effort": "low"},
                         "team2's own model and efforts, and no catalog of team1's")

    def test_efforts_an_earlier_rotation_lent_are_no_pick(self):
        self.add_key("1", TERRA, ("xhigh", "high"), catalog=True)
        self.add_key("2", HYDROGEN, ("low", "low"))
        self.call("group", "use", "proxy")
        self.call("use", "team2")
        # An earlier codex-switch lent team2 the efforts of its list's first key.
        self.config.write_text(self.config.read_text().replace('model_reasoning_effort = "low"',
                                                               'model_reasoning_effort = "xhigh"'))
        state = json.loads((self.store / "state.json").read_text())
        state["efforts_written"] = {"model_reasoning_effort": "xhigh", "plan_mode_reasoning_effort": "low"}
        (self.store / "state.json").write_text(json.dumps(state))
        self.call("list")
        self.assertEqual(self.kept("team2")["config"]["model_reasoning_effort"], "low", "the xhigh lent is no pick")

    def test_a_sign_in_takes_back_the_persons_own_efforts(self):
        self.config.write_text('model_reasoning_effort = "xhigh"\nplan_mode_reasoning_effort = "high"\n\n'
                               + MODEL_SETS_CONFIG.format(self.vendor.url))
        self.set_live(chatgpt("ana@example.com"))
        self.call("list")
        self.add_key("1", TERRA, ("low", "low"), catalog=True, group="own")
        self.vendor.windows("access-ana-1", 10, 20)
        self.call("auto", "on", "--now")
        self.vendor.windows("access-ana-1", 100, 40)
        self.assertTrue(self.call("watch", env=self.later())["changed"])
        self.assertEqual(self.top(), {"model": TERRA, "model_provider": "llm", "model_reasoning_effort": "low",
                                      "plan_mode_reasoning_effort": "low", "model_catalog_json": str(self.catalog)})
        self.vendor.windows("access-ana-1", 10, 40)
        self.assertTrue(self.call("watch", env=self.later(80))["changed"])
        self.assertEqual(self.top(), {"model_reasoning_effort": "xhigh", "plan_mode_reasoning_effort": "high"},
                         "the person's own efforts, and nothing of team1's")


class OwnValues(Rig):
    """`own` gives codex-switch the person's own values: they replace what it keeps aside, or it keeps them at its next
    write instead of what config.toml holds then, so values another program wrote there never come back as theirs."""

    PERSON = {"model": "gpt-6.1-terra", "model_reasoning_effort": "high"}
    GIVEN = ("model=gpt-6.1-terra", "model_reasoning_effort=high", "plan_mode_reasoning_effort=", "model_provider=",
             "model_catalog_json=")

    def setUp(self):
        super().setUp()
        self.config = self.codex_home / "config.toml"
        self.catalog = self.base / "catalog.json"
        self.catalog.write_text(json.dumps({"models": [{"slug": SOL, "display_name": "GPT-6.2 Sol"},
                                                       {"slug": TERRA, "display_name": "GPT-6.1 Terra"}]}))
        self.write_top(self.PERSON)
        self.set_live(chatgpt("ana@example.com"))
        self.call("list")
        for which in ("1", "2"):
            self.vendor.budgets[team(which)] = {"spend": 1.0, "max_budget": 50}
            self.call("add", "--method", "gateway-key", "--name", f"team{which}", "--group", "proxy",
                      "--field", f"base_url={self.vendor.url}/v1", "--field", "provider=llm", stdin=team(which) + "\n")
        self.call("group", "use", "proxy")
        self.call("use", "team2")
        # Another program's values over the person's, as a program that ran Codex on the proxy wrote them.
        self.write_top({"model_provider": "llm", "model": SOL, "model_reasoning_effort": "medium",
                        "plan_mode_reasoning_effort": "medium", "model_catalog_json": str(self.catalog)})
        self.vendor.budgets[team("1")] = {"spend": 60.0, "max_budget": 50}
        self.call("list", "--refresh", env=self.later(70))

    def write_top(self, top: dict[str, str]) -> None:
        self.config.write_text("".join(f'{key} = "{value}"\n' for key, value in top.items()) + "\n"
                               + MODEL_SETS_CONFIG.format(self.vendor.url))

    def top(self) -> dict[str, str]:
        return dict(re.findall(r'^(\w+) = "([^"]*)"$', self.config.read_text().split("\n[", 1)[0], re.M))

    def own(self, *given: str, status: int = 0) -> dict:
        return self.call("own", *[word for field in given for word in ("--field", field)], status=status)

    def hand_over(self, model: str) -> None:
        """The program's sets of its keys, the list's first one first, then the key in use."""
        for name in ("team1", "team2"):
            self.call("set", name, "--field", f"default_model={model}", "--field", "model_reasoning_effort=medium",
                      "--field", "plan_mode_reasoning_effort=medium", "--field", f"model_catalog_json={self.catalog}",
                      "--field", f"models={json.dumps([SOL, TERRA])}")

    def test_values_given_before_any_write_come_back_on_a_sign_in(self):
        answer = self.own(*self.GIVEN)
        self.assertTrue(answer["changed"], answer)
        self.assertEqual(answer["own"], {"model_provider": None, "model": "gpt-6.1-terra",
                                         "model_reasoning_effort": "high", "plan_mode_reasoning_effort": None,
                                         "model_catalog_json": None})
        self.assertFalse(self.own(*self.GIVEN)["changed"], "the same values again change nothing")
        self.assertEqual(self.top()["model"], SOL, "own writes nothing in config.toml")
        self.call("auto", "on")
        self.hand_over(TERRA)
        self.assertEqual(self.top()["model_provider"], "llm")
        self.call("use", "ana")
        self.assertEqual(self.top(), self.PERSON)
        self.assertNotIn("own_values", json.loads((self.store / "state.json").read_text()),
                         "nothing given is left once it is kept aside")

    def test_values_given_come_back_after_a_switch_to_a_key_that_carries_them(self):
        self.own(*self.GIVEN)
        self.call("set", "team1", "--field", f"default_model={TERRA}", "--field", "model_reasoning_effort=medium",
                  "--field", "plan_mode_reasoning_effort=medium", "--field", f"model_catalog_json={self.catalog}")
        self.call("use", "team1")
        self.assertEqual(self.top()["model"], TERRA)
        self.call("use", "ana")
        self.assertEqual(self.top(), self.PERSON, "kept aside at that switch, in place of the program's")

    def test_values_given_go_aside_before_codex_leaves_a_key_that_carries_them_unwritten(self):
        self.own(*self.GIVEN)
        self.call("set", "team2", "--field", f"default_model={SOL}", "--field", "model_reasoning_effort=medium",
                  "--field", "plan_mode_reasoning_effort=medium", "--field", f"model_catalog_json={self.catalog}")
        self.assertEqual(self.top()["model"], SOL, "team2 carries what config.toml holds: nothing to write")
        self.call("use", "ana")
        self.assertEqual(self.top(), self.PERSON)

    def test_values_given_after_a_write_replace_what_is_kept_aside(self):
        self.call("set", "team2", "--field", f"default_model={TERRA}", "--field", "model_reasoning_effort=medium",
                  "--field", "plan_mode_reasoning_effort=medium", "--field", f"model_catalog_json={self.catalog}")
        self.assertEqual(self.top()["model"], TERRA, "written at once: the program's values kept aside")
        self.assertTrue(self.own(*self.GIVEN)["changed"])
        self.call("use", "ana")
        self.assertEqual(self.top(), self.PERSON)

    def test_a_pick_made_since_wins(self):
        self.own(*self.GIVEN)
        top = self.top()
        top["model"] = "gpt-6-luna"
        self.write_top(top)
        self.call("auto", "on")
        self.hand_over(TERRA)
        self.call("use", "ana")
        self.assertEqual(self.top(), {"model": "gpt-6-luna", "model_reasoning_effort": "high"},
                         "the model the person picked after the values were given, the rest as given")

    def test_a_dry_run_keeps_nothing(self):
        answer = self.call("own", "--field", "model=gpt-6.1-terra", "--dry-run")
        self.assertTrue(answer["changed"])
        self.assertTrue(self.own("model=gpt-6.1-terra")["changed"], "the dry run kept nothing")

    def test_other_keys_and_bad_values_are_refused(self):
        self.assertEqual(self.own("models=[]", status=1)["error"]["code"], "invalid")
        self.assertEqual(self.own("model_reasoning_effort=very high", status=1)["error"]["code"], "invalid")
        self.assertEqual(self.own("model_catalog_json=relative.json", status=1)["error"]["code"], "not-found")
        self.assertEqual(self.call("own", status=2)["error"]["code"], "usage")
        self.assertIn("own-values", self.call("protocol")["capabilities"])


class Words(Rig):
    """The sentences a program shows a person as they are: the answer's message after use, auto on and off, and set
    of a key's model, and a refusal's. A model goes by the name its catalog gives it, and only when the act changes
    it."""

    NAMES = {TERRA: "GPT-6.1 Terra", SOL: "GPT-6.2 Sol", LUNA: "GPT-6 Luna", HYDROGEN: "Gemini 4 Hydrogen"}

    def setUp(self):
        super().setUp()
        self.config = self.codex_home / "config.toml"
        self.config.write_text(MODEL_SETS_CONFIG.format(self.vendor.url))
        self.catalog = self.base / "catalog.json"
        self.catalog.write_text(json.dumps({"models": [{"slug": slug, "display_name": name}
                                                       for slug, name in self.NAMES.items()]}))
        for which, default, served in (("1", TERRA, EVERY), ("2", HYDROGEN, EVERY), ("3", SOL, [SOL, LUNA]),
                                       ("4", TERRA, EVERY), ("5", "openai/gpt-6.2-astra", ["openai/gpt-6.2-astra"])):
            self.vendor.budgets[team(which)] = {"spend": 1.0, "max_budget": 50}
            self.call("add", "--method", "gateway-key", "--name", f"team{which}", "--group", "proxy",
                      "--field", f"base_url={self.vendor.url}/v1", "--field", "provider=llm",
                      "--field", f"model={default}", "--field", f"model_catalog_json={self.catalog}",
                      stdin=team(which) + "\n")
            self.call("set", f"team{which}", "--field", f"models={json.dumps(served)}")
        self.call("group", "use", "proxy")

    def said(self, *args: str, status: int = 0) -> str:
        answer = self.call(*args, status=status)
        return answer["message"] if status == 0 else answer["error"]["message"]

    def test_use_names_the_model_only_when_it_changes(self):
        self.assertEqual(self.said("use", "team2"), "Codex uses team2 and Gemini 4 Hydrogen from its next session.")
        self.assertEqual(self.said("use", "team2"), "team2 is in use already.")
        self.assertEqual(self.said("use", "team1"), "Codex uses team1 and GPT-6.1 Terra from its next session.")
        self.assertEqual(self.said("use", "team4"), "Codex uses team4 from its next session.", "Terra again")
        self.assertEqual(self.said("use", "team5"), "Codex uses team5 and openai/gpt-6.2-astra from its next session.",
                         "a model its catalog gives no name: its id")
        self.call("add", "--method", "auth-json", "--group", "own", stdin=json.dumps(chatgpt("ana@example.com")) + "\n")
        self.assertEqual(self.said("use", "ana"), "Codex uses ana and its default model from its next session.")

    def test_codex_own_default_is_the_model_it_is_and_a_sign_in_names_it_by_codex_catalog(self):
        (self.codex_home / "models_cache.json").write_text(json.dumps({"models": [
            {"slug": "gpt-6.2-sol", "priority": 1, "visibility": "list", "display_name": "GPT-6.2 Sol"},
            {"slug": "gpt-6.1-terra", "priority": 2, "visibility": "list", "display_name": "GPT-6.1 Terra"}]}))
        self.call("add", "--method", "auth-json", "--group", "own", stdin=json.dumps(chatgpt("ana@example.com")) + "\n")
        self.assertEqual(self.said("use", "ana"), "Codex uses ana and its default model from its next session.",
                         "from Terra to Codex's own default, Sol")
        self.assertEqual(self.said("use", "team3"), "Codex uses team3 from its next session.", "Sol, Codex's default")
        self.assertEqual(self.said("use", "ana"), "Codex uses ana from its next session.")
        self.config.write_text('model = "gpt-6.1-terra"\n' + self.config.read_text())
        self.call("list")
        self.assertEqual(self.said("use", "team3"), "Codex uses team3 and GPT-6.2 Sol from its next session.")
        self.assertEqual(self.said("use", "ana"), "Codex uses ana and GPT-6.1 Terra from its next session.",
                         "the person's own model, by the name Codex's catalog gives it")

    def test_rotation_says_it_is_on_or_off_and_where_codex_moved(self):
        self.call("use", "team2")
        self.assertEqual(self.said("auto", "on", "--now"),
                         "Rotation is on. Codex uses team1 and GPT-6.1 Terra from its next session.")
        self.assertEqual(self.said("auto", "on"), "Rotation is on.")
        self.assertEqual(self.call("order", "--group", "proxy", "team1", "team3")["notes"], [],
                         "a new order that moves nothing says nothing more")
        self.assertEqual(self.said("auto", "off"), "Rotation is off.")
        self.call("use", "team2")
        self.vendor.budgets[team("1")] = {"spend": 60.0, "max_budget": 50}
        self.call("list", "--refresh", env=self.later(70))
        self.assertEqual(self.said("auto", "on"),
                         "Rotation is on. Codex uses team3 and GPT-6.2 Sol from its next session.",
                         "team1 has no room: the next in order, team3, whatever it serves, on its own model")
        self.call("use", "team3")
        for which in ("2", "3", "4", "5"):
            self.vendor.budgets[team(which)] = {"spend": 60.0, "max_budget": 50}
        self.call("list", "--refresh", env=self.later(140))
        answer = self.call("auto", "on")
        self.assertEqual(answer["message"], "Rotation is on.", "no account has room")
        self.assertIn("No account of group proxy has room now.", answer["notes"])

    def test_a_key_model_set_says_what_it_starts_or_what_codex_runs(self):
        self.assertEqual(self.said("set", "team3", "--field", f"default_model={LUNA}"), "team3 starts GPT-6 Luna.")
        self.assertEqual(self.said("set", "team3", "--field", f"default_model={LUNA}"), "team3 starts GPT-6 Luna.",
                         "the model it has already: still what it starts")
        refused = self.call("set", "team3", "--field", f"default_model={TERRA}", status=1)["error"]
        self.assertEqual((refused["code"], refused["message"]), ("invalid", f"team3 has no model {TERRA}."),
                         "no model of the key's, in dev-ai's own words")
        self.assertEqual(self.said("set", "team1", "--field", f"default_model={SOL}"),
                         "Codex uses GPT-6.2 Sol from its next session.", "Codex uses team1 by hand")
        self.assertEqual(self.said("set", "team3", "--field", f"models={json.dumps([SOL, TERRA])}"),
                         "team3 is changed.")
        self.assertEqual(self.said("set", "team3", "--field", f"models={json.dumps([SOL, TERRA])}"),
                         "team3 has those already.")
        self.call("auto", "on", "--now")
        answer = self.call("set", "team5", "--field", f"models={json.dumps(['openai/gpt-6.2-astra', SOL])}")
        self.assertEqual((answer["message"], answer["notes"]), ("team5 is changed.", []), "nothing moves")
        self.vendor.budgets[team("1")] = {"spend": 60.0, "max_budget": 50}
        self.vendor.budgets[team("2")] = {"spend": 60.0, "max_budget": 50}
        self.call("watch", env=self.later(70))
        self.assertEqual(self.said("set", "team1", "--field", f"default_model={LUNA}"), "team1 starts GPT-6 Luna.",
                         "rotation runs team3 now: nothing moves")
        self.assertEqual(self.said("set", "team3", "--field", f"default_model={TERRA}"),
                         "Codex uses GPT-6.1 Terra from its next session.", "the key rotation runs")
        self.assertEqual(self.said("set", "team2", "--field", "default_model="), "team2 starts Codex's default model.")

    def test_a_key_without_a_model_starts_the_person_own_else_codex_default(self):
        self.call("add", "--method", "auth-json", "--group", "own", stdin=json.dumps(chatgpt("ana@example.com")) + "\n")
        self.call("use", "ana")
        self.assertEqual(self.said("set", "team3", "--field", "default_model="), "team3 starts Codex's default model.",
                         "neither the key nor the person has a model")
        self.config.write_text('model = "gpt-6.1-terra"\n' + self.config.read_text())
        self.call("list")
        self.assertEqual(self.said("set", "team2", "--field", "default_model="), "team2 starts GPT-6.1 Terra.",
                         "the person's own model, by the name the key's catalog gives it")
        self.assertEqual(self.said("use", "team2"), "Codex uses team2 from its next session.",
                         "the model it said it starts, which Codex runs already")

    def test_a_refusal_names_no_command_and_the_terminal_gets_it(self):
        self.call("add", "--method", "auth-json", "--group", "own", stdin=json.dumps(chatgpt("ana@example.com")) + "\n")
        account = self.kept("ana")
        account["signed_out"] = time.time()
        (self.store / "accounts" / f"{account['id']}.json").write_text(json.dumps(account))
        answer = self.call("use", "ana", status=1)
        self.assertEqual(answer["error"], {"code": "signed-out", "message": "ana's sign-in ended: sign in again."})
        done = self.run_switch("use", "ana")
        self.assertEqual(done.stderr, "codex-switch: ana's sign-in ended: sign in again with "
                                      "`codex-switch login --renew ana`.\n")


class NameRule(unittest.TestCase):
    def test_two_names_are_one_model_at_one_version(self):
        sys.path.insert(0, str(ROOT))
        from codex_switch import models
        for first, second in (("openai/gpt-6.2-sol", "gpt-6.2-sol"), ("gpt-6.2-sol-2026-11-01", "GPT-6.2-Sol"),
                              ("vertex_ai/gemini-4-hydrogen@001", "gemini-4-hydrogen"),
                              ("gpt-6.2-sol-v2", "gpt-6.2-sol")):
            self.assertTrue(models.same_model(first, second), (first, second))
        for first, second in (("gpt-6.2-sol", "gpt-6.3-sol"), ("gpt-6.2-sol", "gpt-6.2-sol-mini"),
                              ("vertex_ai/gemini-4-hydrogen", "vertex_ai/gemini-4-neon"), ("gpt-6.2-sol", None)):
            self.assertFalse(models.same_model(first, second), (first, second))


class Renewal(Rig):
    def test_an_inactive_expired_token_is_renewed_before_reading(self):
        self.set_live(chatgpt("ana@example.com", expires_in=-60))
        self.call("list")
        self.set_live(chatgpt("bob@example.com"))
        self.call("list")
        renewed = chatgpt("ana@example.com", generation=2)["tokens"]
        self.vendor.renewals["refresh-ana-1"] = renewed
        self.vendor.windows("access-ana-2", 5, 5)
        self.vendor.windows("access-bob-1", 5, 5)
        listed = self.accounts("--refresh")
        self.assertEqual(listed["ana"]["limits"][0]["used"], 5)
        self.assertEqual(self.kept("ana")["auth"]["tokens"]["refresh_token"], "refresh-ana-2")
        self.assertEqual(self.live()["tokens"]["account_id"], "acct-bob", "the login in use stays")

    def codex_runs(self) -> None:
        session = subprocess.Popen(["codex", "60"], executable="/bin/sleep")
        self.addCleanup(session.wait)
        self.addCleanup(session.kill)

    def test_the_login_in_use_is_left_to_a_running_codex_and_is_no_error(self):
        self.set_live(chatgpt("ana@example.com", expires_in=-60, last_refresh="2026-11-01T00:00:00Z"))
        self.call("list")
        self.vendor.renewals["refresh-ana-1"] = chatgpt("ana@example.com", generation=2)["tokens"]
        self.codex_runs()
        listed = self.accounts("--refresh")
        self.assertEqual((listed["ana"]["reading"]["error"], listed["ana"]["words"]), (None, None))
        self.assertFalse(self.call("refresh", env={"CODEX_SWITCH_NOW": str(time.time() + 60)})["changed"])
        self.assertEqual(self.live()["tokens"]["refresh_token"], "refresh-ana-1")
        self.assertNotIn("POST", [request[0] for request in self.vendor.requests], "one refresh token, one renewal")

    def test_the_login_in_use_is_renewed_while_no_codex_runs(self):
        self.set_live(chatgpt("ana@example.com", expires_in=-60))
        self.call("list")
        self.vendor.renewals["refresh-ana-1"] = chatgpt("ana@example.com", generation=2)["tokens"]
        self.vendor.windows("access-ana-2", 5, 5)
        listed = self.accounts("--refresh")
        self.assertEqual((listed["ana"]["limits"][0]["used"], listed["ana"]["reading"]["error"]), (5, None))
        self.assertEqual(self.live()["tokens"]["refresh_token"], "refresh-ana-2", "Codex finds the new tokens")
        self.assertEqual(self.kept("ana")["auth"], self.live())
        self.assertEqual(len([request for request in self.vendor.requests if request[0] == "POST"]), 1)

    def test_a_refused_renewal_of_the_login_in_use_asks_for_a_sign_in(self):
        self.set_live(chatgpt("ana@example.com", expires_in=-60))
        self.call("list")
        listed = self.accounts("--refresh")
        self.assertEqual(listed["ana"]["state"], "signed-out")
        self.assertEqual(self.live()["tokens"]["refresh_token"], "refresh-ana-1", "auth.json stays as it was")
        self.assertEqual(self.accounts()["ana"]["state"], "signed-out", "until a new sign-in")

    def test_codex_writing_its_login_holds_the_renewal(self):
        self.set_live(chatgpt("ana@example.com", expires_in=-60))
        self.call("list")
        self.vendor.renewals["refresh-ana-1"] = chatgpt("ana@example.com", generation=2)["tokens"]
        (self.codex_home / "auth.json.lock").touch()
        self.hold(self.codex_home / "auth.json.lock")
        listed = self.accounts("--refresh")
        self.assertIsNone(listed["ana"]["reading"]["error"])
        self.assertNotIn("POST", [request[0] for request in self.vendor.requests])

    def test_refresh_renews_the_login_in_use_older_than_a_week_while_no_codex_runs(self):
        self.set_live(chatgpt("ana@example.com", last_refresh="2026-11-01T00:00:00Z"))
        self.call("list")
        self.vendor.renewals["refresh-ana-1"] = chatgpt("ana@example.com", generation=2)["tokens"]
        answer = self.call("refresh", env={"CODEX_SWITCH_NOW": str(time.mktime((2026, 12, 9, 0, 0, 0, 0, 0, 0)))})
        self.assertIn("ana", answer["message"])
        self.assertEqual(self.live()["tokens"]["refresh_token"], "refresh-ana-2")

    def test_a_refused_renewal_marks_the_account_signed_out(self):
        self.set_live(chatgpt("ana@example.com", expires_in=-60))
        self.call("list")
        self.set_live(chatgpt("bob@example.com"))
        listed = self.accounts("--refresh")
        self.assertEqual(listed["ana"]["state"], "signed-out")
        self.assertFalse(listed["ana"]["room"])

    def test_refresh_renews_sign_ins_older_than_a_week(self):
        self.set_live(chatgpt("ana@example.com", last_refresh="2026-11-01T00:00:00Z"))
        self.call("list")
        self.set_live(chatgpt("bob@example.com"))
        self.call("list")
        self.vendor.renewals["refresh-ana-1"] = chatgpt("ana@example.com", generation=2)["tokens"]
        # Both refreshes on 9 December, when bob's sign-in, renewed that day, is a week from growing old.
        day = {"CODEX_SWITCH_NOW": str(time.mktime((2026, 12, 9, 0, 0, 0, 0, 0, 0)))}
        answer = self.call("refresh", env=day)
        self.assertIn("ana", answer["message"])
        self.assertEqual(self.kept("ana")["auth"]["tokens"]["refresh_token"], "refresh-ana-2")
        posts = len([request for request in self.vendor.requests if request[0] == "POST"])
        self.assertFalse(self.call("refresh", env=day)["changed"])
        self.assertEqual(len([request for request in self.vendor.requests if request[0] == "POST"]), posts,
                         "a sign-in renewed this week is left alone")


class SignIn(Rig):
    def start(self, *extra: str) -> dict:
        flow = self.call("login", "start", *extra)["flow"]
        self.assertEqual(flow["method"], "chatgpt")
        return flow

    def state(self, flow_id: str) -> dict:
        return self.call("login", "state", flow_id)["flow"]

    def test_a_device_sign_in_adds_the_account_and_leaves_codex_alone(self):
        self.set_live(chatgpt("bob@example.com"))
        self.call("list")
        before = self.auth_path.read_bytes()
        flow = self.start("--name", "work")
        shown = self.wait_for(lambda: (lambda s: s if s["state"] == "device-code" else None)(self.state(flow["id"])))
        self.assertEqual((shown["url"], shown["code"]), ("https://auth.openai.com/codex/device", "WXYZ-12345"))
        (self.fake / "approve").write_text("ana@example.com")
        done = self.wait_for(lambda: (lambda s: s if s["state"] == "done" else None)(self.state(flow["id"])))
        self.assertEqual(done["account"], self.kept("work")["id"])
        self.assertEqual(self.auth_path.read_bytes(), before, "the login in use is never touched")
        homes = {json.loads(line)["codex_home"] for line in (self.fake / "calls").read_text().splitlines()}
        self.assertNotIn(str(self.codex_home), homes)
        self.wait_for(lambda: not any((self.store / ".flows").glob("*/home")))

    def test_with_switch_the_new_account_is_used(self):
        flow = self.start("--switch")
        self.wait_for(lambda: self.state(flow["id"])["state"] == "device-code")
        (self.fake / "approve").write_text("ana@example.com")
        self.wait_for(lambda: self.state(flow["id"])["state"] == "done")
        self.assertEqual(self.live()["tokens"]["account_id"], "acct-ana")

    def test_one_sign_in_at_a_time(self):
        flow = self.start()
        self.assertEqual(self.call("login", "start", status=1)["error"]["code"], "in-progress")
        self.assertEqual(self.call("login", "cancel", flow["id"])["flow"]["state"], "cancelled")
        self.start()

    def test_a_failed_sign_in_says_so(self):
        flow = self.start()
        self.wait_for(lambda: self.state(flow["id"])["state"] == "device-code")
        (self.fake / "deny").touch()
        failed = self.wait_for(lambda: (lambda s: s if s["state"] == "failed" else None)(self.state(flow["id"])))
        self.assertTrue(failed["words"])
        self.assertEqual(self.call("list")["accounts"], [])

    def test_a_renewal_must_be_the_same_account(self):
        self.set_live(chatgpt("ana@example.com"))
        self.call("list")
        flow = self.start("--renew", "ana")
        self.wait_for(lambda: self.state(flow["id"])["state"] == "device-code")
        (self.fake / "approve").write_text("bob@example.com")
        failed = self.wait_for(lambda: (lambda s: s if s["state"] == "failed" else None)(self.state(flow["id"])))
        self.assertIn("bob@example.com", failed["words"])
        self.assertEqual(sorted(self.accounts()), ["ana"])

    def test_a_sign_in_ends_when_its_time_is_up(self):
        flow = self.start("--name", "late")
        self.wait_for(lambda: self.state(flow["id"])["state"] == "device-code")
        expired = self.call("login", "state", flow["id"], env={"CODEX_SWITCH_NOW": str(time.time() + 16 * 60)})
        self.assertEqual(expired["flow"]["state"], "expired")

    def test_a_code_typed_here_is_refused(self):
        flow = self.start()
        self.assertEqual(self.call("login", "input", flow["id"], stdin="1234\n", status=1)["error"]["code"],
                         "unsupported")
        self.call("login", "cancel", flow["id"])


class Envelope(Rig):
    def test_protocol(self):
        answer = self.call("protocol")
        self.assertEqual(answer["versions"], [1])
        self.assertEqual(answer["tool"]["harness"], "codex")
        self.assertEqual({kind["id"] for kind in answer["kinds"]}, {"login", "api-key", "gateway-key"})
        self.assertEqual({method["flow"] for method in answer["methods"]}, {"device", "secret"})

    def test_a_wrong_call_exits_2_with_one_json_object(self):
        for args in (("list", "extra"), ("--nonsense",), ("use",), ("auto", "maybe"), ("group", "dance")):
            self.assertEqual(self.call(*args, status=2)["error"]["code"], "usage")

    def test_help_and_version_say_what_they_are(self):
        done = self.run_switch("--help")
        self.assertEqual(done.returncode, 0)
        self.assertIn("Usage: codex-switch", done.stdout)
        self.assertIn("Exit status", done.stdout)
        self.assertIn("protocol 1", self.run_switch("--version").stdout)

    def test_a_person_reads_a_list(self):
        self.set_live(chatgpt("ana@example.com"))
        done = self.run_switch()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("* ana", done.stdout)
        self.assertIn("ChatGPT Pro", done.stdout)

    def test_a_refusal_goes_to_stderr_for_a_person(self):
        done = self.run_switch("use", "nobody")
        self.assertEqual(done.returncode, 1)
        self.assertEqual(done.stdout, "")
        self.assertIn("No account named nobody", done.stderr)


if __name__ == "__main__":
    unittest.main()
