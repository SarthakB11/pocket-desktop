"""B11 narrowed event rules: loader, edge detector, protocol, privacy, cost.
Deterministic: fake probe, fake clock, recorded ntfy sends. No Windows needed."""
import asyncio
import contextlib
import json
import logging
import os
import tempfile
import types
import unittest
from pathlib import Path

from aiohttp.test_utils import AioHTTPTestCase

from tests import helpers as H

S = H.S
SENTINELS = ("SENTINEL_TITLE_9f1", "SENTINEL_IMAGE_7c2.exe", "SENTINEL_PID_4242")


class FakeProbe:
    """Callable replacing S._probe_events. Plan items are results or exceptions."""

    def __init__(self):
        self.calls = []
        self.procs = {"ffmpeg.exe", "SENTINEL_IMAGE_7c2.exe"}
        self.titles = ["claude - SENTINEL_TITLE_9f1", "other"]
        self.raise_exc = None
        self.empty = False

    def __call__(self, need_procs, need_titles):
        self.calls.append((need_procs, need_titles))
        if self.raise_exc:
            raise self.raise_exc
        out = {}
        if need_procs:
            out["procs"] = set() if self.empty else {p.lower() for p in self.procs} | {"explorer.exe"}
        if need_titles:
            out["titles"] = [] if self.empty else list(self.titles)
        return out


def rules_doc(**kw):
    d = {"version": 1, "rules": [
        {"id": "render", "label": "Render", "kind": "process", "image": "ffmpeg.exe"},
        {"id": "agent", "label": "Agent", "kind": "window", "title_contains": "claude", "fire_on": "match_ends"},
        {"id": "start", "label": "Starter", "kind": "window", "title_contains": "zzz job", "fire_on": "match_starts"},
    ]}
    d.update(kw)
    return d


class ProbeSwap(unittest.TestCase):
    def setUp(self):
        super().setUp()
        self._orig = S._probe_events
        self._ntfy = S._send_ntfy
        self.probe = FakeProbe()
        S._probe_events = self.probe
        self.sent = []

        async def rec(app, text):
            self.sent.append(text)

        S._send_ntfy = rec
        self.addCleanup(self._restore)

    def _restore(self):
        S._probe_events = self._orig
        S._send_ntfy = self._ntfy


