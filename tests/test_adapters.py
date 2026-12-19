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
        self.assertEqual(adapters.adapter_ids(), ("claude", "agy", "opencode"))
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
        self.assertFalse(claude_meta["supports_model"])
        self.assertEqual(claude_meta["image_paste_key"], "\x1bv")
        self.assertTrue(claude_meta["intercept_ctrl_v"])

        agy_meta = adapters.AGY.to_metadata(available=False)
        self.assertTrue(agy_meta["supports_history"])
        self.assertFalse(agy_meta["supports_model"])
        self.assertEqual(agy_meta["image_paste_key"], "\x16")
        self.assertFalse(agy_meta["intercept_ctrl_v"])

        oc_meta = adapters.OPENCODE.to_metadata(available=False)
        self.assertFalse(oc_meta["supports_history"])
        self.assertTrue(oc_meta["supports_model"])
        self.assertIsNone(oc_meta["image_paste_key"])
        self.assertFalse(oc_meta["intercept_ctrl_v"])

    def test_terminal_control_hooks(self):
        self.assertEqual(adapters.CLAUDE.filter_viewer_input("abc\x1b[?2027;0$y"), "abc\x1b[?2027;0$y")
        self.assertEqual(adapters.AGY.filter_viewer_input("abc\x1b[?2027;0$y\x1b[?1u"), "abc")
        self.assertEqual(adapters.OPENCODE.interrupt_sequences("idle"), [("\x1b", 0.0)])
        self.assertEqual(adapters.OPENCODE.interrupt_sequences("busy"), [("\x1b", 0.0), ("\x1b", 0.15)])
        self.assertEqual(adapters.CLAUDE.interrupt_sequences("busy"), [("\x1b", 0.0)])

    def test_mcp_server_uses_adapter_definitions(self):
        self.assertEqual(mcp_server.CLI_EXES, adapters.all_cli_exes())
        self.assertEqual(mcp_server.CLI_EXES, frozenset({"claude.exe", "agy.exe", "opencode.exe"}))
        self.assertEqual(mcp_server.program_of("claude-code"), "claude")
        self.assertEqual(mcp_server.program_of("Antigravity CLI"), "agy")
        self.assertEqual(mcp_server.program_of("gemini-cli"), "agy")
        self.assertEqual(mcp_server.program_of("opencode-tui"), "opencode")
        self.assertEqual(mcp_server.program_of("Some Custom Client!"), "some-custom-client")
        self.assertEqual(mcp_server.program_of(""), "client")


if __name__ == "__main__":
    unittest.main()
