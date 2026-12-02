"""B8-Lite file pull: config loader, capability mint, HTTP redemption, streaming, privacy."""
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
        self.csv = _write(self.d, "out.csv", b"a,b,c\n")

    def _cfg(self, doc, raw=None):
        data = raw if raw is not None else json.dumps(doc).encode()
        return _write(self.d, "fp.json", data)

    def _entry(self, **kw):
        e = {"id": "report", "alias": "weekly.csv", "path": self.csv}
        e.update(kw)
        return e

    def _load(self, doc, raw=None):
        return S.load_file_pull_config(self._cfg(doc, raw))

    def test_valid_config(self):
        out = self._load({"version": 1, "files": [self._entry(max_bytes=1000)]})
        self.assertEqual(out["report"]["alias"], "weekly.csv")
        self.assertEqual(out["report"]["path"], os.path.realpath(self.csv))
        self.assertEqual(out["report"]["max_bytes"], 1000)

    def test_max_bytes_defaults_to_global_cap(self):
        out = self._load({"version": 1, "files": [self._entry()]})
        self.assertEqual(out["report"]["max_bytes"], S.FILE_PULL_MAX_BYTES)

    def test_rejects_bad_documents(self):
        e = self._entry()
        bad = [
            {"version": 2, "files": [e]},
            {"version": 1, "files": []},
            {"version": 1, "files": [e], "x": 1},
            {"version": 1, "files": [dict(e, extra=1)]},
            {"version": 1, "files": [dict(e, id="Bad Id")]},
            {"version": 1, "files": [e, e]},
            {"version": 1, "files": [dict(e, id="f%d" % i) for i in range(17)]},
            {"version": 1, "files": [{"id": "report", "path": self.csv}]},  # missing alias
            {"version": 1, "files": [{"id": "report", "alias": "weekly.csv"}]},  # missing path
            {"version": 1, "files": [dict(e, alias="")]},
            {"version": 1, "files": [dict(e, alias="a" * 200 + ".csv")]},
            {"version": 1, "files": [dict(e, alias="a\x07b.csv")]},
            {"version": 1, "files": [dict(e, alias="a\u202eb.csv")]},
            {"version": 1, "files": [dict(e, alias="sub/weekly.csv")]},
            {"version": 1, "files": [dict(e, alias="a\\b.csv")]},
            {"version": 1, "files": [dict(e, alias="con.csv")]},
            {"version": 1, "files": [dict(e, alias="noext")]},
            {"version": 1, "files": [dict(e, max_bytes=0)]},
            {"version": 1, "files": [dict(e, max_bytes=S.FILE_PULL_MAX_BYTES + 1)]},
            {"version": 1, "files": [dict(e, max_bytes=1.5)]},
            {"version": 1, "files": [dict(e, path="relative.csv")]},
            {"version": 1, "files": [dict(e, path=self.d + "/../" + os.path.basename(self.d) + "/out.csv")]},
            {"version": 1, "files": [dict(e, path=self.d)]},
            {"version": 1, "files": [dict(e, path=self.d + "/missing.csv")]},
            {"version": 1, "files": [dict(e, path="//host/share/x.csv")]},
            [1],
        ]
        for doc in bad:
            with self.subTest(doc=str(doc)[:70]), self.assertRaises(SystemExit):
                self._load(doc)

    def test_rejects_active_content_extensions(self):
        for name in ("page.html", "page.htm", "p.xhtml", "icon.svg", "x.xml",
                     "a.js", "a.mjs", "a.wasm", "run.exe", "run.bat", "s.sh"):
            p = _write(self.d, name, b"<x/>")
            with self.subTest(name=name), self.assertRaises(SystemExit):
                self._load({"version": 1, "files": [self._entry(path=p, alias="safe.csv")]})

    def test_rejects_bad_raw(self):
        for raw in (b"\xff\xfe", b"{", b'{"version":1,"version":1,"files":[]}', b" " * (65 * 1024)):
            with self.subTest(raw=raw[:10]), self.assertRaises(SystemExit):
                self._load(None, raw=raw)

    @unittest.skipUnless(hasattr(os, "symlink"), "needs symlinks")
    def test_rejects_final_symlink(self):
        link = os.path.join(self.d, "link.csv")
        try:
            os.symlink(self.csv, link)
        except OSError:
            self.skipTest("symlink not permitted")
        with self.assertRaises(SystemExit):
            self._load({"version": 1, "files": [self._entry(path=link)]})

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs fifo")
    def test_rejects_fifo(self):
        fifo = os.path.join(self.d, "f.csv")
        os.mkfifo(fifo)
        with self.assertRaises(SystemExit):
            self._load({"version": 1, "files": [self._entry(path=fifo)]})

    def test_rejects_file_under_web(self):
        p = S.Path(S.__file__).resolve().parent.parent / "web" / "_b8_probe.csv"
        p.write_bytes(b"x")
        self.addCleanup(p.unlink)
        with self.assertRaises(SystemExit):
            self._load({"version": 1, "files": [self._entry(path=str(p))]})

    def test_error_does_not_echo_path(self):
        secret = self.d + "/secret-name.csv"
        with self.assertRaises(SystemExit) as cm:
            self._load({"version": 1, "files": [self._entry(path=secret)]})
        self.assertNotIn("secret-name", str(cm.exception.code))