class LoaderTests(ProbeSwap):
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.d = os.path.realpath(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _load(self, doc=None, raw=None):
        p = Path(self.d) / "ev.json"
        p.write_bytes(raw if raw is not None else json.dumps(doc).encode())
        return S.load_event_rules_config(str(p))

    def _exit(self, doc=None, raw=None):
        with self.assertRaises(SystemExit) as cm:
            self._load(doc, raw)
        return str(cm.exception)

    def test_valid_and_defaults(self):
        out = self._load(rules_doc())
        self.assertEqual((out["poll"], out["ttl"]), (5, 720 * 60))
        self.assertEqual(set(out["rules"]), {"render", "agent", "start"})
        self.assertEqual(out["rules"]["render"]["image"], "ffmpeg.exe")
        out = self._load(rules_doc(poll_seconds=2, max_armed_minutes=1440))
        self.assertEqual((out["poll"], out["ttl"]), (2, 1440 * 60))

    def test_rejects_bad_documents(self):
        r = rules_doc()["rules"]
        win = dict(r[1])
        proc = dict(r[0])
        bad = [
            rules_doc(version=2),
            rules_doc(extra=1),
            rules_doc(rules=[]),
            rules_doc(rules="x"),
            rules_doc(rules=[dict(proc, id="r%d" % i) for i in range(9)]),
            rules_doc(rules=[dict(proc, extra=1)]),
            rules_doc(rules=[dict(proc, id="Bad Id")]),
            rules_doc(rules=[proc, proc]),
            rules_doc(rules=[dict(proc, label="")]),
            rules_doc(rules=[dict(proc, label="a" * 41)]),
            rules_doc(rules=[dict(proc, label="a\u202eb")]),
            rules_doc(rules=[dict(proc, label="a\x07b")]),
            rules_doc(rules=[dict(proc, kind="screen")]),
            rules_doc(rules=[dict(proc, image="C:\\x\\a.exe")]),
            rules_doc(rules=[dict(proc, image="a/b.exe")]),
            rules_doc(rules=[dict(proc, image="notepad")]),
            rules_doc(rules=[dict(proc, image="a*.exe")]),
            rules_doc(rules=[dict(proc, image=5)]),
            rules_doc(rules=[dict(win, title_contains="ab")]),
            rules_doc(rules=[dict(win, title_contains="   ")]),
            rules_doc(rules=[dict(win, title_contains="a" * 65)]),
            rules_doc(rules=[dict(win, title_contains="ab\x07c")]),
            rules_doc(rules=[dict(win, fire_on="always")]),
            rules_doc(rules=[{k: v for k, v in win.items() if k != "fire_on"}]),
            rules_doc(rules=["x"]),
            rules_doc(poll_seconds=1),
            rules_doc(poll_seconds=61),
            rules_doc(poll_seconds=True),
            rules_doc(poll_seconds=2.5),
            rules_doc(max_armed_minutes=0),
            rules_doc(max_armed_minutes=1441),
        ]
        for doc in bad:
            self._exit(doc)
        for raw in (b'{"version":1,"version":1,"rules":[]}', b'{"version":NaN,"rules":[]}',
                    b"\xff\xfe", b"[]", b"{" + b" " * 70000 + b"}"):
            self._exit(raw=raw)

    def test_errors_never_echo_values(self):
        for k, v in (("image", "SENTINEL_IMAGE_7c2"), ("title_contains", "SENTINEL_TITLE_9f1\x07")):
            e = {"id": "x", "label": "X", "kind": "process", "image": v} if k == "image" else \
                {"id": "x", "label": "X", "kind": "window", "title_contains": v, "fire_on": "match_ends"}
            msg = self._exit(rules_doc(rules=[e]))
            self.assertNotIn("SENTINEL", msg)

    def test_title_is_nfc_casefolded(self):
        d = rules_doc(rules=[{"id": "w", "label": "W", "kind": "window",
                              "title_contains": "Cafe\u0301 JOB", "fire_on": "match_ends"}])
        self.assertEqual(self._load(d)["rules"]["w"]["needle"], "caf\u00e9 job")

    def test_refuses_without_probe_support(self):
        S._probe_events = S._probe_events_unsupported
        self.assertIn("Windows", self._exit(rules_doc()))

    def test_build_app_requires_pin(self):
        rules = self._load(rules_doc())
        with self.assertRaises(SystemExit):
            H.make_app(event_rules=rules)

    def test_refuses_file_under_web(self):
        p = Path(S.__file__).resolve().parent.parent / "web" / "zz-ev-test.json"
        p.write_text(json.dumps(rules_doc()))
        try:
            with self.assertRaises(SystemExit):
                S.load_event_rules_config(str(p))
        finally:
            p.unlink()


class FakeWS:
    closed = False

    def __init__(self):
        self.out = []

    async def send_json(self, obj):
        self.out.append(obj)


def add_client(app, authed=True):
    ws = FakeWS()
    c = S.ClientRecord(ws=ws, lock=asyncio.Lock(), authed=authed, peer="t")
    app["state"].clients.add(c)
    return c


def make_rules(**kw):
    p = Path(tempfile.mkdtemp()) / "ev.json"
    p.write_text(json.dumps(rules_doc(**kw)))
    try:
        return S.load_event_rules_config(str(p))
    finally:
        p.unlink()
        p.parent.rmdir()


class EngineTests(ProbeSwap, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.app = H.make_app(pin="1234", ntfy="http://127.0.0.1:9/t", event_rules=make_rules())
        self.st = self.app["state"]
        # park a stand-in so arming never starts the real watcher; tests drive event_step
        self.st.event_task = types.SimpleNamespace(done=lambda: False)
        self.st.http = object()  # truthy: recorded _send_ntfy replaces the real one
        self.c1, self.c2 = add_client(self.app), add_client(self.app)

    async def arm(self, rid, client=None, on=True, t=100.0):
        c = client or self.c1
        c.last_event_arm = 0.0
        await S.handle_event_arm(self.app, c, {"t": "event_arm", "id": rid, "on": on})
        res = [m for m in c.ws.out if m.get("t") == "event_arm_result"]
        return res[-1]

    async def step(self, n=1, t0=1000.0):
        for i in range(n):
            await S.event_step(self.app, t0 + i)

    async def test_process_fires_after_two_absent_polls_once(self):
        self.assertEqual((await self.arm("render"))["code"], "ok")
        self.probe.procs = set()
        await self.step(1)
        self.assertEqual(self.sent, [])
        await self.step(1, 1001.0)
        self.assertEqual(self.sent, ["Render: process exited"])
        self.assertNotIn("render", self.st.event_armed)
        await self.step(3, 1002.0)
        self.assertEqual(len(self.sent), 1)

    async def test_flap_never_fires_and_resets_debounce(self):
        await self.arm("render")
        seq = [set(), {"ffmpeg.exe"}, set(), {"ffmpeg.exe"}]
        for i, p in enumerate(seq):
            self.probe.procs = p
            await S.event_step(self.app, 1000.0 + i)
        self.assertEqual(self.sent, [])

    async def test_process_must_be_running_to_arm(self):
        self.probe.procs = set()
        self.assertEqual((await self.arm("render"))["code"], "not_available")
        self.assertEqual(self.st.event_armed, {})

    async def test_window_match_ends_and_starts(self):
        self.assertEqual((await self.arm("agent"))["code"], "ok")
        self.assertEqual((await self.arm("start"))["code"], "ok")
        self.probe.titles = ["ZZZ Job now", "x"]  # start rule flips, agent rule flips
        await self.step(2)
        self.assertEqual(sorted(self.sent), ["Agent: window state changed", "Starter: window state changed"])

    async def test_window_baseline_wrong_refused(self):
        self.probe.titles = ["nothing"]
        self.assertEqual((await self.arm("agent"))["code"], "not_available")  # match_ends needs a match
        self.probe.titles = ["zzz job"]
        self.assertEqual((await self.arm("start"))["code"], "not_available")  # match_starts needs no match

    async def test_probe_error_timeout_empty_are_unknown_not_flip(self):
        await self.arm("render")
        self.probe.empty = True
        await self.step(2)
        self.assertEqual(self.sent, [])
        self.assertIn("render", self.st.event_armed)
        self.probe.empty = False
        await self.step(1, 1500.0)
        self.probe.raise_exc = RuntimeError("SENTINEL_TITLE_9f1")
        with self.assertLogs(S.log, level="DEBUG") as cm:
            S.log.debug("keepalive")
            await self.step(1, 2000.0)
        self.assertNotIn("SENTINEL", "\n".join(cm.output))

    async def test_three_unknowns_disarm_all_silently(self):
        await self.arm("render")
        await self.arm("agent")
        self.probe.raise_exc = OSError("x")
        await self.step(3)
        self.assertEqual(self.st.event_armed, {})
        self.assertEqual(self.sent, [])
        self.assertIn("event_rules", [m["t"] for m in self.c2.ws.out])

    async def test_known_poll_resets_unknown_counter(self):
        await self.arm("render")
        self.probe.raise_exc = OSError("x")
        await self.step(2)
        self.probe.raise_exc = None
        await self.step(1, 1010.0)
        self.probe.raise_exc = OSError("x")
        await self.step(2, 1020.0)
        self.assertIn("render", self.st.event_armed)

    async def test_probe_timeout_is_unknown(self):
        orig = S.EVENT_PROBE_TIMEOUT
        S.EVENT_PROBE_TIMEOUT = 0.05
        self.addCleanup(setattr, S, "EVENT_PROBE_TIMEOUT", orig)
        await self.arm("render")

        def slow(a, b):
            import time
            time.sleep(0.3)
            return {"procs": set()}

        S._probe_events = slow
        await self.step(1)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.st.event_unknown, 1)

    async def test_expiry_disarms_silently_and_stops_probing(self):
        await self.arm("render")
        n = len(self.probe.calls)
        await S.event_step(self.app, self.st.event_armed["render"]["expires"] + 1)
        self.assertEqual(self.st.event_armed, {})
        self.assertEqual(len(self.probe.calls), n)
        self.assertEqual(self.sent, [])

    async def test_probe_only_asks_for_needed_kinds(self):
        await self.arm("render")
        await self.step(1)
        self.assertEqual(self.probe.calls[-1], (True, False))
        await self.arm("agent")
        await self.step(1, 1001.0)
        self.assertEqual(self.probe.calls[-1], (True, True))

    async def test_shared_state_visible_to_all_and_fired_broadcast(self):
        await self.arm("render", self.c1)
        cat = [m for m in self.c2.ws.out if m.get("t") == "event_rules"][-1]
        self.assertEqual({i["id"]: i["armed"] for i in cat["items"]}, {"render": True, "agent": False, "start": False})
        self.assertEqual((await self.arm("render", self.c2))["code"], "already")
        self.assertEqual((await self.arm("render", self.c2, on=False))["code"], "ok")
        self.assertEqual(self.st.event_armed, {})
        await self.arm("render", self.c2)
        self.probe.procs = set()
        await self.step(2)
        for c in (self.c1, self.c2):
            self.assertIn({"t": "event_fired", "id": "render", "label": "Render"}, c.ws.out)

    async def test_unauth_clients_receive_nothing(self):
        lurker = add_client(self.app, authed=False)
        await self.arm("render")
        self.probe.procs = set()
        await self.step(2)
        self.assertEqual(lurker.ws.out, [])

    async def test_bad_messages_fixed_codes_no_echo(self):
        c = self.c1
        bad = [{"t": "event_arm", "id": "SENTINEL_TITLE_9f1", "on": True},
               {"t": "event_arm", "id": ["render"], "on": True},
               {"t": "event_arm", "id": "render", "on": "true"},
               {"t": "event_arm", "id": "render", "on": 1},
               {"t": "event_arm", "id": "render"},
               {"t": "event_arm", "id": "render", "on": True, "image": "x.exe"},
               {"t": "event_arm", "id": "x" * 5000, "on": True},
               {"t": "event_arm", "id": "nope", "on": True}]
        for m in bad:
            c.last_event_arm = 0.0
            c.ws.out.clear()
            await S.handle_event_arm(self.app, c, m)
            self.assertEqual(len(c.ws.out), 1)
            r = c.ws.out[0]
            self.assertFalse(r["ok"])
            self.assertIn(r["code"], {"invalid_request", "unknown_id"})
            self.assertNotIn("id", r)
            self.assertNotIn("SENTINEL", json.dumps(r))
        self.assertEqual(self.probe.calls, [])

    async def test_arm_rate_limit_per_client(self):
        c = self.c1
        c.last_event_arm = 0.0
        await S.handle_event_arm(self.app, c, {"t": "event_arm", "id": "render", "on": True})
        await S.handle_event_arm(self.app, c, {"t": "event_arm", "id": "render", "on": False})
        codes = [m["code"] for m in c.ws.out if m.get("t") == "event_arm_result"]
        self.assertEqual(codes, ["ok", "rate"])

    async def test_burst_and_hour_caps(self):
        t = [5000.0]
        S_time = S.time.monotonic
        S.time.monotonic = lambda: t[0]
        self.addCleanup(setattr, S.time, "monotonic", S_time)
        self.st.event_tokens = S.EVENT_BURST
        self.st.event_stamp = t[0]
        for i in range(5):
            await S.event_notify(self.app, "A", "process exited")
        self.assertEqual(len(self.sent), 3)
        self.sent.clear()
        self.st.event_hour.clear()
        for i in range(40):
            t[0] += 61.0
            await S.event_notify(self.app, "A", "process exited")
            if t[0] - 5000.0 > 3000:
                break
        self.assertLessEqual(len(self.sent), 20)
        self.assertEqual(len(self.sent), 20)

    async def test_no_ntfy_still_broadcasts_and_makes_no_http(self):
        app = H.make_app(pin="1234", event_rules=make_rules())
        c = add_client(app)
        await S.handle_event_arm(app, c, {"t": "event_arm", "id": "render", "on": True})
        self.probe.procs = set()
        S._send_ntfy = self._ntfy  # real one: must not be reached
        await S.event_step(app, 1000.0)
        await S.event_step(app, 1001.0)
        self.assertIn({"t": "event_fired", "id": "render", "label": "Render"}, c.ws.out)
        self.assertIsNone(app["state"].http)

    async def test_no_sentinel_in_any_output(self):
        records = []

        class H_(logging.Handler):
            def emit(self, r):
                records.append(r.getMessage() + str(r.exc_info or ""))

        h = H_()
        S.log.addHandler(h)
        self.addCleanup(S.log.removeHandler, h)
        await self.arm("render")
        await self.arm("agent")
        self.probe.titles = ["claude - SENTINEL_TITLE_9f1"]
        await self.step(2)
        self.probe.raise_exc = ValueError("SENTINEL_PID_4242 SENTINEL_TITLE_9f1")
        await self.step(3, 2000.0)
        blob = json.dumps([c.ws.out for c in (self.c1, self.c2)]) + "|".join(self.sent) + "|".join(records)
        for s in SENTINELS:
            self.assertNotIn(s, blob)
        self.probe.raise_exc = None
        self.probe.procs = {"SENTINEL_IMAGE_7c2.exe"}
        self.probe.titles = ["SENTINEL_TITLE_9f1 only"]
        await self.arm("render")
        await self.arm("agent")
        self.probe.procs = set()
        self.probe.titles = ["SENTINEL_TITLE_9f1 nomatch"]
        await self.step(2, 3000.0)
        blob = json.dumps([c.ws.out for c in (self.c1, self.c2)]) + "|".join(self.sent) + "|".join(records)
        for s in SENTINELS:
            self.assertNotIn(s, blob)
        self.assertTrue(all(t.endswith((": process exited", ": window state changed")) for t in self.sent))


class LifecycleTests(ProbeSwap, unittest.IsolatedAsyncioTestCase):
    async def test_zero_armed_zero_probe_calls_and_task_parks(self):
        app = H.make_app(pin="1234", event_rules=make_rules(poll_seconds=2))
        st = app["state"]
        c = add_client(app)
        self.assertIsNone(st.event_task)
        await S.handle_event_arm(app, c, {"t": "event_arm", "id": "render", "on": True})
        self.assertIsNotNone(st.event_task)
        n = len(self.probe.calls)
        c.last_event_arm = 0.0
        await S.handle_event_arm(app, c, {"t": "event_arm", "id": "render", "on": False})
        # let the watcher run with nothing armed: it must park, not probe
        orig_sleep = asyncio.sleep
        for _ in range(5):
            await orig_sleep(0)
        self.assertEqual(len(self.probe.calls), n)
        self.assertFalse(st.event_task.done())
        await S.on_cleanup(app)
        self.assertTrue(st.event_task.done())

    async def test_disabled_has_no_task_state_or_probe(self):
        app = H.make_app(pin="1234")
        st = app["state"]
        self.assertIsNone(st.event_rules)
        self.assertIsNone(st.event_task)
        await S.on_cleanup(app)
        self.assertEqual(self.probe.calls, [])


class ProtocolTests(ProbeSwap, AioHTTPTestCase):
    async def get_application(self):
        return H.make_app(pin="1234", event_rules=make_rules())

    async def _login(self, pin="1234"):
        ws = await self.client.ws_connect("/ws")
        await ws.receive_json()
        await ws.send_json({"t": "auth", "pin": pin})
        self.assertEqual((await ws.receive_json())["t"], "auth_ok")
        return ws

    async def _next(self, ws, t):
        for _ in range(8):
            m = await asyncio.wait_for(ws.receive_json(), 2)
            if m.get("t") == t:
                return m
        self.fail("no %s" % t)

    async def test_catalog_after_auth_only(self):
        ws = await self._login()
        m = await self._next(ws, "event_rules")
        self.assertEqual(m["items"][0], {"id": "render", "label": "Render", "kind": "process", "armed": False})
        self.assertNotIn("ffmpeg", json.dumps(m))
        self.assertNotIn("claude", json.dumps(m))
        await ws.close()

    async def test_unauthenticated_arm_ignored_and_nothing_probed(self):
        ws = await self.client.ws_connect("/ws")
        await ws.receive_json()
        await ws.send_json({"t": "event_arm", "id": "render", "on": True})
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(ws.receive_json(), 0.3)
        self.assertEqual(self.probe.calls, [])
        self.assertEqual(self.app["state"].event_armed, {})
        await ws.close()

    async def test_two_clients_share_arm_over_ws(self):
        a, b = await self._login(), await self._login()
        await self._next(a, "event_rules")
        await self._next(b, "event_rules")
        await a.send_json({"t": "event_arm", "id": "render", "on": True})
        r = await self._next(a, "event_arm_result")
        self.assertEqual((r["ok"], r["code"], r["id"]), (True, "ok", "render"))
        cat = await self._next(b, "event_rules")
        self.assertTrue(cat["items"][0]["armed"])
        await a.close()
        await b.close()


class DisabledTests(AioHTTPTestCase):
    async def get_application(self):
        return H.make_app(pin="1234")

    async def test_no_catalog_and_event_arm_is_unknown_type(self):
        ws = await self.client.ws_connect("/ws")
        await ws.receive_json()
        await ws.send_json({"t": "auth", "pin": "1234"})
        seen = []
        for _ in range(6):
            try:
                seen.append((await asyncio.wait_for(ws.receive_json(), 0.3))["t"])
            except asyncio.TimeoutError:
                break
        self.assertNotIn("event_rules", seen)
        await ws.send_json({"t": "event_arm", "id": "render", "on": True})
        m = await asyncio.wait_for(ws.receive_json(), 2)
        self.assertEqual(m["t"], "error")
        self.assertIn("unknown message type", m["msg"])
        await ws.close()


class NoNewSurfaceTests(unittest.TestCase):
    def test_no_new_dependency_or_subprocess(self):
        root = Path(S.__file__).resolve().parent.parent
        src = Path(S.__file__).read_text(encoding="utf-8")
        block = src[src.index("# B11 event rules"):src.index("def update_stream_params")]
        for bad in ("subprocess", "os.system", "Popen", "import psutil", "wmi"):
            self.assertNotIn(bad, block)
        self.assertNotIn("psutil", (root / "server" / "requirements.txt").read_text())


if __name__ == "__main__":
    unittest.main()
