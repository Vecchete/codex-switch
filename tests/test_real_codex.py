"""codex-switch against the real Codex binary (the test containers install it as codex-real): Codex reads what
codex-switch writes, and codex-switch reads what Codex prints. The sign-in test reaches OpenAI's servers, so it
runs only with CODEX_SWITCH_NETWORK_TESTS=1, and ends with a cancel: nobody enters its code."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
import unittest

from support import Rig, chatgpt

REAL = shutil.which("codex-real")


@unittest.skipUnless(REAL, "the real Codex is not installed (codex-real)")
class RealCodex(Rig):
    def setUp(self):
        super().setUp()
        (self.base / "bin" / "codex").unlink()
        (self.base / "bin" / "codex").symlink_to(REAL)

    def codex(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["codex", *args], capture_output=True, text=True, timeout=60,
                              env={**self.env, "CODEX_HOME": str(self.codex_home)}, stdin=subprocess.DEVNULL)

    def test_codex_reads_the_api_key_codex_switch_puts_in_place(self):
        self.call("add", "--method", "api-key", "--name", "ci", "--switch", stdin="sk-proj-realcheck000000000\n")
        status = self.codex("login", "status")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("API key configured", status.stdout + status.stderr)

    def test_codex_reads_the_chatgpt_login_codex_switch_puts_in_place(self):
        self.call("add", "--method", "api-key", "--name", "ci", "--switch", stdin="sk-proj-realcheck000000000\n")
        self.set_live(chatgpt("ana@example.com"))
        self.call("list")
        self.call("use", "ci")
        self.call("use", "ana")
        status = self.codex("login", "status")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("ChatGPT", status.stdout + status.stderr)

    def test_an_api_key_codex_wrote_is_the_one_codex_switch_writes(self):
        done = subprocess.run(["codex", "login", "--with-api-key"], input="sk-proj-samebytes00000000\n",
                              capture_output=True, text=True, timeout=60,
                              env={**self.env, "CODEX_HOME": str(self.codex_home)})
        self.assertEqual(done.returncode, 0, done.stderr)
        written_by_codex = self.auth_path.read_bytes()
        self.call("list")
        self.call("add", "--method", "api-key", "--name", "other", "--switch", stdin="sk-proj-otherkey000000000\n")
        self.call("use", "api-key")
        self.assertEqual(self.auth_path.read_bytes(), written_by_codex)

    def test_codex_resumes_a_session_in_its_folder_with_a_first_message(self):
        # What codex-switch types in a tmux pane to bring back a session that ran alone.
        done = self.codex("resume", "--help")
        self.assertEqual(done.returncode, 0, done.stderr)
        for words in ("[SESSION_ID] [PROMPT]", "-C, --cd <DIR>", "--no-daemon"):
            self.assertIn(words, done.stdout)

    def test_codex_queues_a_message_for_a_session_of_its_app_server(self):
        # How codex-switch has a thread of the app server go on after a switch.
        done = self.codex("queue", "--help")
        self.assertEqual(done.returncode, 0, done.stderr)
        for words in ("--thread <THREAD>", "--message <TEXT>"):
            self.assertIn(words, done.stdout)

    @unittest.skipUnless(os.environ.get("CODEX_SWITCH_NETWORK_TESTS"), "reaches OpenAI: CODEX_SWITCH_NETWORK_TESTS=1")
    def test_the_page_and_code_codex_prints_are_read(self):
        flow = self.call("login", "start")["flow"]
        end = time.time() + 60
        state = flow
        while time.time() < end and state["state"] in ("starting", "working"):
            time.sleep(0.5)
            state = self.call("login", "state", flow["id"])["flow"]
        self.call("login", "cancel", flow["id"])
        self.assertEqual(state["state"], "device-code", state)
        self.assertTrue(state["url"].startswith("https://auth.openai.com/"), state["url"])
        self.assertRegex(state["code"], r"^[A-Z0-9]{4}-[A-Z0-9]{4,6}$")


if __name__ == "__main__":
    unittest.main()
