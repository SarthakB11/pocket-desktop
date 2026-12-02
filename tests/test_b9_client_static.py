"""B9 log-tail card: structural checks on web/index.html. No browser."""
import re
import unittest
from pathlib import Path

HTML = (Path(__file__).resolve().parent.parent / "web" / "index.html").read_text(encoding="utf-8")


def b9_block():
    m = re.search(r"B9 log tail: manual snapshots only.*?Key/combo handlers", HTML, re.S)
    assert m, "B9 client block not found"
    return m.group(0)


class LogTailClientTest(unittest.TestCase):
    def test_button_hidden_until_catalog(self):
        self.assertIn('id="dkLog"', HTML)
        self.assertRegex(HTML, r'class="dockbtn hidden" id="dkLog"')
        self.assertIn('case "log_tail_catalog"', HTML)
        self.assertIn('case "log_tail_result"', HTML)

    def test_server_text_only_reaches_text_sinks(self):
        block = b9_block()
        for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "console."):
            self.assertNotIn(bad, block)
        self.assertNotIn("querySelector", block)
        self.assertIn("logOut.textContent = typeof msg.text", block)

    def test_request_is_manual_and_pathless(self):
        block = b9_block()
        self.assertNotIn("setInterval", block)
        self.assertEqual(block.count('t: "log_tail_get"'), 1)
        req = re.search(r'sendJSON\(\{ t: "log_tail_get".*?\}\)', block).group(0)
        self.assertNotIn("path", req)
        self.assertEqual(len(re.findall(r"sendJSON\(", block)), 1)

    def test_clear_triggers(self):
        block = b9_block()
        self.assertIn("setTimeout", block)
        self.assertIn("60000", block)
        self.assertIn("document.hidden", block)
        self.assertRegex(HTML, r"ws\.onclose = function \(\) \{[\s\S]{0,200}?logTailReset\(true\)")
        self.assertRegex(HTML, r'case "auth_fail":\s*logTailReset\(true\)')

    def test_no_persistence(self):
        block = b9_block()
        for bad in ("localStorage", "sessionStorage", "indexedDB", "caches.", "navigator.clipboard"):
            self.assertNotIn(bad, block)

    def test_accessible_status_and_fixed_choices(self):
        self.assertRegex(HTML, r'id="logStatus" role="status" aria-live="polite"')
        for n in ("20", "80", "200"):
            self.assertIn('<option value="%s"' % n, HTML)


if __name__ == "__main__":
    unittest.main()
