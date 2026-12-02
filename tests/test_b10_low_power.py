"""B10 low-power behavior: real client code run under node, real server state over WS.

The client block (LOW_POWER_* through setLowPower) is extracted from
web/index.html and executed with stubbed DOM/WebSocket/localStorage; it is
skipped when node is unavailable. No browser is used.
"""
import asyncio
import json
import shutil
import subprocess
import unittest
from pathlib import Path

from aiohttp.test_utils import AioHTTPTestCase

from tests import helpers as H

S = H.S
HTML = (Path(__file__).resolve().parent.parent / "web" / "index.html").read_text(encoding="utf-8")


def b10_js():
    a = HTML.index('var LOW_POWER_KEY')
    b = HTML.index("dkLowPowerBtn.addEventListener", a)
    return HTML[a:b]


def defaults_js():
    a = HTML.index("function applyServerQDefaults")
    return HTML[a:HTML.index("function handleControlMessage", a)]


def info_restore_js():
    """The `info` branch that re-applies a stored low-power flag after reconnect."""
    a = HTML.index('case "info":')
    return HTML[a:HTML.index('case "auth_required":', a)]


HARNESS = r"""
var sent = [], store = %(store)s, toggled = [], attrs = {};
var localStorage = { getItem: function (k) { return k in store ? store[k] : null; },
                     setItem: function (k, v) { store[k] = String(v); } };
function el(v) { return { value: v, disabled: false, textContent: "",
  setAttribute: function (k, x) { attrs[k] = x; },
  classList: { toggle: function (c, on) { toggled.push(on); } } }; }
var dkLowPowerBtn = el(), lowPowerBadge = el();
var qQuality = el(70), qFps = el(15), qWidth = el(1280);
var qQualityVal = el(), qFpsVal = el(), qWidthVal = el();
var WebSocket = { OPEN: 1 }; var ws = { readyState: 1 };
function confirm() { return true; }
function sendJSON(o) { sent.push(o); }
var timers = [];
function setTimeout(f) { timers.push(f); }
var slidersUserTouched = false, lowPowerNeedsRestore = false;
%(code)s
%(body)s
console.log(JSON.stringify(%(out)s));
"""


def run(body, out, store=None, extra=""):
    script = HARNESS % {"store": json.dumps(store or {}), "code": b10_js() + defaults_js() + extra,
                        "body": body, "out": out}
    r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    if r.returncode:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout)


@unittest.skipUnless(shutil.which("node"), "node not available")
class ClientBehavior(unittest.TestCase):
    def test_enable_sends_5fps_q50_and_locks_sliders(self):
        r = run("qFps.value = 24; qQuality.value = 85; qWidth.value = 1920; setLowPower(true);",
                "{sent: sent, fpsOff: qFps.disabled, qOff: qQuality.disabled, store: store}")
        self.assertEqual(r["sent"], [{"t": "q", "fps": 5, "quality": 50}])
        self.assertTrue(r["fpsOff"] and r["qOff"])
        self.assertEqual(r["store"]["mla_lowpower"], "true")

    def test_disable_restores_the_saved_values(self):
        r = run("qFps.value = 24; qQuality.value = 85; qWidth.value = 1920;"
                "setLowPower(true); sent.length = 0; setLowPower(false);",
                "{sent: sent, off: qFps.disabled, store: store}")
        self.assertEqual(r["sent"], [{"t": "q", "fps": 24, "quality": 85, "width": 1920}])
        self.assertFalse(r["off"])
        self.assertEqual(r["store"]["mla_lowpower"], "false")

    def test_reconnect_reapplies_stored_flag_without_clobbering_normals(self):
        # stored flag set; server defaults arrive on `info`; low-power then re-sends 5/50
        r = run("applyServerQDefaults({fps: 15, quality: 70, width: 1280});"
                "var before = [normalFps, normalQuality, normalWidth];"
                "setLowPower(true);",
                "{active: lowPowerActive, sent: sent, before: before}", store={"mla_lowpower": "true"})
        self.assertTrue(r["active"])
        self.assertEqual(r["before"], [15, 70, 1280])
        self.assertEqual(r["sent"], [{"t": "q", "fps": 5, "quality": 50}])

    def test_not_stored_means_no_reapply_and_defaults_become_normals(self):
        r = run("applyServerQDefaults({fps: 12, quality: 60, width: 1000});",
                "{active: lowPowerActive, sent: sent, n: [normalFps, normalQuality, normalWidth]}")
        self.assertFalse(r["active"])
        self.assertEqual(r["sent"], [])
        self.assertEqual(r["n"], [12, 60, 1000])

    def test_info_branch_reapplies_once_per_connection(self):
        src = info_restore_js()
        # one deterministic pass of the reconnect path: info arrives twice
        r = run("var infoSeen = false, streamInfo = null;"
                "function startWatchdog(){} function layoutCanvas(){} function fcReset(){} function tvOnSourceChange(){}"
                "function h(msg){ switch (msg.t) { " + src + " } }"
                "h({t:'info', q:{fps:15, quality:70, width:1280}}); h({t:'info', q:{fps:15, quality:70, width:1280}});"
                "var n = timers.length; timers.slice().forEach(function(f){ f(); });",
                "{sent: sent, timers: n}", store={"mla_lowpower": "true"})
        self.assertEqual(r["timers"], 1)
        self.assertEqual(r["sent"], [{"t": "q", "fps": 5, "quality": 50}])


