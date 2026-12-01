"""Structural checks on the B2 client-local terminal view. No browser: these
read web/index.html and sw.js as text and assert the invariant-critical
structures are present and wired through the single existing coordinate path.

Behavioural correctness that needs a running browser (actual rotated-input
coordinates, two-client isolation, real-device readability) is covered by the
out-of-repo Playwright harness and manual device checks, not here.
"""
import re
import unittest
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"
HTML = (WEB / "index.html").read_text(encoding="utf-8")
SW = (WEB / "sw.js").read_text(encoding="utf-8")


def b2_block():
    """The B2 terminal-view JS section, isolated so cross-feature coupling
    (e.g. to low-power) can be asserted against this slice only."""
    start = HTML.index("B2: client-local terminal viewport")
    end = HTML.index("* Boot", start)
    return HTML[start:end]


class ControlsTest(unittest.TestCase):
    def test_toggle_button_is_an_accessible_pressed_control(self):
        self.assertRegex(HTML, r'id="dkTerm"[^>]*aria-label="Terminal view"')
        self.assertRegex(HTML, r'id="dkTerm"[^>]*aria-pressed="false"')

    def test_save_and_clear_buttons_exist_and_are_labelled(self):
        self.assertRegex(HTML, r'id="dkTermSave"[^>]*aria-label="Save terminal view"')
        self.assertRegex(HTML, r'id="dkTermClear"[^>]*aria-label="Clear terminal view"')

    def test_live_region_is_outside_the_toolbar_so_it_announces_in_immersive(self):
        # aria-live inside #toolbar would be display:none in immersive mode and
        # never announce; the terminal status region must live outside it.
        self.assertRegex(HTML, r'id="termStatus"[^>]*aria-live="polite"')
        toolbar = HTML[HTML.index('<div id="toolbar">'):HTML.index('<div id="pinModal"')]
        self.assertNotIn('id="termStatus"', toolbar)


class SourceSpaceTest(unittest.TestCase):
    def test_rect_is_normalized_source_space_not_css_pixels(self):
        b = b2_block()
        # The saved rect is derived from the base rect + view transform, i.e.
        # source space, not getBoundingClientRect pixels.
        self.assertIn("function tvVisibleRect", b)
        self.assertIn("b.width * viewScale", b)
        self.assertNotIn("getBoundingClientRect", b)

    def test_fit_only_mutates_the_shared_view_transform(self):
        b = b2_block()
        fit = b[b.index("function tvFitRect"):b.index("function tvAnnounce")]
        for v in ("viewScale =", "viewTx =", "viewTy =", "clampView()", "applyViewTransform()"):
            self.assertIn(v, fit)

    def test_b2_adds_no_second_input_or_mapping_path(self):
        b = b2_block()
        # Exactly one inverse mapping exists in the whole client, and B2 reuses
        # it rather than computing its own click offset.
        self.assertEqual(HTML.count("function mapLayer"), 1)
        self.assertNotIn("function mapLayer", b)
        for sender in ("sendClick", "sendDown", "sendUp", "sendMove"):
            self.assertNotIn(sender, b)


class PersistenceTest(unittest.TestCase):
    def test_parse_is_guarded_and_versioned(self):
        b = b2_block()
        parse = b[b.index("function tvParseStored"):b.index("function tvLoad")]
        self.assertIn("JSON.parse", parse)
        self.assertIn("try", parse)
        self.assertIn("d.version !== TERM_VERSION", parse)

    def test_invalid_rect_is_rejected_or_clamped(self):
        b = b2_block()
        norm = b[b.index("function tvNormalizeRect"):b.index("function tvSourceAspect")]
        self.assertIn("isFinite", norm)
        self.assertIn("TERM_MIN", norm)        # reject degenerate/tiny rects
        self.assertIn("return null", norm)     # fail closed

    def test_material_aspect_ratio_change_invalidates(self):
        b = b2_block()
        self.assertIn("TERM_AR_TOL", b)
        self.assertRegex(b, r"Math\.abs\(d\.ar - curAr\)")

    def test_no_automatic_activation_on_load(self):
        b = b2_block()
        load = b[b.index("function tvLoad"):b.index("function tvSave")]
        self.assertNotIn("tvSetActive", load)
        self.assertNotIn("tvFitRect", load)


class StateContractTest(unittest.TestCase):
    def test_exit_restores_the_view_captured_on_entry(self):
        b = b2_block()
        setact = b[b.index("function tvSetActive"):b.index("function tvValidRectForUse")]
        self.assertIn("termPrevView = { scale: viewScale, tx: viewTx, ty: viewTy }", setact)
        self.assertIn("viewScale = termPrevView.scale", setact)

    def test_fit_and_actual_clear_terminal_pressed_state_recenter_keeps_it(self):
        # Fit and 1:1 exit terminal mode; recenter does not.
        self.assertRegex(HTML, r'dkFit"\)\.addEventListener\("click",\s*function\s*\(\)\s*\{\s*tvDeactivate\(\);\s*viewFit')
        self.assertRegex(HTML, r'dk11"\)\.addEventListener\("click",\s*function\s*\(\)\s*\{\s*tvDeactivate\(\);\s*viewActual')
        center = HTML[HTML.index('dkCenter").addEventListener'):]
        center = center[:center.index("});")]
        self.assertNotIn("tvDeactivate", center)

    def test_clear_restores_full_desktop(self):
        b = b2_block()
        clr = b[b.index("function tvClearAction"):]
        self.assertIn("tvClear()", clr)
        self.assertIn("viewFit()", clr)


class B10OrthogonalityTest(unittest.TestCase):
    def test_terminal_view_never_touches_low_power_stream_state(self):
        b = b2_block()
        self.assertNotIn("setLowPower", b)
        self.assertNotIn("lowPowerActive", b)
        self.assertNotIn('t: "q"', b)   # B2 sends no stream-parameter command

    def test_low_power_never_touches_terminal_state(self):
        lp = HTML[HTML.index("function setLowPower"):HTML.index("dkLowPowerBtn.addEventListener")]
        self.assertNotIn("terminalActive", lp)
        self.assertNotIn("tvSetActive", lp)
        self.assertNotIn("tvFitRect", lp)


class ServiceWorkerTest(unittest.TestCase):
    def test_cache_bumped_for_b2(self):
        m = re.search(r'const CACHE = "laptop-remote-v(\d+)";', SW)
        self.assertIsNotNone(m)
        self.assertGreaterEqual(int(m.group(1)), 8)


if __name__ == "__main__":
    unittest.main()
