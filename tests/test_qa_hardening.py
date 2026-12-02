"""Regressions for the final Tier B QA findings D1, D2 and D4 (server side)."""
import asyncio
import sys
import types
import unittest

from aiohttp import WSMsgType
from aiohttp.test_utils import AioHTTPTestCase

from tests import helpers as H
from tests.test_b11_event_rules import (FakeProbe, ProbeSwap, add_client,
                                        make_rules)

S = H.S
FIXED = "invalid message"


class PreAuthNonObject(AioHTTPTestCase):
    async def get_application(self):
        return H.make_app(pin="1234")

    async def _drain(self, ws, n=40):
        """Collect text replies until the server closes or goes quiet."""
        out, closed = [], False
        for _ in range(n):
            try:
                m = await asyncio.wait_for(ws.receive(), 0.3)
            except asyncio.TimeoutError:
                break
            if m.type == WSMsgType.TEXT:
                out.append(m.json())
            elif m.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED):
                closed = True
                break
        return out, closed

    async def test_non_object_flood_closes_at_cap_with_fixed_error(self):
        ws = await self.client.ws_connect("/ws")
        await ws.receive_json()  # auth_required
        sent = 0
        for raw in ["[1,2]", "5", '"x"', "null", "true", "[]"] * 6:
            if ws.closed:
                break
            await ws.send_str(raw)
            sent += 1
        out, closed = await self._drain(ws)
        self.assertTrue(closed or ws.closed, "flood must close at the pre-auth cap")
        self.assertLessEqual(len(out), 21)
        for m in out:
            self.assertEqual(m, {"t": "error", "msg": FIXED})

    async def test_non_object_counts_with_dict_messages_toward_one_cap(self):
        ws = await self.client.ws_connect("/ws")
        await ws.receive_json()
        for i in range(30):
            if ws.closed:
                break
            await ws.send_str("[1]" if i % 2 else '{"t":"ping"}')
        out, closed = await self._drain(ws)
        self.assertTrue(closed or ws.closed)

    async def test_no_exception_text_pre_or_post_auth(self):
        ws = await self.client.ws_connect("/ws")
        await ws.receive_json()
        await ws.send_str("[1,2]")
        m = await asyncio.wait_for(ws.receive_json(), 2)
        self.assertEqual(m, {"t": "error", "msg": FIXED})
        await ws.send_json({"t": "auth", "pin": "1234"})
        for _ in range(6):
            if (await asyncio.wait_for(ws.receive_json(), 2))["t"] == "auth_ok":
                break
        # post-auth non-object and post-auth malformed field types
        for raw in ('[1]', '5', '{"t":"move","x":"a"}', '{"t":"scroll","dy":[1]}'):
            await ws.send_str(raw)
            m = await asyncio.wait_for(ws.receive_json(), 2)
            self.assertEqual(m["t"], "error")
            blob = m["msg"].lower()
            for leak in ("attribute", "could not convert", "float", "int()", "object", "list", "nonetype"):
                self.assertNotIn(leak, blob)
        await ws.close()

    async def test_valid_object_pre_auth_still_ignored_silently(self):
        ws = await self.client.ws_connect("/ws")
        await ws.receive_json()
        await ws.send_json({"t": "ping"})
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(ws.receive_json(), 0.3)
        await ws.close()


class WatcherCrashBroadcast(ProbeSwap, unittest.IsolatedAsyncioTestCase):
    async def test_unexpected_watcher_exit_broadcasts_cleared_catalog(self):
        app = H.make_app(pin="1234", ntfy="http://127.0.0.1:9/t", event_rules=make_rules())
        st = app["state"]
        st.http = object()
        a, b = add_client(app), add_client(app)
        pre = add_client(app, authed=False)
        a.last_event_arm = 0.0
        # arm without starting the real watcher, then run the real loop once
        st.event_task = types.SimpleNamespace(done=lambda: False)
        await S.handle_event_arm(app, a, {"t": "event_arm", "id": "render", "on": True})
        self.assertIn("render", st.event_armed)
        a.ws.out.clear(); b.ws.out.clear(); pre.ws.out.clear()

        async def boom(app, now):
            raise RuntimeError("SENTINEL_BOOM")
        orig = S.event_step
        S.event_step = boom
        self.addCleanup(lambda: setattr(S, "event_step", orig))
        st.event_rules["poll"] = 0  # no sleep; stop after the single crash
        task = asyncio.get_running_loop().create_task(S.event_watch_loop(app))
        for _ in range(50):
            await asyncio.sleep(0.01)
            if not st.event_armed and b.ws.out:
                break
        st.stop_event.set()
        st.event_wake.set()
        await asyncio.wait_for(task, 2)
        self.assertEqual(st.event_armed, {})
        for c in (a, b):
            cats = [m for m in c.ws.out if m.get("t") == "event_rules"]
            self.assertTrue(cats, "every authed client must get the refreshed catalog")
            self.assertFalse(any(i["armed"] for i in cats[-1]["items"]))
        self.assertEqual(pre.ws.out, [])
        self.assertEqual(self.sent, [])  # fail closed: no notification
        self.assertNotIn("SENTINEL_BOOM", repr([c.ws.out for c in (a, b)]))


