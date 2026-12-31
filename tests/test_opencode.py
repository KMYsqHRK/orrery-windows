"""OpenCode: its conversations (SQLite) and the screens where it asks something."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from host.adapters import OPENCODE

SESSION = "ses_33c4e5fb497849559ed3d8a4"
MODEL = {"id": "qwen", "providerID": "local", "variant": "default"}
RULE = "  ╹" + "▀" * 40
PROMPT = ["  ┃", "  ┃", "  ┃  Build · Qwen Local", RULE]
FOOTER = "  ~/work                    9.0K (14%)  ctrl+p commands"
PERMISSION = ["  ┃  ⠙ git --version", "  ┃", "", "  ┃", "  ┃  △ Permission required", "  ┃", "  ┃  $ git --version", "  ┃",
              "  ┃   Allow once   Always allow   Reject      ⇆ select  enter confirm", "  ┃"]
QUESTION = ["     → Asked 1 question", "", "  ┃", "  ┃  Questions", "  ┃", "  ┃  Which colour?", "  ┃", "  ┃  1. Red",
            "  ┃  2. Blue", "  ┃  3. Type your own answer", "  ┃", "  ┃  ↑↓        enter submit  esc", "  ┃  select                  dismiss", "  ┃"]


class ScreenTest(unittest.TestCase):
    def test_states(self):
        for rows, expected in (
            (["  ┃  hello", "", "     Hi.", ""] + PROMPT + [FOOTER, ""], "idle"),
            (PROMPT + ["   ⬝⬝■■⬝⬝⬝⬝ esc interrupt        ctrl+p commands"], "busy"),
            (PROMPT + ["   ⬝⬝⬝⬝⬝⬝shift+tab agents  ctrl+p commands"], "busy"),  # Narrow: the hint is covered.
            (PERMISSION + ["", ""], "dialog"),
            (QUESTION, "dialog"),
            (QUESTION + ["", " " * 60 + "~/work"], "dialog"),  # A sidebar reaches lower.
            (["  ┃  a prompt sent earlier", "", "     Hi.", "", "  loading"], "busy"),
            (["  ┃  1. hello", "", "   ⬝⬝■■⬝⬝⬝⬝ esc interrupt"], "busy"),
            (["  ┃  ⠙ git status", "  ┃", "", "  ⬝⬝■■⬝⬝⬝⬝ esc interrupt"], "busy"),
            # 34 columns: the options are cut, and so are the keys.
            ([" ┃  △ Permission required", " ┃", " ┃  $ git --version", " ┃", " ┃   Allow once   Always allow   R", " ┃",
              " ┃  ctrl+f fullscreen  ⇆ select  e", " ┃"], "dialog"),
            ([" ┃  3. Type your own answer", " ┃", " ┃  enter submit  esc close", " ┃"], "dialog"),
        ):
            with self.subTest(rows=rows[-2:]):
                self.assertEqual(OPENCODE.screen_state(rows), expected)

    def test_excerpt_is_the_question_alone(self):
        text = OPENCODE.dialog_excerpt(PERMISSION[:-1] + ["  ┃" + " " * 60 + "~/work"])
        self.assertTrue(text.strip().startswith("△ Permission required"), text)
        self.assertIn("$ git --version", text)
        self.assertNotIn("⠙", text)
        self.assertNotIn("~/work", text)
        self.assertRegex(OPENCODE.dialog_excerpt(QUESTION), r"(?m)^\s*2\. Blue$")


class HistoryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "opencode" / "opencode.db"
        self.path.parent.mkdir()
        env = mock.patch.dict(os.environ, XDG_DATA_HOME=tmp.name)
        env.start()
        self.addCleanup(env.stop)

    def fill(self, messages):
        db = sqlite3.connect(self.path)
        db.execute("CREATE TABLE session_message (id, session_id, type, seq, time_created, data)")
        db.execute("CREATE TABLE session_part (message_id, session_id, ordinal, type, data)")
        for seq, (kind, data, *parts) in enumerate(messages):
            db.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?)",
                       (f"msg_{seq}", SESSION, kind, seq, 1798701957000 + seq, json.dumps(data)))
            for ordinal, part in enumerate(parts):
                db.execute("INSERT INTO session_part VALUES (?,?,?,?,?)",
                           (f"msg_{seq}", SESSION, ordinal, part["type"], json.dumps(part)))
        db.commit()
        db.close()

    def read(self, **more):
        return OPENCODE.read_history(SESSION, path=OPENCODE.transcript_path(SESSION), **more)

    def test_conversation(self):
        tool = lambda name, given, **state: {"type": "tool", "name": name, "state": {"input": given, **state}}
        self.fill([
            ("user", {"text": "hello", "files": [{"name": "a.png"}]}),
            ("assistant", {"model": MODEL}, {"type": "reasoning", "text": "hidden"}, {"type": "text", "text": "Looking."},
             tool("shell", {"command": "git status"})),
            ("assistant", {"model": MODEL}, tool("execute", {"code": "x"}, metadata={
                "toolCalls": [{"tool": "orrery-hub.send_message", "input": {"subject": "Hi"}}]})),
            ("assistant", {"model": MODEL}, tool("question", {"questions": [{"question": "Which?"}]}),
             tool("edit", "half a str")),
            ("assistant", {"model": {**MODEL, "variant": "high"}}, {"type": "text", "text": "Done."}),
            ("idle", {"outcome": "succeeded"}),
            ("compaction", {"status": "completed"}),
            ("shell", {"command": "dir"}),
            ("idle", {"outcome": "failed", "error": {"message": "no credit"}}),
        ])
        items = self.read()
        self.assertEqual([(i["role"], i["text"]) for i in items], [
            ("user", "hello\n[a.png]"), ("assistant", "Looking."), ("assistant", "Done."),
            ("system", "— conversation compacted —"), ("user", "!dir"), ("system", "— failed: no credit —")])
        self.assertEqual([(t["name"], t["summary"]) for t in items[1]["tools"]], [
            ("shell", "git status"), ("orrery-hub.send_message", "Hi"), ("question", "Which?"), ("edit", "")])
        self.assertEqual((items[1]["model"], items[1]["effort"]), ("local/qwen", ""))
        self.assertTrue(items[0]["ts"].startswith("2026-12-31T") and items[0]["ts"].endswith("Z"))
        self.assertEqual(OPENCODE.model_used(SESSION), ("local/qwen", "high"))
        self.assertEqual([i["text"] for i in self.read(limit=1)], ["— failed: no credit —"])

    def test_nothing_to_read(self):
        self.assertIsNone(OPENCODE.transcript_path(SESSION))  # No file.
        self.assertEqual(OPENCODE.model_used(SESSION), (None, None))
        self.path.write_bytes(b"")  # Another version: the tables are missing.
        self.assertEqual(self.read(), [])
        self.assertEqual(OPENCODE.model_used(SESSION), (None, None))
        self.path.write_bytes(b"not a database" * 100)
        self.assertEqual(self.read(), [])


if __name__ == "__main__":
    unittest.main()
