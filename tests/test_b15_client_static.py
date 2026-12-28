"""B15 usage-insights Settings card: structural privacy and UX checks."""
import re
import unittest
from pathlib import Path

HTML = (Path(__file__).resolve().parent.parent / "web" / "index.html").read_text(encoding="utf-8")


def b15_block():
    match = re.search(r"B15 usage insights:.*?end B15 usage insights", HTML, re.S)
    assert match, "B15 client block not found"
    return match.group(0)


class UsageInsightsClientTest(unittest.TestCase):
    def test_settings_card_is_hidden_until_server_advertises_it(self):
        self.assertRegex(HTML, r'id="usageInsights" class="hidden"')
        self.assertIn('case "usage_insights_capability"', HTML)
        self.assertIn('case "usage_insights_summary"', HTML)
        self.assertIn('case "usage_insights_clear_result"', HTML)

    def test_card_has_accessible_status_refresh_and_confirmed_clear(self):
        self.assertIn('id="usageInsightsRefresh"', HTML)
        self.assertIn('id="usageInsightsClear"', HTML)
        self.assertRegex(HTML, r'id="usageInsightsStatus" role="status" aria-live="polite"')
        block = b15_block()
        self.assertIn("confirm(", block)
        self.assertEqual(block.count('t: "usage_insights"'), 1)
        self.assertEqual(block.count('t: "usage_insights_clear"'), 1)

    def test_server_values_use_text_sinks_only(self):
        block = b15_block()
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "console."):
            self.assertNotIn(forbidden, block)
        self.assertIn("textContent", block)

    def test_block_has_no_persistence_polling_or_external_work(self):
        block = b15_block()
        for forbidden in ("localStorage", "sessionStorage", "indexedDB", "caches.", "setInterval", "fetch(", "XMLHttpRequest"):
            self.assertNotIn(forbidden, block)

    def test_render_hides_zero_rows_and_keeps_fixed_labels(self):
        block = b15_block()
        self.assertIn("item.count <= 0", block)
        self.assertIn("usageInsightsList.textContent", block)


if __name__ == "__main__":
    unittest.main()
