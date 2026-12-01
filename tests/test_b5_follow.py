"""Focused checks for the B5 client-local Follow mode.

Static structure checks read web/index.html as text. The pure decision
functions (between the FC-PURE markers) are executed with node when it is
available and skipped otherwise. No browser is used.
"""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"
HTML = (WEB / "index.html").read_text(encoding="utf-8")
SW = (WEB / "sw.js").read_text(encoding="utf-8")


def b5_block():
    start = HTML.index("B5: client-local follow mode")
    end = HTML.index("B2: client-local terminal viewport", start)
    return HTML[start:end]


def pure_js():
    b = b5_block()
    return b[b.index("FC-PURE-BEGIN"):b.index("/* FC-PURE-END")]


def run_node(expr):
    """Evaluate expr (JSON-serialisable) against the pure follow functions."""
    script = pure_js().split("*/", 1)[1] + "\nconsole.log(JSON.stringify(" + expr + "));"
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True,
                         timeout=20, check=True).stdout
    return json.loads(out)


class StaticTest(unittest.TestCase):
    def test_button_is_accessible_and_off_by_default(self):
        self.assertRegex(HTML, r'id="dkFollow"[^>]*aria-label="Follow changes"')
        self.assertRegex(HTML, r'id="dkFollow"[^>]*aria-pressed="false"')
        self.assertRegex(HTML, r'id="dkJump"[^>]*aria-label="Jump to latest"')
        self.assertIn("var followOn = false;", b5_block())

    def test_sampler_is_guarded_and_uses_small_canvas_only(self):
        draw = HTML[HTML.index("function drawFrame"):HTML.index("function layoutCanvas")]
        self.assertIn("if (followOn) followSample(bitmap);", draw)
        b = b5_block()
        self.assertEqual(b.count("willReadFrequently"), 1)
        self.assertEqual(b.count("getImageData"), 1)
        self.assertNotRegex(draw, r"willReadFrequently|getImageData")
        self.assertIn("if (!followOn) return;", b)

    def test_only_shared_view_path_moves_the_view(self):
        b = b5_block()
        self.assertIn("viewCenterOn(", b)
        self.assertNotRegex(b, r"viewTx\s*[-+]?=[^=]|viewTy\s*[-+]?=[^=]|viewScale\s*[-+]?=[^=]")
        self.assertNotIn("mapLayer", b)
        self.assertNotIn("mapPoint", b)

    def test_no_wire_traffic_no_lowpower_or_terminal_mutation(self):
        b = b5_block()
        for bad in ("sendJSON", "ws.send", "setLowPower", "terminalRect =", "termPrevView"):
            self.assertNotIn(bad, b)

    def test_persisted_pref_is_try_guarded(self):
        b = b5_block()
        self.assertIn('"mla_follow"', b)
        self.assertRegex(b, r"try \{[^}]*mla_follow|try \{[^}]*FOLLOW_KEY")

    def test_cleanup_hooks(self):
        onclose = HTML[HTML.index("ws.onclose = function"):][:200]
        self.assertIn("fcRelease();", onclose)
        info = HTML[HTML.index('case "info":'):][:500]
        self.assertIn("fcReset();", info)
        self.assertIn("fcRelease", b5_block()[b5_block().index("function followSet"):])

    def test_announces_state_and_uses_existing_live_region(self):
        b = b5_block()
        self.assertIn('tvAnnounce(on ? "Follow on"', b)
        self.assertIn("aria-pressed", b)

    def test_service_worker_cache_bumped(self):
        self.assertNotIn("laptop-remote-v8", SW)
        self.assertRegex(SW, r'const CACHE = "laptop-remote-v\d+"')

    def test_budget_growth_is_small(self):
        self.assertLess(len(b5_block().encode()), 10000)


@unittest.skipUnless(shutil.which("node"), "node not available")
class PureTest(unittest.TestCase):
    PRE = ("var W=96,H=54;function mk(v){var a=new Uint8Array(W*H);a.fill(v);return a;}"
           "function blk(a,cx,cy,v){for(var y=cy*6;y<cy*6+6;y++)for(var x=cx*6;x<cx*6+6;x++)a[y*W+x]=v;}")

    def ev(self, body):
        return run_node("(function(){" + self.PRE + body + "})()")

    def test_gate_is_at_most_4hz(self):
        self.assertEqual(run_node("[fcGate(1000,0),fcGate(1100,1000),fcGate(1250,1000)]"),
                         [True, False, True])

    def test_localized_change_target(self):
        r = self.ev("var p=mk(10),c=mk(10);blk(c,12,7,200);return fcDiff(p,c,null,null);")
        self.assertEqual(r, {"x0": 0.75, "y0": 7 / 9, "x1": 13 / 16, "y1": 8 / 9})

    def test_jpeg_noise_rejected(self):
        r = self.ev("var p=mk(10),c=mk(10);for(var i=0;i<c.length;i++)c[i]=10+(i%3);return fcDiff(p,c,null,null);")
        self.assertIsNone(r)

    def test_global_change_is_scene(self):
        r = self.ev("return fcDiff(mk(10),mk(200),null,null);")
        self.assertEqual(r, {"scene": True})

    def test_clip_ignores_outside_changes(self):
        r = self.ev("var c=mk(10);blk(c,15,8,250);return fcDiff(mk(10),c,null,{x:0,y:0,w:0.5,h:0.5});")
        self.assertIsNone(r)

    def test_cursor_cell_ignored(self):
        r = self.ev("var c=mk(10);blk(c,3,3,250);return fcDiff(mk(10),c,{cx:3,cy:3},null);")
        self.assertIsNone(r)

    def test_decide_holdoff_pointer_and_rate(self):
        bb = "{x0:0.9,y0:0.9,x1:0.95,y1:0.95}"
        vis = "{x:0,y:0,w:0.3,h:0.3}"
        r = run_node(
            "[fcDecide(%s,%s,10000,{lastManual:9000,lastMove:-1e9,down:false},null),"
            "fcDecide(%s,%s,20000,{lastManual:-1e9,lastMove:-1e9,down:true},null),"
            "fcDecide(%s,%s,20000,{lastManual:-1e9,lastMove:19800,down:false},null),"
            "fcDecide(%s,%s,20000,{lastManual:-1e9,lastMove:-1e9,down:false},null)]"
            % ((bb, vis) * 4))
        self.assertEqual(r[:3], [None, None, None])
        self.assertIsNotNone(r[3])

    def test_decide_inside_band_no_move_and_clip_clamp(self):
        st = "{lastManual:-1e9,lastMove:-1e9,down:false}"
        r = run_node(
            "[fcDecide({x0:0.14,y0:0.14,x1:0.16,y1:0.16},{x:0,y:0,w:0.3,h:0.3},5e4,%s,null),"
            "fcDecide({x0:0.9,y0:0.9,x1:1,y1:1},{x:0,y:0,w:0.3,h:0.3},5e4,%s,{x:0,y:0,w:0.5,h:0.5})]"
            % (st, st))
        self.assertIsNone(r[0])
        self.assertLessEqual(r[1]["nx"], 0.5)
        self.assertLessEqual(r[1]["ny"], 0.5)


if __name__ == "__main__":
    unittest.main()
