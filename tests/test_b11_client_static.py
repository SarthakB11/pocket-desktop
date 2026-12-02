"""B11 event card: structural checks on web/index.html and sw.js. No browser."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
SW = (ROOT / "web" / "sw.js").read_text(encoding="utf-8")


def block():
    m = re.search(r"B11 event rules: arm.*?(?=\n        /\* =+\n         \* B9)", HTML, re.S)
    assert m, "B11 client block not found"
    return m.group(0)


class EventClientTest(unittest.TestCase):
    def test_hidden_until_catalog(self):
        self.assertRegex(HTML, r'class="dockbtn hidden" id="dkEvt"')
        self.assertIn('case "event_rules"', HTML)
        self.assertIn('case "event_fired"', HTML)

    def test_server_text_only_reaches_text_sinks(self):
        b = block()
        for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "console.",
                    "localStorage", "sessionStorage", "setInterval"):
            self.assertNotIn(bad, b)

    def test_request_carries_only_id_and_bool(self):
        sends = re.findall(r"sendJSON\((\{.*?\})\)", block())
        self.assertEqual(sends, ['{ t: "event_arm", id: it.id, on: it.armed !== true }'])

    def test_status_is_accessible_and_cache_bumped(self):
        self.assertRegex(HTML, r'id="evStatus" role="status" aria-live="polite"')
        self.assertGreaterEqual(int(re.search(r'laptop-remote-v(\d+)', SW).group(1)), 12)


if __name__ == "__main__":
    unittest.main()
