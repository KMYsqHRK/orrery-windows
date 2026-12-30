"""RESUME reopens the agent's own conversation, never just the folder's newest."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

WINDOWS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WINDOWS))

from host import conversations, programs  # noqa: E402
from host.sessions import Manager  # noqa: E402


class Env:
    """Set environment variables for a block, then put the old values back."""

    def __init__(self, **values):
        self.values, self.old = values, {}

    def __enter__(self):
        for key, value in self.values.items():
            self.old[key] = os.environ.get(key)
            os.environ[key] = value

    def __exit__(self, *exc):
        for key, value in self.old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def agy_conversation(folder: Path, workspace: str) -> str:
    """A stand-in for one of Antigravity's conversation files."""
    cid = str(uuid.uuid4())
    db = sqlite3.connect(folder / f"{cid}.db")
    db.execute("CREATE TABLE trajectory_metadata_blob (id TEXT, data BLOB)")
    uri = "file:///" + workspace.replace("\\", "/")
    blob = b"\n\xdd\x01\n7" + uri.encode() + b"\x127" + uri.encode() + b"\x1a[\n\x0fKMY/orrery"
    db.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (blob,))
    db.commit()
    db.close()
    return cid


class BuildTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = Env(ORRERY_WIN_STATE=self.tmp.name, ORRERY_CLAUDE=sys.executable,
                       ORRERY_AGY=sys.executable, ORRERY_OPENCODE=sys.executable,
                       CLAUDE_CONFIG_DIR=self.tmp.name)
        self.env.__enter__()

    def tearDown(self):
        self.env.__exit__()
        self.tmp.cleanup()

    def flag(self, launch, name):
        return launch.argv[launch.argv.index(name) + 1] if name in launch.argv else None

    def test_claude_new_resume_and_unsaved(self):
        fresh = programs.build("claude", "alice")
        self.assertTrue(conversations.valid(fresh.conversation))
        self.assertEqual(self.flag(fresh, "--session-id"), fresh.conversation)

        saved = str(uuid.uuid4())
        transcript = Path(self.tmp.name) / "projects" / "C--work" / f"{saved}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("{}\n", encoding="utf-8")
        resumed = programs.build("claude", "alice", resume=True, conversation=saved)
        self.assertEqual((self.flag(resumed, "--resume"), resumed.conversation), (saved, saved))

        # Never prompted, so Claude saved nothing: start it again under the same id.
        unused = str(uuid.uuid4())
        again = programs.build("claude", "alice", resume=True, conversation=unused)
        self.assertEqual((self.flag(again, "--session-id"), self.flag(again, "--resume")), (unused, None))

        for launch in (fresh, resumed, again):
            self.assertNotIn("--continue", launch.argv)

    def test_agy(self):
        cid = str(uuid.uuid4())
        resumed = programs.build("agy", "bob", resume=True, conversation=cid,
                                 extra_args=["--model", "gemini-2.5-pro"])
        self.assertEqual(self.flag(resumed, "--conversation"), cid)
        self.assertEqual(resumed.env.get("AGY_CLI_DISABLE_AUTO_UPDATE"), "true")
        self.assertEqual(resumed.argv[-2:], ["--model", "gemini-2.5-pro"])
        unknown = programs.build("agy", "bob", resume=True)
        self.assertEqual((unknown.conversation, self.flag(unknown, "--conversation")), (None, None))
        self.assertNotIn("--continue", unknown.argv)
        claude = programs.build("claude", "alice")
        self.assertNotIn("AGY_CLI_DISABLE_AUTO_UPDATE", claude.env)

    def test_model_is_passed_on_every_start(self):
        for program in ("claude", "agy"):
            for resume in (False, True):
                launch = programs.build(program, "alice", resume=resume, model="some-model")
                self.assertEqual(self.flag(launch, "--model"), "some-model")
            self.assertIsNone(self.flag(programs.build(program, "alice"), "--model"))
            self.assertIsNone(self.flag(programs.build(program, "alice"), "--effort"))
            self.assertEqual(self.flag(programs.build(program, "alice", effort="low"), "--effort"), "low")

    def test_agy_helper_subprocesses_use_no_window(self):
        from unittest import mock

        done = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch("host.programs.subprocess.run", return_value=done) as run_mock:
            programs.agy_hub_registered()
            programs.register_agy_hub()
        self.assertEqual(run_mock.call_count, 2)
        for call in run_mock.call_args_list:
            self.assertEqual(call.kwargs.get("creationflags"), programs.NO_WINDOW)

    def test_opencode_launch_resume_and_config_merge(self):
        fresh = programs.build("opencode", "curie", model="ollama/qwen3:32b", hub_db=r"C:\tmp\hub.db")
        self.assertTrue(conversations.valid(fresh.conversation, "opencode"))
        self.assertIn("--standalone", fresh.argv)
        self.assertNotIn("--continue", fresh.argv)
        self.assertEqual(self.flag(fresh, "--session"), fresh.conversation)
        cfg = json.loads(fresh.env["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(cfg["model"], "ollama/qwen3:32b")
        server = cfg["mcp"]["servers"]["orrery-hub"]
        self.assertEqual(server["type"], "local")
        self.assertEqual(server["command"][-4:], ["--agent", "curie", "--db", r"C:\tmp\hub.db"])
        self.assertIn({"action": "orrery-hub_*", "resource": "*", "effect": "allow"}, cfg["permissions"])

        saved = "ses_AbCdEf0123456789XyZ"
        resumed = programs.build("opencode", "curie", resume=True, conversation=saved)
        self.assertEqual((self.flag(resumed, "--session"), resumed.conversation), (saved, saved))

        with Env(OPENCODE_CONFIG_CONTENT=json.dumps({
            "mcp": {"servers": {"other": {"type": "remote", "url": "https://example.com/mcp"}}},
            "permissions": [{"action": "shell", "resource": "git *", "effect": "allow"}],
        })):
            merged = programs.build("opencode", "curie")
        mcfg = json.loads(merged.env["OPENCODE_CONFIG_CONTENT"])
        self.assertIn("other", mcfg["mcp"]["servers"])
        self.assertIn("orrery-hub", mcfg["mcp"]["servers"])
        self.assertEqual(len(mcfg["permissions"]), 2)

    def test_opencode_models_reads_jsonc_config(self):
        cfg_dir = Path(self.tmp.name) / "xdg" / "opencode"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "opencode.jsonc").write_text(
            '{\n'
            '  // Local models\n'
            '  "model": "ollama/qwen3:32b",\n'
            '  "providers": {\n'
            '    "ollama": {"models": {"qwen3:32b": {}, "gemma3:27b": {},}},\n'
            '    "lmstudio": {"models": {"deepseek-r1": {"name": "a,}"}}},\n'
            '  },\n'
            '}\n',
            encoding="utf-8",
        )
        with Env(XDG_CONFIG_HOME=str(Path(self.tmp.name) / "xdg"), OPENCODE_CONFIG="",
                 OPENCODE_CONFIG_CONTENT=""):
            models = programs.opencode_models()
        self.assertIn("ollama/qwen3:32b", models)
        self.assertIn("ollama/gemma3:27b", models)
        self.assertIn("lmstudio/deepseek-r1", models)


class WorkspaceTest(unittest.TestCase):
    def test_folder_must_match_exactly(self):
        with tempfile.TemporaryDirectory() as tmp:
            cid = agy_conversation(Path(tmp), r"C:\Users\me\orrery")
            path = Path(tmp) / f"{cid}.db"
            self.assertTrue(conversations.agy_workspace_is(path, r"c:\users\me\orrery"))
            self.assertFalse(conversations.agy_workspace_is(path, r"C:\Users\me\orr"))
            other = agy_conversation(Path(tmp), r"C:\Users\me\orrery-old")
            self.assertFalse(conversations.agy_workspace_is(Path(tmp) / f"{other}.db", r"C:\Users\me\orrery"))
            sub = agy_conversation(Path(tmp), r"C:\Users\me\orrery\app")
            self.assertFalse(conversations.agy_workspace_is(Path(tmp) / f"{sub}.db", r"C:\Users\me\orrery"))


class FakeSession:
    program, status = "agy", "running"

    def __init__(self, started):
        self.started_ts = started
        self.enters = []


class TrackAgyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.convs = root / "conversations"
        self.convs.mkdir()
        self.work, self.elsewhere = root / "work", root / "elsewhere"
        self.work.mkdir()
        self.elsewhere.mkdir()
        self.env = Env(ORRERY_WIN_STATE=str(root), ORRERY_AGY_CONVERSATIONS=str(self.convs))
        self.env.__enter__()
        self.manager = Manager(asyncio.get_running_loop(), hub_db=str(root / "hub.db"))
        self.manager.create("bob", "agy", str(self.work))
        self.session = self.manager.sessions["bob"] = FakeSession(time.time() - 5)

    async def asyncTearDown(self):
        self.manager.hub.close()
        self.env.__exit__()
        self.tmp.cleanup()

    async def track(self):
        await asyncio.get_running_loop().run_in_executor(None, self.manager.track_agy)
        await asyncio.sleep(0)  # Let the assignment scheduled on the loop run.
        return self.manager.agents["bob"].conversation

    async def test_takes_the_conversation_its_enter_began(self):
        agy_conversation(self.convs, str(self.elsewhere))  # Another folder: never bob's.
        self.assertIsNone(await self.track())  # No Enter typed yet: nothing is bob's.
        self.session.enters.append(time.time())
        mine = agy_conversation(self.convs, str(self.work))
        self.assertEqual(await self.track(), mine)
        reloaded = Manager(asyncio.get_running_loop(), hub_db=self.manager.hub_db)
        reloaded.hub.close()
        self.assertEqual(reloaded.agents["bob"].conversation, mine)  # Kept in agents.json.

    async def test_never_takes_another_agents_conversation(self):
        self.manager.create("carol", "agy", str(self.work))
        self.session.enters.append(time.time())
        theirs = agy_conversation(self.convs, str(self.work))
        self.manager.conversation_seen("carol", theirs)
        self.assertIsNone(await self.track())

    async def test_same_folder_agents_match_nearest_enter(self):
        from unittest import mock

        self.manager.create("carol", "agy", str(self.work))
        carol_session = self.manager.sessions["carol"] = FakeSession(1000.0)
        self.session.started_ts = 1000.0
        self.session.enters.append(1010.0)
        carol_session.enters.append(1015.0)
        cid_bob = agy_conversation(self.convs, str(self.work))
        cid_carol = agy_conversation(self.convs, str(self.work))
        found = [
            (cid_bob, 1010.5, self.convs / f"{cid_bob}.db"),
            (cid_carol, 1015.5, self.convs / f"{cid_carol}.db"),
        ]
        with mock.patch("host.conversations.new_agy_conversations", return_value=found):
            await self.track()
        self.assertEqual(self.manager.agents["bob"].conversation, cid_bob)
        self.assertEqual(self.manager.agents["carol"].conversation, cid_carol)

    async def test_same_folder_ambiguous_enters_are_not_guessed(self):
        from unittest import mock

        self.manager.create("carol", "agy", str(self.work))
        carol_session = self.manager.sessions["carol"] = FakeSession(1000.0)
        self.session.started_ts = 1000.0
        self.session.enters.append(1010.0)
        carol_session.enters.append(1010.3)
        cid = agy_conversation(self.convs, str(self.work))
        found = [(cid, 1010.6, self.convs / f"{cid}.db")]
        with mock.patch("host.conversations.new_agy_conversations", return_value=found):
            await self.track()
        self.assertIsNone(self.manager.agents["bob"].conversation)
        self.assertIsNone(self.manager.agents["carol"].conversation)


class ClaudeHistoryTest(unittest.TestCase):
    def test_reads_turns_and_folds_tools(self):
        import json
        from host import conversations

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "11111111-1111-1111-1111-111111111111.jsonl"
            lines = [
                json.dumps({"type": "user", "timestamp": "2026-12-05T01:00:00Z",
                            "message": {"content": "hello claude"}}),
                json.dumps({"type": "user", "isMeta": True, "timestamp": "2026-12-05T01:00:01Z",
                            "message": {"content": "meta ignored"}}),
                json.dumps({"type": "assistant", "timestamp": "2026-12-05T01:00:02Z",
                            "message": {"content": [{"type": "thinking", "thinking": "secret"}]}}),
                json.dumps({"type": "assistant", "timestamp": "2026-12-05T01:00:03Z",
                            "message": {"content": [{"type": "text", "text": "Checking files."}]}}),
                json.dumps({"type": "assistant", "timestamp": "2026-12-05T01:00:04Z",
                            "message": {"content": [{"type": "tool_use", "name": "Read",
                                                     "input": {"file_path": "host/server.py"}}]}}),
                json.dumps({"type": "user", "timestamp": "2026-12-05T01:00:05Z",
                            "message": {"content": [{"type": "tool_result", "content": "ok"}]}}),
                "{not valid json",
                json.dumps({"type": "assistant", "timestamp": "2026-12-05T01:00:06Z",
                            "message": {"content": [{"type": "text", "text": "All done!"}]}}),
            ]
            p.write_text("\n".join(lines), encoding="utf-8")
            items = conversations.read_claude_history(p.stem, path=p)
            self.assertEqual(len(items), 3)
            self.assertEqual((items[0]["role"], items[0]["text"]), ("user", "hello claude"))
            self.assertEqual(items[1]["role"], "assistant")
            self.assertEqual(items[1]["text"], "Checking files.")
            self.assertEqual(items[1]["tools"], [{"name": "Read", "summary": "host/server.py"}])
            self.assertEqual((items[2]["role"], items[2]["text"]), ("assistant", "All done!"))

    def test_incremental_cache_clip_and_filters(self):
        import json
        from host import conversations

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "22222222-2222-2222-2222-222222222222.jsonl"
            big = "x" * (conversations.MAX_HISTORY_TEXT + 500)
            lines = [
                json.dumps({"type": "user", "isSidechain": True, "timestamp": "2026-12-05T01:00:00Z",
                            "message": {"content": "sidechain ignored"}}),
                json.dumps({"type": "user", "isCompactSummary": True, "timestamp": "2026-12-05T01:00:01Z",
                            "message": {"content": "long summary"}}),
                json.dumps({"type": "user", "timestamp": "2026-12-05T01:00:02Z",
                            "message": {"content": "<command-name>/clear</command-name>"}}),
                json.dumps({"type": "assistant", "timestamp": "2026-12-05T01:00:03Z",
                            "message": {"content": [{"type": "text", "text": big}]}}),
            ]
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
            items = conversations.read_claude_history(p.stem, path=p)
            self.assertEqual(len(items), 2)
            self.assertEqual(items[0]["role"], "system")
            self.assertTrue(items[1]["truncated"])
            self.assertLess(len(items[1]["text"]), len(big))

            # Append one new turn; incremental reader picks it up.
            with p.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "timestamp": "2026-12-05T01:00:04Z",
                                     "message": {"content": "follow up"}}) + "\n")
            items2 = conversations.read_claude_history(p.stem, path=p)
            self.assertEqual(len(items2), 3)
            self.assertEqual((items2[2]["role"], items2[2]["text"]), ("user", "follow up"))

    def test_incremental_read_after_empty_initial_items_does_not_drop_first_user_line(self):
        import json
        from host import conversations

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "33333333-3333-3333-3333-333333333333.jsonl"
            p.write_text(json.dumps({"type": "file-history-snapshot", "snapshot": {}}) + "\n", encoding="utf-8")
            self.assertEqual(conversations.read_claude_history(p.stem, path=p), [])
            with p.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "user", "timestamp": "2026-12-05T01:00:10Z",
                                     "message": {"content": "first real prompt"}}) + "\n")
            items = conversations.read_claude_history(p.stem, path=p)
            self.assertEqual(len(items), 1)
            self.assertEqual((items[0]["role"], items[0]["text"]), ("user", "first real prompt"))


