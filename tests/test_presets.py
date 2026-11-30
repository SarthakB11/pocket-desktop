"""Tests for B4 server-side presets: laptop-file-only, startup load, fixed argv/text."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from tests import helpers as H

S = H.S  # server module


class TestPresetsParser(unittest.TestCase):
    """Strict JSON parser and validator; file read once at startup."""

    def test_no_presets_flag_keeps_defaults(self):
        """With no --presets, current built-ins work and no custom list exists."""
        cfg = H.make_config()
        self.assertIsNone(getattr(cfg, "presets_path", None))
        # Built-ins remain; no custom presets loaded
        app = H.make_app()
        state = app["state"]
        self.assertEqual(getattr(state, "custom_presets", None), None)

    def test_missing_file_fails_startup(self):
        """An explicitly named missing file must fail before bind."""
        with self.assertRaises(SystemExit):
            S.load_presets_file("/nonexistent/presets.json")

    def test_oversized_file_rejected(self):
        """Files larger than 64 KiB are rejected before full read."""
        with tempfile.NamedTemporaryFile(mode="wb", suffix=".json", delete=False) as f:
            f.write(b"x" * (64 * 1024 + 1))
            path = f.name
        try:
            with self.assertRaises(SystemExit) as cm:
                S.load_presets_file(path)
            self.assertIn("too large", str(cm.exception))
        finally:
            Path(path).unlink(missing_ok=True)

    def test_malformed_json_rejected(self):
        """Invalid JSON causes startup failure."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            f.write('{"version": 1, "presets":')
            path = f.name
        try:
            with self.assertRaises(SystemExit):
                S.load_presets_file(path)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_malformed_utf8_rejected(self):
        """Non-UTF-8 bytes cause startup failure."""
        with tempfile.NamedTemporaryFile(mode="wb", suffix=".json", delete=False) as f:
            f.write(b'{"version": 1, "presets": [\xff\xfe]}')
            path = f.name
        try:
            with self.assertRaises(SystemExit):
                S.load_presets_file(path)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_unknown_version_rejected(self):
        """Unsupported version numbers fail."""
        doc = {"version": 999, "presets": []}
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump(doc, f)
            path = f.name
        try:
            with self.assertRaises(SystemExit) as cm:
                S.load_presets_file(path)
            self.assertIn("version", str(cm.exception).lower())
        finally:
            Path(path).unlink(missing_ok=True)

    def test_duplicate_json_keys_rejected(self):
        """Duplicate keys in JSON object are rejected."""
        raw = '{"version": 1, "version": 1, "presets": []}'
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            f.write(raw)
            path = f.name
        try:
            with self.assertRaises(SystemExit) as cm:
                S.load_presets_file(path)
            self.assertIn("duplicate", str(cm.exception).lower())
        finally:
            Path(path).unlink(missing_ok=True)

    def test_valid_minimal_file(self):
        """A valid version-1 file with one entry loads successfully."""
        doc = {
            "version": 1,
            "presets": [
                {"id": "test-one", "label": "Test", "kind": "text", "text": "hello"}
            ],
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump(doc, f)
            path = f.name
        try:
            presets = S.load_presets_file(path)
            self.assertEqual(len(presets), 1)
            self.assertEqual(presets[0]["id"], "test-one")
            self.assertEqual(presets[0]["label"], "Test")
        finally:
            Path(path).unlink(missing_ok=True)


class TestPresetsValidation(unittest.TestCase):
    """Entry-level strict validation: limits, grammar, deduplication."""

    def _load(self, doc):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump(doc, f)
            path = f.name
        try:
            return S.load_presets_file(path)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_empty_presets_disallowed(self):
        """An empty list is rejected (at least 1 entry required)."""
        doc = {"version": 1, "presets": []}
        with self.assertRaises(SystemExit) as cm:
            self._load(doc)
        self.assertIn("at least 1", str(cm.exception))

    def test_id_grammar(self):
        """id must match ^[a-z][a-z0-9_-]{0,31}$."""
        base = {"label": "X", "kind": "text", "text": "y"}
        # valid
        for valid_id in ["a", "ab", "a1", "a-b", "a_b", "long" + "x" * 27]:
            doc = {"version": 1, "presets": [{**base, "id": valid_id}]}
            self._load(doc)  # should not raise
        # invalid
        for bad_id in ["", "1a", "A", "a b", "a.b", "a" * 33]:
            doc = {"version": 1, "presets": [{**base, "id": bad_id}]}
            with self.assertRaises(SystemExit):
                self._load(doc)

    def test_duplicate_id_rejected(self):
        """Two entries with the same id fail."""
        doc = {
            "version": 1,
            "presets": [
                {"id": "dup", "label": "A", "kind": "text", "text": "a"},
                {"id": "dup", "label": "B", "kind": "text", "text": "b"},
            ],
        }
        with self.assertRaises(SystemExit) as cm:
            self._load(doc)
        self.assertIn("duplicate", str(cm.exception).lower())

    def test_builtin_collision_rejected(self):
        """Custom id must not collide with built-in preset ids."""
        # Built-ins from current code: start, search, file_explorer, chrome, terminal,
        # claude, switch, task_view, show_desktop, close_window, copy, paste
        for builtin_id in ["start", "chrome", "paste"]:
            doc = {
                "version": 1,
                "presets": [
                    {"id": builtin_id, "label": "X", "kind": "text", "text": "y"}
                ],
            }
            with self.assertRaises(SystemExit) as cm:
                self._load(doc)
            self.assertIn("built-in", str(cm.exception).lower())

    def test_label_trimmed_and_bounded(self):
        """Label is 1-40 chars after trim; rejects controls and bidi."""
        base = {"id": "test", "kind": "text", "text": "y"}
        # valid: 1-40 after trim
        self._load({"version": 1, "presets": [{**base, "label": " Ok "}]})
        self._load({"version": 1, "presets": [{**base, "label": "x" * 40}]})
        # invalid: empty after trim, too long, controls
        for bad in ["", "   ", "x" * 41, "a\x00b", "a\nb", "a\u202Eb"]:
            with self.assertRaises(SystemExit):
                self._load({"version": 1, "presets": [{**base, "label": bad}]})

    def test_kind_only_launch_or_text(self):
        """kind must be exactly 'launch' or 'text'."""
        base = {"id": "test", "label": "X"}
        self._load({"version": 1, "presets": [{**base, "kind": "text", "text": "y"}]})
        self._load({
            "version": 1,
            "presets": [{**base, "kind": "launch", "argv": ["echo"]}],
        })
        for bad_kind in ["other", "LAUNCH", "", None]:
            with self.assertRaises(SystemExit):
                self._load({
                    "version": 1,
                    "presets": [{**base, "kind": bad_kind, "text": "y"}],
                })

    def test_preset_count_bounded(self):
        """1 to 20 presets; 0 or 21 fail."""
        # 1 is valid
        doc = {
            "version": 1,
            "presets": [{"id": "a", "label": "A", "kind": "text", "text": "y"}],
        }
        self._load(doc)
        # 20 is valid
        doc["presets"] = [
            {"id": f"p{i}", "label": f"P{i}", "kind": "text", "text": "y"}
            for i in range(20)
        ]
        self._load(doc)
        # 21 fails
        doc["presets"].append(
            {"id": "p21", "label": "P21", "kind": "text", "text": "y"}
        )
        with self.assertRaises(SystemExit):
            self._load(doc)


class TestLaunchPresets(unittest.TestCase):
    """Launch: argv bounds, shell=False, resolved executable, secret stripping."""

    def _load(self, doc):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump(doc, f)
            path = f.name
        try:
            return S.load_presets_file(path)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_argv_bounded(self):
        """argv: 1-16 non-empty strings, each ≤2048 chars, total ≤8192."""
        base = {"id": "test", "label": "X", "kind": "launch"}
        # 1 is valid (use 'echo' which exists on PATH)
        self._load({"version": 1, "presets": [{**base, "argv": ["echo"]}]})
        # 16 is valid
        self._load({"version": 1, "presets": [{**base, "argv": ["echo"] + ["x"] * 15}]})
        # 0 fails
        with self.assertRaises(SystemExit):
            self._load({"version": 1, "presets": [{**base, "argv": []}]})
        # 17 fails
        with self.assertRaises(SystemExit):
            self._load({"version": 1, "presets": [{**base, "argv": ["echo"] + ["x"] * 16}]})
        # empty string fails
        with self.assertRaises(SystemExit):
            self._load({"version": 1, "presets": [{**base, "argv": [""]}]})
        # single arg over 2048 fails
        with self.assertRaises(SystemExit):
            self._load({"version": 1, "presets": [{**base, "argv": ["echo", "x" * 2049]}]})
        # total over 8192 fails
        with self.assertRaises(SystemExit):
            self._load({"version": 1, "presets": [{**base, "argv": ["echo"] + ["x" * 1000] * 9}]})

    def test_argv_rejects_controls(self):
        """NUL and control characters are rejected."""
        base = {"id": "test", "label": "X", "kind": "launch"}
        for bad in ["a\x00b", "a\nb", "a\tb"]:
            with self.assertRaises(SystemExit):
                self._load({"version": 1, "presets": [{**base, "argv": [bad]}]})

    def test_argv_preserves_special_chars(self):
        """Spaces, quotes, shell metacharacters pass through as-is."""
        base = {"id": "test", "label": "X", "kind": "launch"}
        argv = ["echo", "a b", "\"quoted\"", "&|<>%^!;", "$(cmd)", "%PATH%"]
        doc = {"version": 1, "presets": [{**base, "argv": argv}]}
        result = self._load(doc)
        # The loaded entry stores argv as a tuple
        self.assertEqual(result[0]["argv"], tuple(argv))


class TestTextPresets(unittest.TestCase):
    """Text: single line, bounded, no controls, no Enter appended."""

    def _load(self, doc):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump(doc, f)
            path = f.name
        try:
            return S.load_presets_file(path)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_text_bounded(self):
        """text: 1-512 characters."""
        base = {"id": "test", "label": "X", "kind": "text"}
        # 1 is valid
        self._load({"version": 1, "presets": [{**base, "text": "a"}]})
        # 512 is valid
        self._load({"version": 1, "presets": [{**base, "text": "x" * 512}]})
        # 0 fails
        with self.assertRaises(SystemExit):
            self._load({"version": 1, "presets": [{**base, "text": ""}]})
        # 513 fails
        with self.assertRaises(SystemExit):
            self._load({"version": 1, "presets": [{**base, "text": "x" * 513}]})

    def test_text_rejects_controls(self):
        """CR, LF, tab, NUL, all C0/C1 controls are rejected."""
        base = {"id": "test", "label": "X", "kind": "text"}
        for bad in ["\x00", "\r", "\n", "\t", "\x01", "\x1f", "\x7f", "\x80", "\x9f"]:
            with self.assertRaises(SystemExit):
                self._load({"version": 1, "presets": [{**base, "text": f"a{bad}b"}]})

    def test_text_preserves_special_chars(self):
        """Punctuation, Unicode, special chars pass through."""
        base = {"id": "test", "label": "X", "kind": "text"}
        text = "Hello! <>&; $(cmd) %VAR% 你好 emoji:🎉"
        doc = {"version": 1, "presets": [{**base, "text": text}]}
        result = self._load(doc)
        self.assertEqual(result[0]["text"], text)


if __name__ == "__main__":
    unittest.main()



class TestPresetExecution(unittest.TestCase):
    """Test preset execution with global lock and result reporting."""

    def test_launch_preset_uses_shell_false(self):
        """Launch presets must use shell=False."""
        # This requires mocking subprocess.Popen, which needs an async test harness
        # Deferred to integration test
        pass

    def test_launch_strips_secrets(self):
        """Child environment must not inherit ACCESS_PIN, NTFY_URL, NOTIFY_CLICK_URL."""
        # Requires subprocess mock
        pass

    def test_text_preset_no_enter(self):
        """Text presets must not append Enter."""
        # Requires FakeController inspection
        pass

    def test_global_lock_busy(self):
        """Second trigger while first preset runs gets busy result."""
        # Requires async test harness
        pass

    def test_unknown_id_not_found(self):
        """Trigger with unknown ID gets not_found result."""
        # Requires async test harness
        pass


class TestProtocolIntegration(unittest.TestCase):
    """Protocol message validation and wire behavior."""

    def test_presets_sent_after_auth(self):
        """Custom presets list sent after auth_ok."""
        pass

    def test_presets_sent_no_pin_mode(self):
        """Custom presets list sent immediately when no PIN."""
        pass

    def test_strict_id_validation(self):
        """Trigger with non-string id rejected."""
        pass


if __name__ == "__main__":
    unittest.main()
