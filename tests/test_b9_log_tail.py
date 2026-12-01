"""B9-Lite log-tail: config loader, bounded reader, protocol, privacy."""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import AioHTTPTestCase

from tests import helpers as H

S = H.S


def _write(d, name, data):
    p = Path(d) / name
    p.write_bytes(data)
    return str(p)


class ConfigLoaderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = os.path.realpath(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.log = _write(self.d, "run.log", b"hello\n")

    def _cfg(self, doc, raw=None):
        data = raw if raw is not None else json.dumps(doc).encode()
        return _write(self.d, "lt.json", data)

    def _entry(self, **kw):
        e = {"id": "solver", "label": "Solver", "path": self.log}
        e.update(kw)
        return e

    def _load(self, doc, raw=None):
        return S.load_log_tail_config(self._cfg(doc, raw))

    def test_valid_config(self):
        out = self._load({"version": 1, "logs": [self._entry()]})
        self.assertEqual(out["solver"]["label"], "Solver")
        self.assertEqual(out["solver"]["path"], os.path.realpath(self.log))

    def test_rejects_bad_documents(self):
        e = self._entry()
        bad = [
            {"version": 2, "logs": [e]},
            {"version": 1, "logs": []},
            {"version": 1, "logs": [e], "x": 1},
            {"version": 1, "logs": [dict(e, extra=1)]},
            {"version": 1, "logs": [dict(e, id="Bad Id")]},
            {"version": 1, "logs": [dict(e, label="")]},
            {"version": 1, "logs": [dict(e, label="a" * 41)]},
            {"version": 1, "logs": [dict(e, label="a\x07b")]},
            {"version": 1, "logs": [dict(e, label="a\u202eb")]},
            {"version": 1, "logs": [e, e]},
            {"version": 1, "logs": [dict(e, id="l%d" % i) for i in range(9)]},
            {"version": 1, "logs": [dict(e, path="relative.log")]},
            {"version": 1, "logs": [dict(e, path=self.d + "/../" + os.path.basename(self.d) + "/run.log")]},
            {"version": 1, "logs": [dict(e, path=self.d)]},
            {"version": 1, "logs": [dict(e, path=self.d + "/missing.log")]},
            {"version": 1, "logs": [dict(e, path="//host/share/x.log")]},
            {"version": 1, "logs": [dict(e, path="\\\\.\\COM1")]},
            [1],
        ]
        for doc in bad:
            with self.subTest(doc=str(doc)[:60]), self.assertRaises(SystemExit):
                self._load(doc)

    def test_rejects_bad_raw(self):
        for raw in (b"\xff\xfe", b"{", b'{"version":1,"version":1,"logs":[]}', b" " * (65 * 1024)):
            with self.subTest(raw=raw[:10]), self.assertRaises(SystemExit):
                self._load(None, raw=raw)

    @unittest.skipUnless(hasattr(os, "symlink"), "needs symlinks")
    def test_rejects_final_symlink(self):
        link = os.path.join(self.d, "link.log")
        try:
            os.symlink(self.log, link)
        except OSError:
            self.skipTest("symlink not permitted")
        with self.assertRaises(SystemExit):
            self._load({"version": 1, "logs": [self._entry(path=link)]})

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs fifo")
    def test_rejects_fifo(self):
        fifo = os.path.join(self.d, "f.log")
        os.mkfifo(fifo)
        with self.assertRaises(SystemExit):
            self._load({"version": 1, "logs": [self._entry(path=fifo)]})

    def test_rejects_log_under_web(self):
        p = S.Path(S.__file__).resolve().parent.parent / "web" / "_b9_probe.log"
        p.write_bytes(b"x")
        self.addCleanup(p.unlink)
        with self.assertRaises(SystemExit):
            self._load({"version": 1, "logs": [self._entry(path=str(p))]})

    def test_error_does_not_echo_path(self):
        secret = self.d + "/secret-name.log"
        with self.assertRaises(SystemExit) as cm:
            self._load({"version": 1, "logs": [self._entry(path=secret)]})
        self.assertNotIn("secret-name", str(cm.exception.code))


class RenderTests(unittest.TestCase):
    def r(self, data, n=200, zero=True):
        return S._render_log_tail(data, n, zero)

    def test_basic_and_crlf(self):
        self.assertEqual(self.r(b"a\r\nb\r\nc\r\n"), ("ok", "a\nb\nc", 3, False))
        self.assertEqual(self.r(b"a\nb"), ("ok", "a\nb", 2, False))

    def test_empty(self):
        self.assertEqual(self.r(b""), ("ok", "", 0, False))

    def test_last_n_lines(self):
        self.assertEqual(self.r(b"1\n2\n3\n4\n", 2)[1], "3\n4")

    def test_not_text(self):
        self.assertEqual(self.r(b"a\x00b")[0], "not_text")
        self.assertEqual(self.r(b"\xff\xfe\n")[0], "not_text")

    def test_controls_are_visible_escapes(self):
        code, text, _, _ = self.r("a\x1b[31mb\u202ec\x85d\te".encode())
        self.assertEqual(code, "ok")
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\u202e", text)
        self.assertNotIn("\x85", text)
        self.assertIn("\\x1b", text)
        self.assertIn("\\u202e", text)
        self.assertIn("\t", text)

    def test_html_is_left_literal(self):
        self.assertEqual(self.r(b"<script>x</script>\n")[1], "<script>x</script>")

    def test_output_cap_drops_oldest_lines(self):
        data = b"".join(b"%04d " % i + b"x" * 95 + b"\n" for i in range(100))
        code, text, n, clipped = self.r(data)
        self.assertLessEqual(len(text.encode()), S.LOG_TAIL_MAX_OUT)
        self.assertTrue(clipped)
        self.assertTrue(text.endswith("x"))
        self.assertTrue(text.startswith("0"))
        self.assertEqual(n, len(text.split("\n")))

    def test_single_huge_line_keeps_valid_suffix(self):
        data = ("é" * 20000).encode()
        code, text, n, clipped = self.r(data)
        self.assertEqual((code, n, clipped), ("ok", 1, True))
        self.assertLessEqual(len(text.encode()), S.LOG_TAIL_MAX_OUT)
        self.assertNotIn("\ufffd", text)

    def test_partial_window_discards_first_partial_line(self):
        code, text, _, _ = self.r("ééé\nok\n".encode()[1:], zero=False)  # starts mid-codepoint
        self.assertEqual((code, text), ("ok", "ok"))

    def test_partial_window_without_newline_is_clipped_safe(self):
        code, text, _, clipped = self.r(("é" * 10).encode()[1:], zero=False)
        self.assertEqual(code, "ok")
        self.assertTrue(clipped)
        self.assertEqual(text, "é" * 9)


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = os.path.realpath(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.p = os.path.join(self.d, "a.log")

    def test_reads_tail_only(self):
        with open(self.p, "wb") as f:
            f.write(b"x" * (S.LOG_TAIL_MAX_SCAN * 3) + b"\nlast\n")
        code, text, n, _ = S._read_log_tail(self.p, 5)
        self.assertEqual((code, text, n), ("ok", "last", 1))

    def test_scan_is_bounded(self):
        with open(self.p, "wb") as f:
            f.write(b"y" * (S.LOG_TAIL_MAX_SCAN * 4))
        seen = []
        real = os.read

        def spy(fd, n):
            b = real(fd, n)
            seen.append(len(b))
            return b

        os.read = spy
        try:
            code, text, _, clipped = S._read_log_tail(self.p, 200)
        finally:
            os.read = real
        self.assertLessEqual(sum(seen), S.LOG_TAIL_MAX_SCAN)
        self.assertEqual(code, "ok")
        self.assertTrue(clipped)

    def test_rotation_reads_new_file(self):
        with open(self.p, "wb") as f:
            f.write(b"old\n")
        os.replace(self.p, self.p + ".1")
        with open(self.p, "wb") as f:
            f.write(b"new\n")
        self.assertEqual(S._read_log_tail(self.p, 5)[1], "new")

    def test_truncation_reflected(self):
        with open(self.p, "wb") as f:
            f.write(b"a\nb\nc\n")
        with open(self.p, "wb") as f:
            f.write(b"z\n")
        self.assertEqual(S._read_log_tail(self.p, 5)[1], "z")

    def test_missing_is_read_failed_without_detail(self):
        r = S._read_log_tail(self.p + "-gone", 5)
        self.assertEqual(r, ("read_failed", "", 0, False))

    @unittest.skipUnless(hasattr(os, "symlink"), "needs symlinks")
    def test_swapped_to_symlink_refused(self):
        other = os.path.join(self.d, "other.log")
        with open(other, "wb") as f:
            f.write(b"SECRET\n")
        with open(self.p, "wb") as f:
            f.write(b"ok\n")
        os.unlink(self.p)
        try:
            os.symlink(other, self.p)
        except OSError:
            self.skipTest("symlink not permitted")
        r = S._read_log_tail(self.p, 5)
        self.assertEqual(r[0], "read_failed")
        self.assertNotIn("SECRET", repr(r))

    def test_identity_mismatch_refused(self):
        with open(self.p, "wb") as f:
            f.write(b"ok\n")
        real = os.path.samestat
        os.path.samestat = lambda a, b: False
        try:
            self.assertEqual(S._read_log_tail(self.p, 5)[0], "read_failed")
        finally:
            os.path.samestat = real


class ProtocolTests(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = os.path.realpath(self._tmp.name)
        self.p = os.path.join(self.d, "a.log")
        with open(self.p, "wb") as f:
            f.write(b"line1\nline2\n")
        table = {"solver": {"label": "Solver", "path": self.p}}
        return H.make_app(pin="1234", log_tail=table)

    async def tearDownAsync(self):
        self._tmp.cleanup()
        await super().tearDownAsync()

    async def _login(self, pin="1234"):
        ws = await self.client.ws_connect("/ws")
        await ws.receive_json()  # auth_required
        await ws.send_json({"t": "auth", "pin": pin})
        self.assertEqual((await ws.receive_json())["t"], "auth_ok")
        return ws

    async def _next(self, ws, t):
        for _ in range(6):
            m = await asyncio.wait_for(ws.receive_json(), 2)
            if m.get("t") == t:
                return m
        self.fail("no %s" % t)

    async def test_catalog_after_auth_has_no_path(self):
        ws = await self._login()
        m = await self._next(ws, "log_tail_catalog")
        self.assertEqual(m["items"], [{"id": "solver", "label": "Solver"}])
        self.assertNotIn(self.d, json.dumps(m))
        await ws.close()

    async def test_request_before_auth_ignored(self):
        ws = await self.client.ws_connect("/ws")
        await ws.receive_json()
        await ws.send_json({"t": "log_tail_get", "id": "solver", "lines": 5})
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(ws.receive_json(), 0.3)
        await ws.close()

    async def test_get_ok(self):
        ws = await self._login()
        await self._next(ws, "log_tail_catalog")
        await ws.send_json({"t": "log_tail_get", "id": "solver", "lines": 5})
        m = await self._next(ws, "log_tail_result")
        self.assertEqual(m, {"t": "log_tail_result", "ok": True, "id": "solver",
                             "text": "line1\nline2", "lines": 2, "clipped": False})
        await ws.close()

    async def test_invalid_requests_fixed_code(self):
        ws = await self._login()
        await self._next(ws, "log_tail_catalog")
        bad = [
            {"t": "log_tail_get", "id": "solver"},
            {"t": "log_tail_get", "id": "solver", "lines": True},
            {"t": "log_tail_get", "id": "solver", "lines": 0},
            {"t": "log_tail_get", "id": "solver", "lines": 201},
            {"t": "log_tail_get", "id": "solver", "lines": 5.0},
            {"t": "log_tail_get", "id": "solver", "lines": 5, "path": "/etc/passwd"},
            {"t": "log_tail_get", "id": 5, "lines": 5},
            {"t": "log_tail_get", "id": "../x", "lines": 5},
        ]
        for req in bad:
            await ws.send_json(req)
            m = await self._next(ws, "log_tail_result")
            self.assertEqual(m, {"t": "log_tail_result", "ok": False, "code": "invalid_request"}, req)
        await ws.send_json({"t": "log_tail_get", "id": "nope", "lines": 5})
        m = await self._next(ws, "log_tail_result")
        self.assertEqual(m["code"], "not_found")
        self.assertNotIn("nope", json.dumps(m))
        await ws.close()

    async def test_rate_limited(self):
        ws = await self._login()
        await self._next(ws, "log_tail_catalog")
        req = {"t": "log_tail_get", "id": "solver", "lines": 5}
        await ws.send_json(req)
        self.assertTrue((await self._next(ws, "log_tail_result"))["ok"])
        await ws.send_json(req)
        self.assertEqual((await self._next(ws, "log_tail_result"))["code"], "rate_limited")
        await ws.close()

    async def test_busy_when_global_lock_held(self):
        ws = await self._login()
        await self._next(ws, "log_tail_catalog")
        state = self.app["state"]
        async with state.log_tail_lock:
            await ws.send_json({"t": "log_tail_get", "id": "solver", "lines": 5})
            self.assertEqual((await self._next(ws, "log_tail_result"))["code"], "busy")
        await ws.close()

    async def test_result_is_unicast(self):
        a = await self._login()
        b = await self._login()
        await self._next(a, "log_tail_catalog")
        await self._next(b, "log_tail_catalog")
        await a.send_json({"t": "log_tail_get", "id": "solver", "lines": 5})
        await self._next(a, "log_tail_result")
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(b.receive_json(), 0.3)
        await a.close()
        await b.close()

    async def test_read_error_has_no_detail(self):
        os.unlink(self.p)
        ws = await self._login()
        await self._next(ws, "log_tail_catalog")
        await ws.send_json({"t": "log_tail_get", "id": "solver", "lines": 5})
        m = await self._next(ws, "log_tail_result")
        self.assertEqual(m, {"t": "log_tail_result", "ok": False, "code": "read_failed"})
        await ws.close()


class DisabledTests(AioHTTPTestCase):
    async def get_application(self):
        return H.make_app(pin="1234")

    async def test_no_catalog_and_unknown_type(self):
        ws = await self.client.ws_connect("/ws")
        await ws.receive_json()
        await ws.send_json({"t": "auth", "pin": "1234"})
        await ws.receive_json()
        await ws.send_json({"t": "log_tail_get", "id": "x", "lines": 5})
        m = await asyncio.wait_for(ws.receive_json(), 2)
        self.assertEqual(m["t"], "error")
        self.assertIn("unknown message type", m["msg"])
        await ws.close()

    def test_state_has_no_table(self):
        self.assertIsNone(self.app["state"].log_tail)


class PinRequiredTests(unittest.TestCase):
    def test_build_app_refuses_without_pin(self):
        with self.assertRaises(SystemExit):
            H.make_app(log_tail={"a": {"label": "A", "path": "/x"}})


if __name__ == "__main__":
    unittest.main()
