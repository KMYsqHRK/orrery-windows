"""Codex adapter: its screens (as Codex 0.180.0 draws them), launch, history and notify hook."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

WINDOWS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WINDOWS))

from host import programs, sessions  # noqa: E402
from host.adapters import CODEX  # noqa: E402
from host.adapters.codex import CodexAdapter, HOOK, native_exe  # noqa: E402

ID = "01a2cad6-3dcf-7373-bc28-60393748f5ae"
RULE = "─" * 60


def prompt(text="› Ask Codex to do anything", *above):
    return ["› hello", "", "• Hi.", "", *above, RULE, *text.split("\n"), RULE, "  some-model · ~\\work", "", ""]


QUESTION = """› please run it

    ▸ Running New-Item made.txt


  Would you like to run the following command?

  Reason: Create made.txt?

  $ New-Item made.txt
    • not an entry


› 1. Yes, proceed (y)
  2. Yes, and don't ask again for commands that start with `New-Item made.txt` (p)
  3. No, and tell Codex what to do differently (esc)

  Press enter to confirm or esc to cancel
""".split("\n")
SANDBOX = """  Set up the Codex agent sandbox to protect your files and control network access. Learn more


› 1. Set up default sandbox (requires Administrator permissions)
  2. Use non-admin sandbox (higher risk if prompt injected)
  3. Quit

  enter select · esc back""".split("\n")


class ScreenTest(unittest.TestCase):
    def test_states(self):
        for rows, state in (
            (prompt(), "idle"),
            (prompt("› half written\n  second line"), "idle"),
            (prompt("› Ask Codex to do anything", "• Working (1m 4s • esc to interrupt)", ""), "busy"),
            (prompt("› Ask Codex to do anything", "• It says esc to interrupt there.", ""), "idle"),
            (prompt("› Input disabled until setup completes."), "busy"),
            (QUESTION, "dialog"),
            (SANDBOX, "dialog"),
            ([""] * 10, "busy"),
        ):
            with self.subTest(rows=rows):
                self.assertEqual(CODEX.screen_state(rows), state)

    def test_question_is_shown_with_the_command(self):
        text = CODEX.dialog_excerpt(QUESTION)
        for part in ("Would you like", "$ New-Item made.txt", "not an entry", "Reason:", "1. Yes", "3. No"):
            self.assertIn(part, text)
        self.assertNotIn("please run it", text)
        self.assertIn("requires Administrator", CODEX.dialog_excerpt(SANDBOX))

    def test_prompt_holds(self):
        text = "a prompt that is too wide for one row\nlast line"
        self.assertTrue(CODEX.prompt_holds(prompt("› a prompt that is too wide\n  for one row\n  last line"), text))
        self.assertTrue(CODEX.prompt_holds(prompt("› [Pasted Content 5000 chars]"), text))
        self.assertFalse(CODEX.prompt_holds(prompt(), text))
        self.assertFalse(CODEX.prompt_holds(QUESTION, text))


class EnterTest(unittest.IsolatedAsyncioTestCase):
    async def test_enter_waits_for_the_text_and_is_pressed_again(self):
        session = sessions.Session("c", asyncio.get_running_loop(), "codex")
        session.status, keys, shown = "running", [], [False, False, True]
        with mock.patch.object(sessions, "ENTER_DELAY", 0), mock.patch.object(sessions, "ENTER_TAKEN", 0.1), \
                mock.patch.object(session, "holds", lambda text: shown.pop(0) if len(shown) > 1 else shown[0]), \
                mock.patch.object(session, "write", lambda data, **_: keys.append((data, len(shown)))):
            task = asyncio.create_task(session.submit(None, "hi"))
            await asyncio.sleep(0.3)
            shown[:] = [False]
            await task
        self.assertEqual(keys[0], ("hi", 3))
        self.assertEqual(keys[1], ("\r", 1))  # Not before the text was there.
        self.assertGreaterEqual([k for k, _ in keys].count("\r"), 2)

    async def test_other_clis_get_one_enter(self):
        session = sessions.Session("c", asyncio.get_running_loop(), "claude")
        session.status, keys = "running", []
        with mock.patch.object(sessions, "ENTER_DELAY", 0), \
                mock.patch.object(session, "write", lambda data, **_: keys.append(data)):
            await session.submit(None, "hi")
        self.assertEqual(keys, ["hi", "\r"])


class LaunchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        exe = self.home / "codex.exe"
        exe.write_bytes(b"")
        patch = mock.patch.dict(os.environ, {"CODEX_HOME": tmp.name, "ORRERY_CODEX": str(exe), "ORRERY_WIN_STATE": tmp.name})
        patch.start()
        self.addCleanup(patch.stop)

    def rollout(self, *records):
        folder = self.home / "sessions" / "2026" / "12" / "31"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"rollout-2026-12-31T15-42-51-{ID}.jsonl"
        path.write_text("".join(json.dumps(dict(timestamp="t", type=kind, payload=payload)) + "\n"
                                for kind, payload in records), encoding="utf-8")

    def test_command_line(self):
        launch = programs.build("codex", "coda", model="gpt-a", effort="high", hub_db="C:\\a b\\ハブ.db",
                                host_url="http://127.0.0.1:1", resume=True, conversation=ID)
        self.assertNotIn("resume", launch.argv)  # No such session yet.
        self.assertIsNone(launch.conversation)
        self.assertIn("--no-daemon", launch.argv)
        self.assertEqual(launch.argv[launch.argv.index("--model") + 1], "gpt-a")
        given = tomllib.loads("\n".join(launch.argv[i + 1] for i, arg in enumerate(launch.argv) if arg == "-c"))
        server = given["mcp_servers"]["orrery-hub"]
        self.assertEqual((server["command"], server["args"][1:]),
                         (sys.executable, ["--agent", "coda", "--db", "C:\\a b\\ハブ.db"]))
        self.assertEqual(server["default_tools_approval_mode"], "approve")
        self.assertEqual(given["notify"], [sys.executable, str(HOOK)])
        self.assertEqual(given["model_reasoning_effort"], "high")
        self.assertNotIn("approval_policy", given)  # That is the user's to set.

        self.rollout()
        resumed = programs.build("codex", "coda", resume=True, conversation=ID)
        self.assertEqual((resumed.argv[-2:], resumed.conversation), (["resume", ID], ID))

    def test_npm_shim(self):
        shim = self.home / "codex.cmd"
        shim.write_text("node codex.js", encoding="utf-8")
        self.assertEqual(native_exe(str(shim)), str(shim))
        exe = self.home / "node_modules" / "@openai" / "codex-win32-x64" / "vendor" / "codex.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"")
        self.assertEqual(native_exe(str(shim)), str(exe))

    def test_models(self):
        listed = dict(models=[
            dict(slug="gpt-a", display_name="GPT-A", visibility="list", supported_reasoning_levels=[dict(effort="low")]),
            dict(slug="hidden", visibility="hide")])
        codex = CodexAdapter()
        self.assertTrue(codex.refresh_models(runner=lambda *a, **k: mock.Mock(returncode=0, stdout=json.dumps(listed))))
        self.assertEqual(codex.available_models(), [dict(id="gpt-a", label="GPT-A", efforts=["low"])])
        for bad in ("nonsense", "[]", '{"models": [1]}'):
            self.assertFalse(codex.refresh_models(runner=lambda *a, **k: mock.Mock(returncode=0, stdout=bad)))

    def test_history(self):
        def said(role, text):
            return "response_item", dict(type="message", role=role, content=[dict(type="text", text=text)])

        def typed(text):
            return "event_msg", dict(type="item_completed", item=dict(type="UserMessage", content=[dict(type="text", text=text)]))

        call = dict(type="function_call", name="exec_command", arguments=json.dumps(dict(cmd="dir")))
        mail = dict(type="function_call", name="fetch_inbox", namespace="mcp__orrery_hub", arguments="{}")
        self.rollout(said("developer", "rules"), said("user", "<environment_context>"),
                     ("turn_context", dict(model="gpt-a", effort="low")), said("user", "hello"), typed("hello"),
                     said("assistant", "hi"), ("response_item", call), ("response_item", mail),
                     ("turn_context", dict(model="gpt-b", effort=None)), typed("more"), said("assistant", "done"))
        items = CODEX.read_history(ID)
        self.assertEqual([(i["role"], i["text"]) for i in items],
                         [("user", "hello"), ("assistant", "hi"), ("user", "more"), ("assistant", "done")])
        self.assertEqual(items[1]["tools"], [dict(name="exec_command", summary="dir"),
                                             dict(name="mcp__orrery_hub.fetch_inbox", summary="")])
        self.assertEqual((items[1]["model"], items[1]["effort"]), ("gpt-a", "low"))
        self.assertEqual(CODEX.model_used(ID), ("gpt-b", None))
        self.assertEqual(len(CODEX.read_history(ID, limit=1)), 1)

    def test_notify_reports_the_conversation(self):
        got = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *_):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        env = dict(os.environ, ORRERY_HOST_URL=f"http://127.0.0.1:{server.server_port}", ORRERY_AGENT="coda")
        for event in ({"type": "agent-turn-complete", "thread-id": ID}, {"type": "other", "thread-id": ID}):
            subprocess.run([sys.executable, str(HOOK), json.dumps(event)], env=env, check=True, timeout=20)
        self.assertEqual(got, [dict(agent="coda", event="Stop", session_id=ID)])


if __name__ == "__main__":
    unittest.main()
