"""B6-Lite: authenticated, metadata-free Previous window action - focused regressions."""
import re
import unittest
from pathlib import Path

from aiohttp.test_utils import AioHTTPTestCase

from tests import helpers as H

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "web" / "index.html").read_text(encoding="utf-8")


class PrevWindowServerTests(AioHTTPTestCase):
    async def get_application(self):
        self.ctl = H.FakeController()
        return H.make_app(ctl=self.ctl, pin="1234")

    async def _auth(self, ws):
        await ws.receive_json()  # auth_required
        await ws.send_json({"t": "auth", "pin": "1234"})
        while True:
            m = await ws.receive_json()
            if m.get("t") == "auth_ok":
                return

    async def test_unauthenticated_has_no_effect(self):
        async with self.client.ws_connect("/ws") as ws:
            await ws.receive_json()
            await ws.send_json({"t": "prev_window"})
            await ws.send_json({"t": "ping"})
            self.assertEqual([c for c in self.ctl.calls if c[0] == "combo"], [])

    async def test_authenticated_sends_single_alt_tab_and_fixed_result(self):
        async with self.client.ws_connect("/ws") as ws:
            await self._auth(ws)
            await ws.send_json({"t": "prev_window"})
            while True:
                m = await ws.receive_json()
                if m.get("t") == "prev_window_result":
                    break
            self.assertEqual(m, {"t": "prev_window_result", "ok": True})
            self.assertEqual([c for c in self.ctl.calls if c[0] == "combo"],
                             [("combo", (["alt", "tab"],))])

    async def test_extra_fields_rejected_without_input(self):
        async with self.client.ws_connect("/ws") as ws:
            await self._auth(ws)
            await ws.send_json({"t": "prev_window", "keys": ["win", "d"]})
            while True:
                m = await ws.receive_json()
                if m.get("t") == "prev_window_result":
                    break
            self.assertEqual(m, {"t": "prev_window_result", "ok": False, "code": "invalid_request"})
            self.assertEqual([c for c in self.ctl.calls if c[0] == "combo"], [])

    async def test_rate_limited_second_tap(self):
        async with self.client.ws_connect("/ws") as ws:
            await self._auth(ws)
            for _ in range(2):
                await ws.send_json({"t": "prev_window"})
            results = []
            while len(results) < 2:
                m = await ws.receive_json()
                if m.get("t") == "prev_window_result":
                    results.append(m)
            self.assertTrue(results[0]["ok"])
            self.assertEqual(results[1], {"t": "prev_window_result", "ok": False, "code": "rate_limited"})
            self.assertEqual(len([c for c in self.ctl.calls if c[0] == "combo"]), 1)

    async def test_result_goes_only_to_requester(self):
        async with self.client.ws_connect("/ws") as a, self.client.ws_connect("/ws") as b:
            await self._auth(a)
            await self._auth(b)
            await a.send_json({"t": "prev_window"})
            while (await a.receive_json()).get("t") != "prev_window_result":
                pass
            await b.send_json({"t": "ping"})
            while True:
                m = await b.receive_json()
                self.assertNotEqual(m.get("t"), "prev_window_result")
                if m.get("t") == "pong":
                    break


class PrevWindowClientTests(unittest.TestCase):
    def test_button_and_handler_present(self):
        self.assertIn('id="prevWindowBtn"', HTML)
        self.assertIn('t: "prev_window"', HTML)
        self.assertIn('case "prev_window_result"', HTML)

    def test_sw_cache_bumped(self):
        sw = (ROOT / "web" / "sw.js").read_text(encoding="utf-8")
        m = re.search(r'const CACHE = "laptop-remote-v(\d+)";', sw)
        self.assertGreaterEqual(int(m.group(1)), 10)


if __name__ == "__main__":
    unittest.main()