class AgyHistoryTest(unittest.TestCase):
    def test_reads_agy_turns_and_folds_tool_calls(self):
        import json
        from host import conversations

        with tempfile.TemporaryDirectory() as tmp:
            cid = "44444444-4444-4444-4444-444444444444"
            p = Path(tmp) / cid / ".system_generated" / "logs" / "transcript.jsonl"
            p.parent.mkdir(parents=True)
            lines = [
                json.dumps({"type": "USER_INPUT", "created_at": "2026-12-05T02:00:00Z",
                            "content": "<USER_REQUEST>\nhello agy\n</USER_REQUEST>\n"
                                       "<ADDITIONAL_METADATA>\nlocal time: 2026-12-05\n</ADDITIONAL_METADATA>"}),
                json.dumps({"type": "SYSTEM_MESSAGE", "created_at": "2026-12-05T02:00:01Z",
                            "content": "system notice ignored"}),
                json.dumps({"type": "PLANNER_RESPONSE", "created_at": "2026-12-05T02:00:02Z",
                            "content": "Let me check.", "thinking": "internal"}),
                json.dumps({"type": "PLANNER_RESPONSE", "created_at": "2026-12-05T02:00:03Z",
                            "tool_calls": [{"name": "run_command",
                                            "args": {"CommandLine": "pytest -q", "toolSummary": "Run tests"}}]}),
                json.dumps({"type": "GENERIC", "created_at": "2026-12-05T02:00:04Z",
                            "content": "tool output ignored"}),
                json.dumps({"type": "PLANNER_RESPONSE", "created_at": "2026-12-05T02:00:05Z",
                            "content": "All green!", "truncated_fields": ["content"]}),
            ]
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
            with Env(ORRERY_AGY_BRAIN=tmp):
                self.assertEqual(conversations.agy_transcript(cid), p)
                items = conversations.read_agy_history(cid)
            self.assertEqual(len(items), 3)
            self.assertEqual((items[0]["role"], items[0]["text"]), ("user", "hello agy"))
            self.assertNotIn("ADDITIONAL_METADATA", items[0]["text"])
            self.assertEqual(items[1]["role"], "assistant")
            self.assertEqual(items[1]["text"], "Let me check.")
            self.assertEqual(items[1]["tools"], [{"name": "run_command", "summary": "Run tests"}])
            self.assertEqual((items[2]["role"], items[2]["text"]), ("assistant", "All green!"))
            self.assertTrue(items[2]["truncated"])


if __name__ == "__main__":
    unittest.main()
