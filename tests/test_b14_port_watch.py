"""B14 port watch: a B11 rule kind that fires when a TCP listener on an operator-chosen port
stops (or starts). Deterministic: fake probe, fake clock, recorded ntfy sends, hand-built
listener-table buffers. The real Windows table read is tested only when run on Windows."""
import asyncio
import inspect
import json
import os
import struct
import sys
import tempfile
import types
import unittest
from pathlib import Path

from tests import helpers as H
from tests.test_b11_event_rules import FakeProbe, ProbeSwap, add_client

S = H.S
PORT = 54321           # sentinel: must never appear in any outbound text, log or error
PORT2 = 54322


class PortProbe(FakeProbe):
    """FakeProbe that also understands the optional need_ports argument."""

    def __init__(self):
        super().__init__()
        self.ports = {PORT, 8080}
        self.shapes = []

    def __call__(self, need_procs, need_titles, need_ports=None):
        self.shapes.append((need_procs, need_titles, need_ports))
        out = super().__call__(need_procs, need_titles)
        if need_ports:
            out["ports"] = set() if self.empty else set(self.ports)
        return out


def doc(rules=None, **kw):
    d = {"version": 1, "rules": rules or [
        {"id": "render", "label": "Render", "kind": "process", "image": "ffmpeg.exe"},
        {"id": "web", "label": "Web app", "kind": "port", "port": PORT, "fire_on": "stops"},
        {"id": "up", "label": "Service", "kind": "port", "port": PORT2, "fire_on": "starts"},
    ]}
    d.update(kw)
    return d


def load(d, server_port=None):
    p = Path(tempfile.mkdtemp()) / "ev.json"
    p.write_text(json.dumps(d))
    try:
        return S.load_event_rules_config(str(p), server_port) if server_port is not None \
            else S.load_event_rules_config(str(p))
    finally:
        p.unlink()
        p.parent.rmdir()


class PortSwap(ProbeSwap):
    def setUp(self):
        super().setUp()
        self.probe = PortProbe()
        S._probe_events = self.probe


class LoaderTests(PortSwap):
    def test_valid_port_rules(self):
        r = load(doc())["rules"]
        self.assertEqual((r["web"]["kind"], r["web"]["port"], r["web"]["fire_on"]), ("port", PORT, "stops"))
        self.assertEqual(r["web"]["suffix"], "service stopped listening")
        self.assertEqual(r["up"]["suffix"], "service started listening")

    def test_bad_port_rules_are_refused_without_echoing_the_port(self):
        good = {"id": "web", "label": "Web", "kind": "port", "port": PORT, "fire_on": "stops"}
        bad = [dict(good, port=v) for v in (str(PORT), True, float(PORT), 0, 1023, 65536, -1, None, [PORT])]
        bad += [dict(good, fire_on="always"), dict(good, fire_on="match_ends"),
                {k: v for k, v in good.items() if k != "fire_on"},
                {k: v for k, v in good.items() if k != "port"},
                dict(good, extra=1), dict(good, image="a.exe"), dict(good, title_contains="abc")]
        for e in bad:
            with self.assertRaises(SystemExit) as cm:
                load(doc(rules=[e]))
            self.assertNotIn(str(PORT), str(cm.exception), e)
        # a process or window rule may not carry a port key
        with self.assertRaises(SystemExit):
            load(doc(rules=[{"id": "p", "label": "P", "kind": "process", "image": "a.exe", "port": 8080}]))

    def test_port_equal_to_server_port_is_refused(self):
        with self.assertRaises(SystemExit) as cm:
            load(doc(), server_port=PORT)
        self.assertIn("web", str(cm.exception))
        self.assertNotIn(str(PORT), str(cm.exception))
        load(doc(), server_port=8765)  # a different server port is fine

    def test_two_rules_may_share_a_port(self):
        rules = [{"id": "a", "label": "A", "kind": "port", "port": PORT, "fire_on": "stops"},
                 {"id": "b", "label": "B", "kind": "port", "port": PORT, "fire_on": "starts"}]
        self.assertEqual(set(load(doc(rules=rules))["rules"]), {"a", "b"})

    def test_unhashable_or_non_string_kind_exits_cleanly(self):
        for kind in ([], {}, 5, None, ["port"]):
            with self.assertRaises(SystemExit):   # used to raise TypeError on an unhashable kind
                load(doc(rules=[{"id": "x", "label": "X", "kind": kind}]))

    def test_existing_kinds_still_load(self):
        self.assertIn("render", load(doc())["rules"])