class ServerBehavior(AioHTTPTestCase):
    async def get_application(self):
        return H.make_app(pin="1234", fps=15, quality=70, width=1280)

    async def _login(self):
        ws = await self.client.ws_connect("/ws")
        await ws.receive_json()
        await ws.send_json({"t": "auth", "pin": "1234"})
        for _ in range(8):
            if (await asyncio.wait_for(ws.receive_json(), 2))["t"] == "auth_ok":
                return ws
        self.fail("no auth_ok")

    async def _settle(self, cond):
        for _ in range(100):
            if cond():
                return
            await asyncio.sleep(0.01)
        self.fail("state never settled")

    async def test_low_power_values_apply_restore_and_clamp(self):
        st = self.app["state"]
        ws = await self._login()
        await ws.send_json({"t": "q", "fps": 5, "quality": 50})
        await self._settle(lambda: st.fps == 5)
        self.assertEqual((st.fps, st.quality, st.target_width), (5, 50, 1280))
        self.assertTrue(st.force_encode)
        await ws.send_json({"t": "q", "fps": 24, "quality": 85, "width": 1920})
        await self._settle(lambda: st.fps == 24)
        self.assertEqual((st.fps, st.quality, st.target_width), (24, 85, 1920))
        await ws.send_json({"t": "q", "fps": 999, "quality": 0, "width": 5})
        await self._settle(lambda: st.fps == 30)
        self.assertEqual((st.fps, st.quality, st.target_width), (30, 85, 160))
        await ws.close()

    async def test_unauthenticated_q_changes_nothing(self):
        st = self.app["state"]
        ws = await self.client.ws_connect("/ws")
        await ws.receive_json()
        await ws.send_json({"t": "q", "fps": 5, "quality": 50})
        await asyncio.sleep(0.2)
        self.assertEqual((st.fps, st.quality), (15, 70))
        await ws.close()

    async def test_reset_only_when_last_authed_client_leaves(self):
        st = self.app["state"]
        a, b = await self._login(), await self._login()
        await a.send_json({"t": "q", "fps": 5, "quality": 50})
        await self._settle(lambda: st.fps == 5)
        await a.close()
        await asyncio.sleep(0.2)
        self.assertEqual((st.fps, st.quality), (5, 50))  # b still connected: shared stream kept
        await b.close()
        await self._settle(lambda: st.fps == 15)
        self.assertEqual((st.fps, st.quality, st.target_width), (15, 70, 1280))

    async def test_reconnect_after_reset_reapply_reaches_server_again(self):
        st = self.app["state"]
        a = await self._login()
        await a.send_json({"t": "q", "fps": 5, "quality": 50})
        await self._settle(lambda: st.fps == 5)
        await a.close()
        await self._settle(lambda: st.fps == 15)
        c = await self._login()  # the client re-sends low-power after `info`
        await c.send_json({"t": "q", "fps": 5, "quality": 50})
        await self._settle(lambda: st.fps == 5)
        self.assertEqual((st.fps, st.quality), (5, 50))
        await c.close()


if __name__ == "__main__":
    unittest.main()
