"""Unit tests for the CLI adapter registry, metadata, and MCP alignment."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

WINDOWS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WINDOWS))

from host import adapters, programs  # noqa: E402
from hub import mcp_server  # noqa: E402


class AdapterRegistryTest(unittest.TestCase):
    def test_registry_lists_expected_adapters(self):
        self.assertEqual(adapters.adapter_ids(), ("claude", "agy", "opencode", "codex"))
        self.assertEqual(programs.PROGRAMS, adapters.adapter_ids())
        self.assertEqual(adapters.get_adapter("claude"), adapters.CLAUDE)
        self.assertEqual(adapters.get_adapter("agy"), adapters.AGY)
        self.assertEqual(adapters.get_adapter("opencode"), adapters.OPENCODE)
        self.assertIsNone(adapters.find_adapter("unknown"))
        with self.assertRaises(ValueError):
            adapters.get_adapter("unknown")

    def test_metadata_contains_ui_fields(self):
        for adapter in adapters.all_adapters():
            meta = adapter.to_metadata(available=True)
            self.assertEqual(meta["id"], adapter.id)
            self.assertTrue(meta["label"])
            self.assertTrue(meta["engine_label"])
            self.assertTrue(meta["short_label"])
            self.assertTrue(meta["chip_color"])
            self.assertTrue(meta["chip_border"])
            self.assertIn("provider_badge", meta)
            self.assertIsInstance(meta["supports_model"], bool)
            self.assertIsInstance(meta["supports_history"], bool)
            self.assertIsInstance(meta["intercept_ctrl_v"], bool)
            self.assertTrue(meta["available"])

        claude_meta = adapters.CLAUDE.to_metadata(available=False)
        self.assertTrue(claude_meta["supports_history"])
        self.assertTrue(claude_meta["supports_model"])
        self.assertIn("opus", [m["id"] for m in claude_meta["models"]])
        self.assertIn("medium", claude_meta["efforts"])
        self.assertEqual(claude_meta["image_paste_key"], "\x1bv")
        self.assertTrue(claude_meta["intercept_ctrl_v"])

        agy_meta = adapters.AGY.to_metadata(available=False)
        self.assertTrue(agy_meta["supports_history"])
        self.assertTrue(agy_meta["supports_model"])
        self.assertEqual(agy_meta["image_paste_key"], "\x16")
        self.assertFalse(agy_meta["intercept_ctrl_v"])

        oc_meta = adapters.OPENCODE.to_metadata(available=False)
        self.assertTrue(oc_meta["supports_history"])
        self.assertTrue(oc_meta["supports_model"])
        self.assertEqual(oc_meta["efforts"], [])
        self.assertIsNone(oc_meta["image_paste_key"])
        self.assertFalse(oc_meta["intercept_ctrl_v"])

    def test_agy_models_are_fetched_once_and_kept_on_failure(self):
        from unittest import mock

        from host.adapters.agy import AgyAdapter

        agy = AgyAdapter()
        self.assertEqual(agy.available_models(), [])
        listing = ("Fetching available models...\ngemini-a-high\tGemini A (High)\ngemini-a-low\tGemini A (Low)\n"
                   "gemini-a-xhigh\tGemini A (XHigh)\norchestrator-b\tOrchestrator (B)\norchestrator-b\tagain\n")
        models = [dict(id="gemini-a", label="Gemini A", efforts=["low", "high", "xhigh"]),
                  dict(id="orchestrator-b", label="Orchestrator (B)", efforts=[])]
        run = mock.Mock(return_value=mock.Mock(returncode=0, stdout=listing))
        with mock.patch.object(agy, "find_executable", return_value="agy.exe"):
            self.assertTrue(agy.refresh_models(runner=run))
            self.assertEqual(agy.available_models(), models)
            for failing in (mock.Mock(side_effect=OSError), mock.Mock(return_value=mock.Mock(returncode=1, stdout="")),
                            mock.Mock(return_value=mock.Mock(returncode=0, stdout="please sign in"))):
                self.assertFalse(agy.refresh_models(runner=failing))
        self.assertEqual(agy.available_models(), models)
        with mock.patch.object(agy, "find_executable", return_value=None):
            self.assertFalse(agy.refresh_models(runner=run))

    def test_model_suggestions_are_asked_for_again(self):
        import asyncio
        from unittest import mock

        from host import server

        class Cli:
            id, calls = "x", 0

            def find_executable(self):
                return "x.exe"

            def refresh_models(self):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("odd answer")
                return self.calls > 2

        cli, waits = Cli(), []

        async def sleep(seconds):
            waits.append(seconds)
            if len(waits) == 4:
                raise asyncio.CancelledError

        with mock.patch.object(server.adapters, "all_adapters", return_value=[cli]), \
                mock.patch.object(server.asyncio, "sleep", sleep), self.assertRaises(asyncio.CancelledError):
            asyncio.run(server.fetch_models())
        self.assertEqual(waits, [server.MODELS_RETRY] * 2 + [server.MODELS_EVERY] * 2)

    def test_model_used_is_the_one_of_the_latest_answer(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest import mock

        def claude(model, **content):
            block = dict(type="text", text="hi") if not content else dict(type="tool_use", name="Bash", input={})
            return dict(type="assistant", message=dict(role="assistant", model=model, content=[block]))

        def agy(model):
            return dict(type="PLANNER_RESPONSE", content="hi", model=model)

        cases = [
            (adapters.CLAUDE, [claude("claude-a"), claude("claude-b", tool=True)], ("claude-b", None)),
            (adapters.CLAUDE, [dict(claude("claude-a"), effort="low"), claude("<synthetic>")], ("claude-a", "low")),
            (adapters.CLAUDE, [dict(claude("claude-a"), effort="low"), dict(claude("claude-a", tool=True), effort="max")],
             ("claude-a", "max")),
            (adapters.CLAUDE, [dict(claude("claude-sub"), isSidechain=True)], (None, None)),
            (adapters.AGY, [agy("gemini-a-low"), agy("gemini-b-high")], ("gemini-b", "high")),
            (adapters.AGY, [agy("gemini-orchestrator")], ("gemini-orchestrator", None)),
            (adapters.AGY, [dict(type="PLANNER_RESPONSE", content="an older agy")], (None, None)),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for i, (adapter, records, expected) in enumerate(cases):
                path = Path(tmp) / f"{i}.jsonl"
                path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
                with self.subTest(i=i), mock.patch.object(adapter, "transcript_path", return_value=path):
                    self.assertEqual(adapter.model_used("any"), expected)
        self.assertEqual(adapters.CLAUDE.model_used(None), (None, None))
        self.assertEqual(adapters.OPENCODE.model_used("ses_none"), (None, None))

    def test_model_and_effort_are_chosen_apart(self):
        from unittest import mock

        from host.adapters.agy import AgyAdapter

        claude = adapters.CLAUDE.clean_choice
        self.assertEqual(claude("opus", "High"), ("opus", "high"))
        self.assertEqual(claude("", "low"), (None, "low"))
        self.assertEqual(claude("claude-x", None), ("claude-x", None))
        self.assertEqual(claude("claude-opus-5-5", "xhigh"), ("claude-opus-5-5", "xhigh"))
        self.assertIn("Opus 5.5", [m["label"] for m in adapters.CLAUDE.available_models()])
        for model, effort in (("claude-opus-4-6", "xhigh"), ("claude-haiku-4-5", "low")):
            with self.assertRaises(ValueError):
                claude(model, effort)
        for effort in ("turbo", "--resume"):
            with self.assertRaises(ValueError):
                claude("opus", effort)
        with self.assertRaises(ValueError):
            adapters.OPENCODE.clean_choice("ollama/x", "high")

        agy = AgyAdapter()
        with mock.patch.object(agy, "_models", [dict(id="gemini-a", label="A", efforts=["low", "xhigh"]),
                                                dict(id="orchestrator", label="O", efforts=[])]):
            self.assertEqual(agy.clean_choice("gemini-a", "xhigh"), ("gemini-a", "xhigh"))
            self.assertEqual(agy.clean_choice("gemini-a-low", None), ("gemini-a", "low"))
            self.assertEqual(agy.clean_choice("gemini-a-low", "xhigh"), ("gemini-a", "xhigh"))
            for model, effort in (("gemini-a", "high"), ("orchestrator", "low")):
                with self.assertRaises(ValueError):
                    agy.clean_choice(model, effort)

    def test_model_name_cannot_be_an_option(self):
        self.assertEqual(adapters.CLAUDE.clean_model(" opus "), "opus")
        self.assertIsNone(adapters.CLAUDE.clean_model("  "))
        for bad in ("--dangerously-skip-permissions", "a\nb", "x" * 201):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                adapters.AGY.clean_model(bad)

    def test_terminal_control_hooks(self):
        self.assertEqual(adapters.CLAUDE.filter_viewer_input("abc\x1b[?2027;0$y"), "abc\x1b[?2027;0$y")
        self.assertEqual(adapters.AGY.filter_viewer_input("abc\x1b[?2027;0$y\x1b[?1u"), "abc")
        self.assertEqual(adapters.OPENCODE.interrupt_sequences("idle"), [("\x1b", 0.0)])
        self.assertEqual(adapters.OPENCODE.interrupt_sequences("busy"), [("\x1b", 0.0), ("\x1b", 0.15)])
        self.assertEqual(adapters.CLAUDE.interrupt_sequences("busy"), [("\x1b", 0.0)])

    def test_mcp_server_uses_adapter_definitions(self):
        self.assertEqual(mcp_server.CLI_EXES, adapters.all_cli_exes())
        self.assertEqual(mcp_server.CLI_EXES, frozenset({"claude.exe", "agy.exe", "opencode.exe", "codex.exe"}))
        self.assertEqual(mcp_server.program_of("claude-code"), "claude")
        self.assertEqual(mcp_server.program_of("Antigravity CLI"), "agy")
        self.assertEqual(mcp_server.program_of("gemini-cli"), "agy")
        self.assertEqual(mcp_server.program_of("opencode-tui"), "opencode")
        self.assertEqual(mcp_server.program_of("codex-mcp-client"), "codex")
        self.assertEqual(mcp_server.program_of("Some Custom Client!"), "some-custom-client")
        self.assertEqual(mcp_server.program_of(""), "client")


if __name__ == "__main__":
    unittest.main()
