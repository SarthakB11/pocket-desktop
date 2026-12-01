"""Structural checks on the web client. No browser: these read web/index.html and sw.js as text."""
import json
import re
import unittest
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"
HTML = (WEB / "index.html").read_text(encoding="utf-8")
SW = (WEB / "sw.js").read_text(encoding="utf-8")
LABELS = ["Enter", "Esc", "Tab", "Shift+Tab", "Ctrl+C", "Up", "Down", "y", "n", "Continue"]


def agent_keys_block():
    m = re.search(r"var AGENT_KEYS = \[(.*?)\n        \];", HTML, re.S)
    assert m, "AGENT_KEYS not found"
    return m.group(1)


class AgentKeysTest(unittest.TestCase):
    def test_row_and_toggle_exist_and_are_labelled(self):
        self.assertIn('id="agentKeys"', HTML)
        self.assertRegex(HTML, r'id="agentKeysToggle"[^>]*aria-controls="agentKeys"')
        self.assertRegex(HTML, r'id="agentKeysToggle"[^>]*aria-expanded="false"')
        self.assertRegex(HTML, r'id="agentKeys"[^>]*role="toolbar"[^>]*aria-label=')

    def test_all_labels_in_order(self):
        found = re.findall(r'label: "([^"]+)"', agent_keys_block())
        self.assertEqual(found, LABELS)

    def test_y_and_n_are_key_events_not_text(self):
        block = agent_keys_block()
        self.assertRegex(block, r'label: "y",[^\n]*action: \{ key: "y" \}')
        self.assertRegex(block, r'label: "n",[^\n]*action: \{ key: "n" \}')

    def test_continue_is_text_then_enter(self):
        block = agent_keys_block()
        self.assertRegex(block, r'chord: \[\{ text: "continue" \}, \{ key: "enter" \}\]')

    def test_reuses_existing_row_builder_and_safe_rendering(self):
        self.assertIn("buildCCRow(agentKeysRow, AGENT_KEYS)", HTML)
        builder = HTML[HTML.index("function buildCCRow"):HTML.index("buildCCRow(ccEssential")]
        self.assertIn("textContent", builder)
        self.assertNotIn("innerHTML", builder)

    def test_hidden_while_soft_keyboard_open(self):
        self.assertRegex(HTML, r"#app\.kb #agentKeys\s*\{\s*display:\s*none")
        self.assertIn('classList.toggle("kb"', HTML)

    def test_service_worker_cache_bumped(self):
        m = re.search(r'const CACHE = "laptop-remote-v(\d+)";', SW)
        self.assertIsNotNone(m)
        self.assertGreaterEqual(int(m.group(1)), 8)


if __name__ == "__main__":
    unittest.main()
