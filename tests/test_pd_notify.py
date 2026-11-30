import http.server
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SH = ROOT / "tools" / "pd-notify"
CMD = ROOT / "tools" / "pd-notify.cmd"
SECRET_ARG = "SECRET-ARG-VALUE"
SECRET_ENV = "SECRET-ENV-VALUE"


class Recorder(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        self.server.hits.append((self.path, dict(self.headers), self.rfile.read(n).decode()))
        self.send_response(202)
        self.end_headers()

    def log_message(self, *a):
        pass


class FakeEndpoint:
    def __enter__(self):
        self.srv = http.server.HTTPServer(("127.0.0.1", 0), Recorder)
        self.srv.hits = []
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *a):
        self.srv.shutdown()
        self.srv.server_close()

    @property
    def hits(self):
        return self.srv.hits


def run(args, env_extra=None, **kw):
    env = {k: v for k, v in os.environ.items() if k not in ("NTFY_URL", "PD_LABEL", "PD_PORT")}
    env.update(env_extra or {})
    return subprocess.run([str(SH)] + args, env=env, capture_output=True, text=True, timeout=30, **kw)


@unittest.skipUnless(shutil.which("curl") and shutil.which("sh"), "needs sh and curl")
class PdNotifyPosixTest(unittest.TestCase):
    def test_exit_zero_via_loopback_path(self):
        with FakeEndpoint() as ep:
            r = run(["true"], {"PD_PORT": str(ep.port)})
            self.assertEqual(r.returncode, 0)
            path, headers, body = ep.hits[0]
        self.assertEqual(path, "/notify")
        self.assertEqual(headers.get("X-Notify"), "1")
        self.assertIn("exit 0", body)

    def test_nonzero_exit_preserved_and_reported(self):
        with FakeEndpoint() as ep:
            r = run(["sh", "-c", "exit 7"], {"PD_PORT": str(ep.port)})
            self.assertEqual(r.returncode, 7)
            body = ep.hits[0][2]
        self.assertIn("exit 7", body)

    def test_message_has_no_command_env_or_output(self):
        with FakeEndpoint() as ep:
            run(["sh", "-c", "echo printed-output; true " + SECRET_ARG],
                {"PD_PORT": str(ep.port), "SECRETVAR": SECRET_ENV, "PD_LABEL": "nightly"})
            body = ep.hits[0][2]
        self.assertIn("nightly", body)
        for leaked in (SECRET_ARG, SECRET_ENV, "printed-output", str(ROOT), "sh -c"):
            self.assertNotIn(leaked, body)

    def test_ntfy_url_posts_directly_and_is_never_printed(self):
        with FakeEndpoint() as ep:
            url = "http://127.0.0.1:%d/secret-topic-xyz" % ep.port
            r = run(["true"], {"NTFY_URL": url, "PD_PORT": "1"})
            hit = ep.hits[0]
        self.assertEqual(hit[0], "/secret-topic-xyz")
        self.assertNotIn("X-Notify", hit[1])
        self.assertNotIn("secret-topic-xyz", r.stdout + r.stderr)

    def test_unreachable_notifier_keeps_exit_code(self):
        t = time.monotonic()
        r = run(["sh", "-c", "exit 3"], {"PD_PORT": "1"})
        self.assertEqual(r.returncode, 3)
        self.assertLess(time.monotonic() - t, 10)

    def test_missing_configuration_keeps_exit_code(self):
        self.assertEqual(run(["sh", "-c", "exit 5"]).returncode, 5)

    def test_missing_command_and_no_args(self):
        self.assertEqual(run([]).returncode, 2)
        self.assertEqual(run(["definitely-not-a-command-pd"]).returncode, 127)

    def test_interrupt_still_notifies(self):
        with FakeEndpoint() as ep:
            env = dict(os.environ, PD_PORT=str(ep.port))
            env.pop("NTFY_URL", None)
            p = subprocess.Popen([str(SH), "sleep", "30"], env=env, start_new_session=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.5)
            os.killpg(p.pid, signal.SIGINT)  # what Ctrl+C does: whole foreground group
            rc = p.wait(timeout=15)
            for _ in range(50):
                if ep.hits:
                    break
                time.sleep(0.1)
            self.assertTrue(ep.hits, "no notification after interrupt")
        self.assertEqual(rc, 130)
        self.assertIn("exit 130", ep.hits[0][2])


class PdNotifyCmdStructureTest(unittest.TestCase):
    """Structural only: nothing here runs on Windows."""

    def setUp(self):
        self.text = CMD.read_text(encoding="utf-8")

    def test_returns_wrapped_exit_code(self):
        self.assertIn("exit /b %PD_RC%", self.text)

    def test_message_never_built_from_arguments(self):
        for line in self.text.splitlines():
            if "PD_MSG" in line and "set " in line.lower():
                self.assertNotIn("%*", line)
                self.assertNotIn("%1", line)

    def test_ntfy_url_not_on_command_line(self):
        self.assertIn("-K -", self.text)
        for line in self.text.splitlines():
            if "curl" in line.lower():
                # the URL may feed curl's stdin (before the pipe), never its arguments
                self.assertNotIn("%NTFY_URL%", line.split("|")[-1])


if __name__ == "__main__":
    unittest.main()