class Win32Probe(unittest.TestCase):
    """Drive _probe_events_win32 against a fake ctypes.windll (no Windows needed)."""

    class Fn:
        def __init__(self, impl):
            self.impl, self.argtypes, self.restype = impl, None, None

        def __call__(self, *a):
            return self.impl(*a)

    def _run(self, hwnds, text_for, raise_at=None):
        import ctypes
        fn = self.Fn
        u32 = types.SimpleNamespace()
        calls = {"n": 0}

        def enum(cbp, lp):
            for h in hwnds:
                calls["n"] += 1
                if raise_at is not None and calls["n"] == raise_at:
                    raise RuntimeError("SENTINEL_ENUM")
                if not cbp(h, 0):
                    break
            return 1

        class Buf:  # create_unicode_buffer stand-in is unnecessary; use real one
            pass
        cur = {}

        def get_text(h, buf, n):
            cur["h"] = h
            buf.value = text_for(h)
            return len(buf.value)

        u32.EnumWindows = fn(enum)
        u32.IsWindowVisible = fn(lambda h: 1)
        u32.GetWindowTextW = fn(get_text)
        windll = types.SimpleNamespace(user32=u32, kernel32=types.SimpleNamespace())
        orig_w = getattr(ctypes, "windll", None)
        orig_f = getattr(ctypes, "WINFUNCTYPE", None)
        ctypes.windll = windll
        # fake prototype factory: callable wrapper, no native thunk
        ctypes.WINFUNCTYPE = lambda *a: (lambda f: f)
        try:
            return S._probe_events_win32(False, True), u32
        finally:
            for k, v in (("windll", orig_w), ("WINFUNCTYPE", orig_f)):
                if v is None:
                    delattr(ctypes, k)
                else:
                    setattr(ctypes, k, v)

    def test_argtypes_and_restype_set_for_window_apis(self):
        out, u32 = self._run([1, 2], lambda h: "t%d" % h)
        self.assertEqual(out["titles"], ["t1", "t2"])
        for name in ("EnumWindows", "IsWindowVisible", "GetWindowTextW"):
            fn = getattr(u32, name)
            self.assertIsNotNone(fn.argtypes, name)
            self.assertIsNotNone(fn.restype, name)
        import ctypes
        from ctypes import wintypes
        self.assertIs(u32.IsWindowVisible.argtypes[0], wintypes.HWND)
        self.assertIs(u32.GetWindowTextW.argtypes[0], wintypes.HWND)

    def test_enumeration_error_fails_closed_not_partial(self):
        with self.assertRaises(Exception) as cm:
            self._run([1, 2, 3], lambda h: "claude %d" % h, raise_at=2)
        self.assertNotIn("titles", getattr(cm.exception, "args", ()) or ())

    def test_callback_error_in_real_probe_means_unknown_via_event_probe(self):
        """_event_probe treats any probe exception as unknown (None), so a
        partial list can never reach the fire logic."""
        async def go():
            orig = S._probe_events
            S._probe_events = FakeProbe()  # loader needs a supported probe
            app = H.make_app(pin="1234", event_rules=make_rules())
            st = app["state"]
            def partial(need_procs, need_titles):
                return S._probe_events_win32(need_procs, need_titles)
            S._probe_events = partial
            try:
                import ctypes
                fn = self.Fn
                def enum(cbp, lp):
                    cbp(1, 0)
                    raise OSError("boom")
                u32 = types.SimpleNamespace(
                    EnumWindows=fn(enum), IsWindowVisible=fn(lambda h: 1),
                    GetWindowTextW=fn(lambda h, b, n: setattr(b, "value", "claude") or 6))
                ow = getattr(ctypes, "windll", None); of = getattr(ctypes, "WINFUNCTYPE", None)
                ctypes.windll = types.SimpleNamespace(user32=u32, kernel32=types.SimpleNamespace())
                ctypes.WINFUNCTYPE = lambda *a: (lambda f: f)
                try:
                    return await S._event_probe(st, ["agent"])
                finally:
                    for k, v in (("windll", ow), ("WINFUNCTYPE", of)):
                        delattr(ctypes, k) if v is None else setattr(ctypes, k, v)
            finally:
                S._probe_events = orig
        self.assertIsNone(asyncio.run(go()))

    def test_callback_never_swallows_error_into_partial_list(self):
        """A failure inside the callback itself (not EnumWindows) must raise."""
        import ctypes
        fn = self.Fn
        def enum(cbp, lp):
            # real ctypes prints and swallows a callback exception, then the
            # callback result is 0 and EnumWindows returns FALSE
            try:
                cbp(1, 0)
                cbp(2, 0)
            except Exception:
                return 0
            return 1
        def bad_text(h, b, n):
            if h == 2:
                raise ValueError("SENTINEL_CB")
            b.value = "claude"
            return 6
        u32 = types.SimpleNamespace(EnumWindows=fn(enum), IsWindowVisible=fn(lambda h: 1),
                                    GetWindowTextW=fn(bad_text))
        ow = getattr(ctypes, "windll", None); of = getattr(ctypes, "WINFUNCTYPE", None)
        ctypes.windll = types.SimpleNamespace(user32=u32, kernel32=types.SimpleNamespace())
        ctypes.WINFUNCTYPE = lambda *a: (lambda f: f)
        try:
            with self.assertRaises(Exception):
                S._probe_events_win32(False, True)
        finally:
            for k, v in (("windll", ow), ("WINFUNCTYPE", of)):
                delattr(ctypes, k) if v is None else setattr(ctypes, k, v)


if __name__ == "__main__":
    unittest.main()