class EngineTests(PortSwap, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.app = H.make_app(pin="1234", ntfy="http://127.0.0.1:9/t", event_rules=load(doc()))
        self.st = self.app["state"]
        self.st.event_task = types.SimpleNamespace(done=lambda: False)
        self.st.http = object()
        self.c1, self.c2 = add_client(self.app), add_client(self.app)

    async def arm(self, rid, on=True):
        self.c1.last_event_arm = 0.0
        await S.handle_event_arm(self.app, self.c1, {"t": "event_arm", "id": rid, "on": on})
        return [m for m in self.c1.ws.out if m.get("t") == "event_arm_result"][-1]

    async def step(self, n=1, t0=1000.0):
        for i in range(n):
            await S.event_step(self.app, t0 + i)

    def everything_sent(self):
        return json.dumps([self.sent, self.c1.ws.out, self.c2.ws.out])

    async def test_stops_fires_after_two_polls_once_with_fixed_text(self):
        self.assertEqual((await self.arm("web"))["code"], "ok")
        self.probe.ports = {8080}
        await self.step(1)
        self.assertEqual(self.sent, [])
        await self.step(1, 1001.0)
        self.assertEqual(self.sent, ["Web app: service stopped listening"])
        self.assertNotIn("web", self.st.event_armed)
        await self.step(3, 1002.0)
        self.assertEqual(len(self.sent), 1)

    async def test_starts_rule_needs_no_listener_to_arm_and_fires_when_it_appears(self):
        self.assertEqual((await self.arm("up"))["code"], "ok")
        self.probe.ports = {8080, PORT2}
        await self.step(2)
        self.assertEqual(self.sent, ["Service: service started listening"])

    async def test_wrong_baseline_is_refused_both_ways(self):
        self.probe.ports = {8080}
        self.assertEqual((await self.arm("web"))["code"], "not_available")   # stops needs a listener
        self.probe.ports = {PORT2}
        self.assertEqual((await self.arm("up"))["code"], "not_available")    # starts needs none
        self.assertEqual(self.st.event_armed, {})

    async def test_flap_never_fires(self):
        await self.arm("web")
        for i, p in enumerate(({8080}, {PORT}, {8080}, {PORT})):
            self.probe.ports = p
            await S.event_step(self.app, 1000.0 + i)
        self.assertEqual(self.sent, [])

    async def test_empty_or_failing_probe_is_unknown_never_a_flip(self):
        await self.arm("web")
        self.probe.empty = True
        await self.step(2)
        self.assertEqual(self.sent, [])
        self.assertIn("web", self.st.event_armed)
        self.probe.empty = False
        self.probe.raise_exc = OSError("boom")
        await self.step(3, 2000.0)
        self.assertEqual(self.st.event_armed, {})   # three unknowns disarm everything
        self.assertEqual(self.sent, [])

    async def test_probe_asks_for_ports_only_when_a_port_rule_is_armed(self):
        await self.arm("render")
        await self.step(1)
        self.assertEqual(self.probe.shapes[-1][:2], (True, False))
        self.assertFalse(self.probe.shapes[-1][2])
        await self.arm("web")
        await self.step(1, 1001.0)
        self.assertEqual(self.probe.shapes[-1], (True, False, True))   # mixed kinds, one probe
        await self.arm("render", on=False)
        await self.step(1, 1002.0)
        self.assertEqual(self.probe.shapes[-1][:2], (False, False))

    async def test_two_argument_probe_still_works_for_non_port_rules(self):
        two = FakeProbe()
        S._probe_events = two                      # the B11 test double: no need_ports parameter
        await self.arm("render")
        await self.step(2)
        self.assertEqual(two.calls[-1], (True, False))

    async def test_mixed_kinds_fire_independently(self):
        await self.arm("render")
        await self.arm("web")
        self.probe.procs = set()
        self.probe.ports = {8080}
        await self.step(2)
        self.assertEqual(sorted(self.sent), ["Render: process exited", "Web app: service stopped listening"])

    async def test_port_number_never_leaves_the_server(self):
        await self.arm("web")
        await self.arm("up")
        self.probe.ports = {8080, PORT2}
        with self.assertLogs(S.log, level="DEBUG") as cm:
            S.log.debug("keepalive")
            await self.step(2)
            self.probe.raise_exc = OSError("boom %d" % PORT)
            await self.arm("render")
            await self.step(1, 2000.0)
        self.assertGreaterEqual(len(self.sent), 2)
        for blob in (self.everything_sent(), "\n".join(cm.output)):
            self.assertNotIn(str(PORT), blob)
            self.assertNotIn(str(PORT2), blob)
        cat = [m for m in self.c2.ws.out if m.get("t") == "event_rules"][-1]
        for item in cat["items"]:
            self.assertEqual(set(item), {"id", "label", "kind", "armed"})

    async def test_shared_rate_caps_cover_port_rules(self):
        rules = [{"id": "p%d" % i, "label": "P%d" % i, "kind": "port", "port": 54330 + i, "fire_on": "stops"}
                 for i in range(5)]
        app = H.make_app(pin="1234", ntfy="http://127.0.0.1:9/t", event_rules=load(doc(rules=rules)))
        st = app["state"]
        st.event_task = types.SimpleNamespace(done=lambda: False)
        st.http = object()
        c = add_client(app)
        self.probe.ports = {54330 + i for i in range(5)}
        for i in range(5):
            c.last_event_arm = 0.0
            await S.handle_event_arm(app, c, {"t": "event_arm", "id": "p%d" % i, "on": True})
        self.probe.ports = set()
        self.probe.empty = False
        self.probe.ports = {1}  # non-empty, none of ours
        for i in range(2):
            await S.event_step(app, 1000.0 + i)
        self.assertEqual(len(self.sent), 3)   # burst of 3, the other two dropped

    async def test_idle_means_no_probe_at_all(self):
        n = len(self.probe.shapes)
        await self.step(3)
        self.assertEqual(len(self.probe.shapes), n)

    async def test_expiry_disarms_silently(self):
        await self.arm("web")
        await S.event_step(self.app, self.st.event_armed["web"]["expires"] + 1)
        self.assertEqual((self.st.event_armed, self.sent), ({}, []))

    async def test_phone_cannot_supply_a_port(self):
        for msg in ({"t": "event_arm", "id": "web", "on": True, "port": 22},
                    {"t": "event_arm", "id": "port:22", "on": True},
                    {"t": "event_arm", "id": 22, "on": True}):
            self.c1.last_event_arm = 0.0
            await S.handle_event_arm(self.app, self.c1, msg)
        codes = [m["code"] for m in self.c1.ws.out if m.get("t") == "event_arm_result"]
        self.assertEqual(codes, ["invalid_request", "invalid_request", "invalid_request"])
        self.assertEqual(self.st.event_armed, {})


def v4_row(port, state=2, pid=1234):
    return struct.pack("<LLL", state, 0x0100007F, port >> 8 | (port & 255) << 8) + struct.pack("<LLL", 0, 0, pid)


def v6_row(port, pid=1234):
    return (bytes(16) + struct.pack("<L", 0) + struct.pack("<L", port >> 8 | (port & 255) << 8)
            + bytes(16) + struct.pack("<LLLL", 0, 0, 2, pid))[:56].ljust(56, b"\0")


class TableParserTests(unittest.TestCase):
    def test_row_sizes(self):
        self.assertEqual((len(v4_row(80)), len(v6_row(80))), (24, 56))

    def test_ipv4_ports_only(self):
        raw = struct.pack("<L", 3) + v4_row(8080) + v4_row(54321) + v4_row(443)
        self.assertEqual(S._listen_ports_from_table(raw, v6=False), {8080, 54321, 443})

    def test_ipv6_ports_only(self):
        raw = struct.pack("<L", 2) + v6_row(8501) + v6_row(3000)
        self.assertEqual(S._listen_ports_from_table(raw, v6=True), {8501, 3000})

    def test_result_holds_nothing_but_ints(self):
        raw = struct.pack("<L", 1) + v4_row(8080, pid=4242)
        out = S._listen_ports_from_table(raw, v6=False)
        self.assertTrue(all(type(p) is int for p in out))
        self.assertNotIn(4242, out)

    def test_empty_table_is_empty_set(self):
        self.assertEqual(S._listen_ports_from_table(struct.pack("<L", 0), v6=False), set())

    def test_short_or_oversized_tables_raise(self):
        with self.assertRaises(OSError):
            S._listen_ports_from_table(struct.pack("<L", 5) + v4_row(80), v6=False)   # count > data
        with self.assertRaises(OSError):
            S._listen_ports_from_table(b"\x00\x00", v6=False)
        with self.assertRaises(OSError):
            S._listen_ports_from_table(struct.pack("<L", 5000) + b"\0" * 24 * 5000, v6=False)  # row cap


class ProbeSourceTests(unittest.TestCase):
    def test_probe_reads_the_table_only(self):
        src = inspect.getsource(S._probe_events_win32) + inspect.getsource(S._listen_ports_from_table)
        for banned in ("socket", "subprocess", "connect", "netstat", "psutil", "os.system"):
            self.assertNotIn(banned, src)

    def test_unsupported_probe_accepts_the_new_argument(self):
        with self.assertRaises(NotImplementedError):
            S._probe_events_unsupported(False, False, True)


@unittest.skipUnless(sys.platform == "win32", "needs the real Windows listener table")
class RealWindowsTableTests(unittest.TestCase):
    def test_sees_a_real_listener_and_forgets_it_when_closed(self):
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        self.assertIn(port, S._probe_events_win32(False, False, True)["ports"])
        s.close()
        self.assertNotIn(port, S._probe_events_win32(False, False, True)["ports"])


if __name__ == "__main__":
    unittest.main()
