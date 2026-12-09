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

@unittest.skipUnless(shutil.which("curl") and shutil.which("sh"), "needs sh and curl")
class PdNotifySayTest(unittest.TestCase):
    """B13-Lite: `pd-notify --say TEXT` for agent hooks."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def say(self, text, env_extra=None, stdin=None):
        env = {"TMPDIR": self.tmp.name}
        env.update(env_extra or {})
        return run(["--say", text], env, input=stdin)

    def test_sends_exactly_the_text_over_loopback(self):
        with FakeEndpoint() as ep:
            r = self.say("Claude needs you", {"PD_PORT": str(ep.port)})
            path, headers, body = ep.hits[0]
        self.assertEqual(r.returncode, 0)
        self.assertEqual((path, body), ("/notify", "Claude needs you"))
        self.assertEqual(headers.get("X-Notify"), "1")

    def test_ntfy_url_direct_and_never_printed(self):
        with FakeEndpoint() as ep:
            url = "http://127.0.0.1:%d/secret-topic-xyz" % ep.port
            r = self.say("Claude is done", {"NTFY_URL": url, "PD_PORT": "1"})
            hit = ep.hits[0]
        self.assertEqual((hit[0], hit[2]), ("/secret-topic-xyz", "Claude is done"))
        self.assertNotIn("secret-topic-xyz", r.stdout + r.stderr)
        for f in Path(self.tmp.name).iterdir():
            self.assertNotIn("secret-topic-xyz", f.read_text())

    def test_stdin_env_and_cwd_never_reach_the_request(self):
        payload = '{"message":"%s","cwd":"/home/x/%s"}' % (SECRET_ARG, SECRET_ENV)
        with FakeEndpoint() as ep:
            self.say("Claude needs you", {"PD_PORT": str(ep.port), "SECRETVAR": SECRET_ENV,
                                          "PD_LABEL": "should-not-appear"}, stdin=payload)
            path, headers, body = ep.hits[0]
        blob = path + body + repr(headers)
        for leaked in (SECRET_ARG, SECRET_ENV, "should-not-appear", str(ROOT), "/home/x"):
            self.assertNotIn(leaked, blob)

    def test_cooldown_sends_once_per_text(self):
        with FakeEndpoint() as ep:
            env = {"PD_PORT": str(ep.port)}
            self.assertEqual(self.say("Claude needs you", env).returncode, 0)
            self.assertEqual(self.say("Claude needs you", env).returncode, 0)
            self.say("Claude is done", env)
            bodies = [h[2] for h in ep.hits]
        self.assertEqual(bodies, ["Claude needs you", "Claude is done"])

    def test_cooldown_zero_disables_and_bad_value_falls_back(self):
        with FakeEndpoint() as ep:
            for _ in range(2):
                self.say("Claude needs you", {"PD_PORT": str(ep.port), "PD_COOLDOWN": "0"})
            self.assertEqual(len(ep.hits), 2)
            for _ in range(2):
                self.say("Other text", {"PD_PORT": str(ep.port), "PD_COOLDOWN": "abc"})
            self.assertEqual(len(ep.hits), 3)

    def test_expired_cooldown_sends_again(self):
        with FakeEndpoint() as ep:
            env = {"PD_PORT": str(ep.port), "PD_COOLDOWN": "1"}
            self.say("Claude needs you", env)
            time.sleep(2.1)
            self.say("Claude needs you", env)
            self.assertEqual(len(ep.hits), 2)

    def test_failed_send_does_not_mute_the_next_one(self):
        self.assertEqual(self.say("Claude needs you", {"PD_PORT": "1"}).returncode, 0)
        with FakeEndpoint() as ep:
            self.say("Claude needs you", {"PD_PORT": str(ep.port)})
            self.assertEqual(len(ep.hits), 1)

    def test_unreachable_or_unconfigured_or_unwritable_exits_zero_quietly(self):
        t = time.monotonic()
        r = self.say("Claude needs you", {"PD_PORT": "1"})
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        self.assertLess(time.monotonic() - t, 10)
        with FakeEndpoint() as ep:
            r = self.say("Claude needs you", {"PD_PORT": str(ep.port), "TMPDIR": "/definitely/not/here"})
            self.assertEqual(r.returncode, 0)
            self.assertEqual(len(ep.hits), 1)

    def test_invalid_text_is_refused_and_sends_nothing(self):
        bad = ["", "x" * 41, "a\nb", "a\tb", "x\x1b[31m", "a\x7fb", "a\u202eb", "a\u2066b",
               "a\u200fb", "a\u061cb", "a\x85b"]
        with FakeEndpoint() as ep:
            for text in bad:
                r = self.say(text, {"PD_PORT": str(ep.port)})
                self.assertEqual(r.returncode, 1, repr(text))
                self.assertEqual(r.stdout, "")
                self.assertLess(len(r.stderr), 120)
            self.assertEqual(ep.hits, [])

    def test_boundary_and_unicode_text_accepted(self):
        with FakeEndpoint() as ep:
            self.say("x" * 40, {"PD_PORT": str(ep.port)})
            self.say("Done \u2713", {"PD_PORT": str(ep.port)})
            self.assertEqual([h[2] for h in ep.hits], ["x" * 40, "Done \u2713"])

    def test_errors_never_exit_two(self):
        # exit 2 from a Claude Code Stop hook blocks the agent from stopping
        for args in (["--say"], ["--say", "a", "b"], ["--say", ""]):
            self.assertEqual(run(args).returncode, 1, args)

    def test_say_does_not_execute_anything(self):
        marker = Path(self.tmp.name) / "ran"
        self.say("$(touch %s)" % marker)
        self.say("`touch %s`" % marker)
        self.assertFalse(marker.exists())

    def test_cooldown_file_is_never_written_through_a_symlink(self):
        victim = Path(self.tmp.name) / "victim.txt"
        victim.write_text("keep")
        with FakeEndpoint() as ep:
            env = {"PD_PORT": str(ep.port)}
            self.say("Claude needs you", env)              # creates the real stamp file
            stamp = next(Path(self.tmp.name).glob("pd-notify-say-*"))
            stamp.unlink()
            stamp.symlink_to(victim)                       # what a hostile local user would plant
            self.say("Claude needs you", env)
        self.assertEqual(victim.read_text(), "keep")

    def test_wrap_mode_unchanged(self):
        with FakeEndpoint() as ep:
            r = run(["sh", "-c", "exit 4"], {"PD_PORT": str(ep.port)})
        self.assertEqual(r.returncode, 4)
        self.assertIn("exit 4", ep.hits[0][2])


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

    def test_batch_commands_are_started_with_call_and_others_are_not(self):
        # Without call, a wrapped npm.cmd never returns to the wrapper: no notification.
        # call re-parses % and ^ in arguments, so executables must keep the plain path.
        wrap = self.text.split("\n:say\n", 1)[0]
        self.assertIn("if defined PD_CALL (call %*) else (%*)", wrap)
        for ext in (".cmd", ".bat"):
            self.assertIn('if /i "%~x1"=="' + ext + '" set "PD_CALL=1"', wrap)
        self.assertEqual(wrap.count("call %*"), 1)
        # exactly one other place runs the wrapped command, and it is the plain form
        self.assertEqual(wrap.count("(%*)"), 1)

    def test_say_mode_structure(self):
        body = self.text.split("\n:say\n", 1)[1]
        self.assertNotIn("exit /b 2", body)           # exit 2 can block an agent hook
        self.assertIn("-f", body)                     # an HTTP error must not count as sent
        self.assertIn("$env:PD_SAY_TEXT", body)       # text reaches PowerShell via env, not argv
        self.assertNotIn("%*", body)
        for line in body.splitlines():
            if "powershell" in line.lower() and "-Command" in line:
                self.assertNotIn("%PD_SAY_TEXT%", line)
            if "curl" in line.lower() and "|" in line:
                self.assertNotIn("%NTFY_URL%", line.split("|")[-1])


if __name__ == "__main__":
    unittest.main()
