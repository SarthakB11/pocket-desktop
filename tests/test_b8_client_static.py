"""B8 file-pull card and service worker: structural checks. No browser."""
import re
import unittest
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"
HTML = (WEB / "index.html").read_text(encoding="utf-8")
SW = (WEB / "sw.js").read_text(encoding="utf-8")


def b8_block():
    m = re.search(r"B8 file pull: capability-gated download.*?end B8 file pull", HTML, re.S)
    assert m, "B8 client block not found"
    return m.group(0)


class FilePullClientTest(unittest.TestCase):
    def test_button_hidden_until_catalog(self):
        self.assertRegex(HTML, r'class="dockbtn hidden" id="dkFile"')
        self.assertIn('case "file_catalog"', HTML)
        self.assertIn('case "file_pull_token"', HTML)
        self.assertIn('case "file_pull_result"', HTML)

    def test_panel_markup_accessible(self):
        self.assertIn('id="filePanel"', HTML)
        self.assertRegex(HTML, r'id="fileStatus" role="status" aria-live="polite"')
        self.assertIn('id="fileSel"', HTML)

    def test_server_strings_only_reach_text_sinks(self):
        block = b8_block()
        for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "console."):
            self.assertNotIn(bad, block)
        self.assertIn("textContent", block)

    def test_no_persistence(self):
        block = b8_block()
        for bad in ("localStorage", "sessionStorage", "indexedDB", "caches."):
            self.assertNotIn(bad, block)

    def test_request_is_manual_pathless_and_single(self):
        block = b8_block()
        self.assertNotIn("setInterval", block)
        self.assertEqual(block.count('t: "file_pull_request"'), 1)
        self.assertEqual(len(re.findall(r"sendJSON\(", block)), 1)
        req = re.search(r'sendJSON\(\{ t: "file_pull_request".*?\}\)', block).group(0)
        self.assertNotIn("path", req)

    def test_download_uses_header_token_over_http_not_ws(self):
        block = b8_block()
        # Token redeemed over GET /file via a request header, never the URL.
        self.assertIn('"X-File-Token"', block)
        self.assertRegex(block, r'fetch\("/file"')
        # Saved through a transient anchor download, not a cached/stored value.
        self.assertIn(".download = alias", block)
        self.assertIn("revokeObjectURL", block)


class ServiceWorkerTest(unittest.TestCase):
    def test_cache_bumped_to_v11_or_higher(self):
        m = re.search(r'const CACHE = "laptop-remote-v(\d+)";', SW)
        self.assertIsNotNone(m)
        self.assertGreaterEqual(int(m.group(1)), 11)

    def test_download_route_excluded_from_cache(self):
        self.assertIn('url.pathname === "/file"', SW)


if __name__ == "__main__":
    unittest.main()
