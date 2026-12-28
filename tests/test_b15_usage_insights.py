"""B15 usage insights: strict local store, protocol, retention and privacy."""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import AioHTTPTestCase

from tests import helpers as H

S = H.S
SENTINELS = ("SENTINEL_TYPED_TEXT", "SENTINEL_FILE_NAME.csv", "SENTINEL_HOST")


def valid_doc(month="2026-12", count=0):
    return {
        "version": 1,
        "months": {
            month: {name: count for name in S.USAGE_INSIGHT_COUNTERS},
        },
    }


class StoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.path = self.root / "usage.json"

    def _write(self, value):
        self.path.write_text(json.dumps(value), encoding="utf-8")

    def test_missing_file_stays_absent_and_starts_empty(self):
        store = S.load_usage_insights_state(str(self.path))
        self.assertTrue(store.available)
        self.assertEqual(store.months, {})
        self.assertFalse(self.path.exists())

    def test_strict_loader_rejects_bad_state_without_echoing_content(self):
        bad_documents = [
            {"version": 2, "months": {}},
            {"version": 1, "months": [], "extra": 1},
            {"version": 1, "months": {"2026-12": {"unknown": 0}}},
            {"version": 1, "months": {"2026-12": {name: True for name in S.USAGE_INSIGHT_COUNTERS}}},
            {"version": 1, "months": {"2026-12": {name: -1 for name in S.USAGE_INSIGHT_COUNTERS}}},
            {"version": 1, "months": {"2026-12": {name: S.USAGE_INSIGHT_MAX_COUNT + 1 for name in S.USAGE_INSIGHT_COUNTERS}}},
            {"version": 1, "months": {"2026-12": {name: 0 for name in S.USAGE_INSIGHT_COUNTERS}, "2026-11": {name: 0 for name in S.USAGE_INSIGHT_COUNTERS}, "2026-10": {name: 0 for name in S.USAGE_INSIGHT_COUNTERS}, "2026-09": {name: 0 for name in S.USAGE_INSIGHT_COUNTERS}}},
        ]
        for doc in bad_documents:
            self._write(doc)
            with self.subTest(doc=doc):
                store = S.load_usage_insights_state(str(self.path))
                self.assertFalse(store.available)
                self.assertNotIn("SENTINEL", store.reason)
        self.path.write_bytes(b'{"version":1,"version":1,"months":{}}')
        self.assertFalse(S.load_usage_insights_state(str(self.path)).available)
        self.path.write_bytes(b" " * (S.USAGE_INSIGHTS_MAX_BYTES + 1))
        self.assertFalse(S.load_usage_insights_state(str(self.path)).available)

    def test_rejects_served_web_path_and_requires_pin(self):
        web_path = Path(S.__file__).resolve().parent.parent / "web" / "usage-insights-test.json"
        with self.assertRaises(SystemExit):
            S.load_usage_insights_state(str(web_path))
        store = S.UsageInsights(str(self.path))
        with self.assertRaises(SystemExit):
            H.make_app(usage_insights=store)

    def test_retention_keeps_only_current_and_two_preceding_months(self):
        months = {
            "2026-09": {name: 1 for name in S.USAGE_INSIGHT_COUNTERS},
            "2026-10": {name: 2 for name in S.USAGE_INSIGHT_COUNTERS},
            "2026-11": {name: 3 for name in S.USAGE_INSIGHT_COUNTERS},
            "2026-12": {name: 4 for name in S.USAGE_INSIGHT_COUNTERS},
        }
        changed = S._usage_retain_months(months, "2026-12")
        self.assertTrue(changed)
        self.assertEqual(set(months), {"2026-10", "2026-11", "2026-12"})

    def test_atomic_write_is_small_owner_only_and_round_trips(self):
        store = S.UsageInsights(str(self.path))
        store.months = valid_doc(count=2)["months"]
        S._write_usage_insights(store)
        self.assertLessEqual(self.path.stat().st_size, S.USAGE_INSIGHTS_MAX_BYTES)
        self.assertEqual(self.path.stat().st_mode & 0o077, 0)
        loaded = S.load_usage_insights_state(str(self.path))
        self.assertTrue(loaded.available)
        self.assertEqual(loaded.months, store.months)


class UsageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addAsyncCleanup(self._tmp.cleanup)
        self.path = str(Path(self._tmp.name) / "usage.json")
        self.store = S.UsageInsights(self.path)
        self.app = H.make_app(pin="1234", usage_insights=self.store)

    async def test_only_fixed_successes_increment_without_payload(self):
        for name in S.USAGE_INSIGHT_COUNTERS:
            S.record_usage_insight(self.app, name, month="2026-12")
        self.assertEqual(self.store.months["2026-12"], {name: 1 for name in S.USAGE_INSIGHT_COUNTERS})
        self.assertNotIn("SENTINEL", json.dumps(self.store.months))
        with self.assertRaises(ValueError):
            S.record_usage_insight(self.app, "unknown", month="2026-12")

    async def test_failed_write_disables_only_insights(self):
        original = S._write_usage_insights
        S._write_usage_insights = lambda store: (_ for _ in ()).throw(OSError("SENTINEL_TYPED_TEXT"))
        try:
            self.store.months = valid_doc()["months"]
            self.store.dirty = True
            await S.flush_usage_insights(self.app)
        finally:
            S._write_usage_insights = original
        self.assertFalse(self.store.available)
        self.assertEqual(self.store.reason, "unavailable")


class FakeWS:
    closed = False

    def __init__(self):
        self.out = []

    async def send_json(self, value):
        self.out.append(value)


def add_client(app, authed=True):
    client = S.ClientRecord(ws=FakeWS(), lock=asyncio.Lock(), authed=authed, peer="127.0.0.1")
    app["state"].clients.add(client)
    return client


class ProtocolTests(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        store = S.UsageInsights(str(Path(self._tmp.name) / "usage.json"))
        return H.make_app(pin="1234", usage_insights=store)

    async def tearDownAsync(self):
        self._tmp.cleanup()
        await super().tearDownAsync()

    async def _login(self):
        ws = await self.client.ws_connect("/ws")
        self.assertEqual((await ws.receive_json())["t"], "auth_required")
        await ws.send_json({"t": "auth", "pin": "1234"})
        self.assertEqual((await ws.receive_json())["t"], "auth_ok")
        return ws

    async def _next(self, ws, message_type):
        for _ in range(8):
            message = await asyncio.wait_for(ws.receive_json(), 2)
            if message.get("t") == message_type:
                return message
        self.fail("no %s" % message_type)

    async def test_capability_and_summary_are_authenticated_and_private(self):
        ws = await self._login()
        self.assertEqual(await self._next(ws, "usage_insights_capability"), {"t": "usage_insights_capability"})
        await ws.send_json({"t": "usage_insights"})
        summary = await self._next(ws, "usage_insights_summary")
        self.assertEqual(set(summary), {"t", "status", "coverage", "items"})
        self.assertEqual(summary["status"], "ok")
        self.assertEqual({item["label"] for item in summary["items"]}, set(S.USAGE_INSIGHT_LABELS.values()))
        self.assertTrue(all(type(item["count"]) is int and item["count"] >= 0 for item in summary["items"]))
        blob = json.dumps(summary)
        for sentinel in SENTINELS:
            self.assertNotIn(sentinel, blob)
        self.assertLessEqual(len(blob.encode("utf-8")), S.USAGE_INSIGHTS_SUMMARY_MAX_BYTES)
        await ws.close()

    async def test_summary_and_clear_require_exact_pathless_messages(self):
        ws = await self._login()
        await self._next(ws, "usage_insights_capability")
        for bad in ({"t": "usage_insights", "path": "/tmp/x"}, {"t": "usage_insights_clear", "x": 1}):
            await ws.send_json(bad)
            result = await self._next(ws, "usage_insights_result")
            self.assertEqual(result, {"t": "usage_insights_result", "status": "invalid_request"})
        S.record_usage_insight(self.app, "send_text", month="2026-12")
        await ws.send_json({"t": "usage_insights_clear"})
        self.assertEqual(await self._next(ws, "usage_insights_clear_result"), {"t": "usage_insights_clear_result", "status": "ok"})
        summary = await self._next(ws, "usage_insights_summary")
        self.assertTrue(all(item["count"] == 0 for item in summary["items"]))
        await ws.close()

    async def test_unauthenticated_requests_are_ignored(self):
        ws = await self.client.ws_connect("/ws")
        await ws.receive_json()
        await ws.send_json({"t": "usage_insights"})
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(ws.receive_json(), 0.3)
        await ws.close()


if __name__ == "__main__":
    unittest.main()