class AliasTests(unittest.TestCase):
    def test_allowed_and_rejected(self):
        self.assertTrue(S._file_alias_ok("weekly-report.csv"))
        self.assertTrue(S._file_alias_ok("Q3 résumé.pdf"))
        for bad in ("", "a/b.csv", "a\\b.csv", "a:b.csv", "a\x00b.csv", "a\nb.csv",
                    " x.csv", "x.csv ", "x.csv.", "nul.txt", "lpt1.log", "report",
                    "page.html", "x" * 200 + ".csv"):
            self.assertFalse(S._file_alias_ok(bad), bad)

    def test_content_disposition_is_attachment_with_alias(self):
        cd = S._content_disposition("Q3 résumé.pdf")
        self.assertTrue(cd.startswith("attachment; "))
        self.assertIn("filename*=UTF-8''", cd)
        self.assertIn("r%C3%A9sum%C3%A9", cd)  # percent-encoded utf-8


class PinRequiredTests(unittest.TestCase):
    def test_build_app_refuses_without_pin(self):
        with self.assertRaises(SystemExit):
            H.make_app(file_pull={"a": {"alias": "a.csv", "path": "/x", "max_bytes": 10}})


class _FileBase(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = os.path.realpath(self._tmp.name)
        self.p = os.path.join(self.d, "out.csv")
        with open(self.p, "wb") as f:
            f.write(b"col1,col2\n1,2\n")
        self.table = {"report": {"alias": "weekly.csv",
                                 "path": os.path.realpath(self.p),
                                 "max_bytes": S.FILE_PULL_MAX_BYTES}}
        return H.make_app(pin="1234", file_pull=self.table)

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
        for _ in range(8):
            m = await asyncio.wait_for(ws.receive_json(), 2)
            if m.get("t") == t:
                return m
        self.fail("no %s" % t)

    async def _await_mint(self, ws):
        """Return the next JSON message (a file_pull_token or file_pull_result)."""
        return await asyncio.wait_for(ws.receive_json(), 2)


class CatalogAndMintTests(_FileBase):
    async def test_catalog_after_auth_has_no_path(self):
        ws = await self._login()
        m = await self._next(ws, "file_catalog")
        self.assertEqual(m["items"], [{"id": "report", "alias": "weekly.csv", "size": None}])
        self.assertNotIn(self.d, json.dumps(m))
        await ws.close()

    async def test_request_before_auth_ignored(self):
        ws = await self.client.ws_connect("/ws")
        await ws.receive_json()
        await ws.send_json({"t": "file_pull_request", "id": "report"})
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(ws.receive_json(), 0.3)
        await ws.close()

    async def test_mint_is_unicast(self):
        a = await self._login()
        b = await self._login()
        await self._next(a, "file_catalog")
        await self._next(b, "file_catalog")
        await a.send_json({"t": "file_pull_request", "id": "report"})
        self.assertEqual((await self._await_mint(a))["t"], "file_pull_token")
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(b.receive_json(), 0.3)
        await a.close()
        await b.close()

    async def test_invalid_requests_fixed_code(self):
        ws = await self._login()
        await self._next(ws, "file_catalog")
        bad = [
            {"t": "file_pull_request"},
            {"t": "file_pull_request", "id": 5},
            {"t": "file_pull_request", "id": "../x"},
            {"t": "file_pull_request", "id": "report", "path": "/etc/passwd"},
            {"t": "file_pull_request", "id": "report", "extra": 1},
        ]
        for req in bad:
            await ws.send_json(req)
            m = await self._await_mint(ws)
            self.assertEqual(m, {"t": "file_pull_result", "ok": False, "code": "invalid_request"}, req)
        await ws.send_json({"t": "file_pull_request", "id": "nope"})
        m = await self._await_mint(ws)
        self.assertEqual(m["code"], "not_found")
        self.assertNotIn("nope", json.dumps(m))
        await ws.close()

    async def test_rate_limited_same_client(self):
        ws = await self._login()
        await self._next(ws, "file_catalog")
        await ws.send_json({"t": "file_pull_request", "id": "report"})
        self.assertEqual((await self._await_mint(ws))["t"], "file_pull_token")
        await ws.send_json({"t": "file_pull_request", "id": "report"})
        self.assertEqual((await self._await_mint(ws))["code"], "rate_limited")
        await ws.close()

    async def test_busy_one_transfer_globally(self):
        a = await self._login()
        b = await self._login()
        await self._next(a, "file_catalog")
        await self._next(b, "file_catalog")
        await a.send_json({"t": "file_pull_request", "id": "report"})
        self.assertEqual((await self._await_mint(a))["t"], "file_pull_token")
        await b.send_json({"t": "file_pull_request", "id": "report"})
        self.assertEqual((await self._await_mint(b))["code"], "busy")
        await a.close()
        await b.close()

    async def test_too_large_rejected_at_mint(self):
        self.table["report"]["max_bytes"] = 3  # file is longer than 3 bytes
        ws = await self._login()
        await self._next(ws, "file_catalog")
        await ws.send_json({"t": "file_pull_request", "id": "report"})
        self.assertEqual((await self._await_mint(ws))["code"], "too_large")
        await ws.close()

    async def test_unavailable_when_file_missing(self):
        os.unlink(self.p)
        ws = await self._login()
        await self._next(ws, "file_catalog")
        await ws.send_json({"t": "file_pull_request", "id": "report"})
        m = await self._await_mint(ws)
        self.assertEqual(m, {"t": "file_pull_result", "ok": False, "code": "unavailable"})
        await ws.close()

    @unittest.skipUnless(hasattr(os, "symlink"), "needs symlinks")
    async def test_symlink_swap_before_mint_refused(self):
        secret = os.path.join(self.d, "secret.csv")
        with open(secret, "wb") as f:
            f.write(b"SECRET\n")
        os.unlink(self.p)
        try:
            os.symlink(secret, self.p)
        except OSError:
            self.skipTest("symlink not permitted")
        ws = await self._login()
        await self._next(ws, "file_catalog")
        await ws.send_json({"t": "file_pull_request", "id": "report"})
        m = await self._await_mint(ws)
        self.assertEqual(m["code"], "unavailable")
        self.assertNotIn("SECRET", json.dumps(m))
        await ws.close()

    async def test_bad_message_does_not_kill_connection(self):
        ws = await self._login()
        await self._next(ws, "file_catalog")
        await ws.send_json({"t": "file_pull_request", "id": 123})
        self.assertEqual((await self._await_mint(ws))["code"], "invalid_request")
        await ws.send_json({"t": "ping"})
        self.assertEqual((await self._next(ws, "pong"))["t"], "pong")
        await ws.close()


class HttpRedemptionTests(_FileBase):
    async def _token(self, ws):
        await self._next(ws, "file_catalog")
        await ws.send_json({"t": "file_pull_request", "id": "report"})
        m = await asyncio.wait_for(ws.receive_json(), 2)
        self.assertEqual(m["t"], "file_pull_token")
        return m["token"], m["alias"]

    async def test_get_streams_verified_fd_with_headers(self):
        ws = await self._login()
        token, alias = await self._token(ws)
        resp = await self.client.get("/file", headers={"X-File-Token": token})
        self.assertEqual(resp.status, 200)
        body = await resp.read()
        self.assertEqual(body, b"col1,col2\n1,2\n")
        self.assertEqual(resp.headers["Content-Type"], "application/octet-stream")
        self.assertIn("attachment", resp.headers["Content-Disposition"])
        self.assertIn("weekly.csv", resp.headers["Content-Disposition"])
        self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        self.assertIn("default-src 'none'", resp.headers["Content-Security-Policy"])
        await ws.close()

    async def test_token_is_single_use(self):
        ws = await self._login()
        token, _ = await self._token(ws)
        r1 = await self.client.get("/file", headers={"X-File-Token": token})
        self.assertEqual(r1.status, 200)
        await r1.read()
        r2 = await self.client.get("/file", headers={"X-File-Token": token})
        self.assertEqual(r2.status, 403)
        await ws.close()

    async def test_missing_and_bad_token_forbidden(self):
        ws = await self._login()
        await self._token(ws)  # a real token is outstanding, but we present junk
        for headers in ({}, {"X-File-Token": ""}, {"X-File-Token": "deadbeef"}):
            r = await self.client.get("/file", headers=headers)
            self.assertEqual(r.status, 403, headers)
        await ws.close()

    async def test_host_allowlist_defense(self):
        ws = await self._login()
        token, _ = await self._token(ws)
        r = await self.client.get("/file", headers={"X-File-Token": token, "Host": "evil.example.com"})
        self.assertEqual(r.status, 403)
        await ws.close()

    async def test_grows_past_size_stops_at_minted_size(self):
        ws = await self._login()
        token, _ = await self._token(ws)  # size captured here = 14 bytes
        with open(self.p, "ab") as f:
            f.write(b"x" * 10000)  # grow after mint
        resp = await self.client.get("/file", headers={"X-File-Token": token})
        body = await resp.read()
        self.assertEqual(len(body), len(b"col1,col2\n1,2\n"))
        await ws.close()

    async def test_disconnect_invalidates_capability(self):
        ws = await self._login()
        token, _ = await self._token(ws)
        await ws.close()
        await asyncio.sleep(0.15)  # let the server process the disconnect
        r = await self.client.get("/file", headers={"X-File-Token": token})
        self.assertEqual(r.status, 403)

    async def test_stream_reads_in_bounded_chunks(self):
        big = os.path.join(self.d, "out.csv")
        with open(big, "wb") as f:
            f.write(b"y" * (S.FILE_PULL_CHUNK * 2 + 123))
        ws = await self._login()
        token, _ = await self._token(ws)
        seen = []
        real = os.read

        def spy(fd, n):
            seen.append(n)
            return real(fd, n)

        os.read = spy
        try:
            resp = await self.client.get("/file", headers={"X-File-Token": token})
            body = await resp.read()
        finally:
            os.read = real
        self.assertEqual(len(body), S.FILE_PULL_CHUNK * 2 + 123)
        self.assertTrue(seen)
        self.assertLessEqual(max(seen), S.FILE_PULL_CHUNK)
        await ws.close()


class DisabledTests(AioHTTPTestCase):
    async def get_application(self):
        return H.make_app(pin="1234")

    async def test_no_catalog_and_unknown_type(self):
        ws = await self.client.ws_connect("/ws")
        await ws.receive_json()
        await ws.send_json({"t": "auth", "pin": "1234"})
        await ws.receive_json()
        await ws.send_json({"t": "file_pull_request", "id": "x"})
        m = await asyncio.wait_for(ws.receive_json(), 2)
        self.assertEqual(m["t"], "error")
        self.assertIn("unknown message type", m["msg"])
        await ws.close()

    async def test_file_route_404_when_disabled(self):
        r = await self.client.get("/file", headers={"X-File-Token": "x"})
        self.assertEqual(r.status, 404)

    def test_state_has_no_table(self):
        self.assertIsNone(self.app["state"].file_pull)


if __name__ == "__main__":
    unittest.main()
