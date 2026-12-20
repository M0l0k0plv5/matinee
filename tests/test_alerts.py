"""Messages to the phone of whoever looks after the device, against a fake ntfy."""
import json
import os
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from helpers import ROOT, Backend, temp_dir, wait_for
from mockjf import MockJellyfin


class FakeNtfy:
    def __init__(self):
        self.messages, self.tries, self.status = [], 0, 200
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                text = self.rfile.read(int(self.headers["Content-Length"])).decode()
                fake.tries += 1
                if fake.status == 200:
                    fake.messages.append((self.path, self.headers["Title"], text))
                self.send_response(fake.status)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/topic-for-tests"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def texts(self):
        return [m[2] for m in self.messages]

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class AlertsTest(unittest.TestCase):
    def setUp(self):
        self.mock = MockJellyfin().start()
        self.addCleanup(self.mock.stop)
        self.ntfy = FakeNtfy()
        self.addCleanup(self.ntfy.stop)

    def backend(self, **conf):
        b = Backend(self.mock.url, env={"KINO_ALERT_EVERY": "0.2"}, conf=conf).start()
        self.addCleanup(b.stop)
        return b

    def test_told_once(self):
        b = self.backend(alert_url=self.ntfy.url, device_name="Café")
        wait_for(lambda: self.ntfy.messages, msg="the first message")
        self.assertEqual(self.ntfy.messages[0], ("/topic-for-tests", "Cafe", "Messages from this TV are on"))
        self.mock.stop()
        wait_for(lambda: any("Jellyfin does not answer" in x for x in self.ntfy.texts()), timeout=30, msg="the server gone, told")
        kept = json.loads((b.conf / "alerts.json").read_text())
        self.assertIn("gone:Jellyfin", kept["told"])
        self.assertNotIn("topic-for-tests", json.dumps(kept), "the address is kept in config.json only")
        n = len([x for x in self.ntfy.texts() if "does not answer" in x])
        with self.assertRaises(AssertionError):
            wait_for(lambda: len([x for x in self.ntfy.texts() if "does not answer" in x]) > n, timeout=2)

    def test_not_sent_tried_again(self):
        self.ntfy.status = 500
        b = self.backend(alert_url=self.ntfy.url)
        wait_for(lambda: self.ntfy.tries >= 2, msg="tried again")
        self.assertFalse((b.conf / "alerts.json").exists(), "not taken for told")
        self.assertNotIn("topic-for-tests", b.logtext(), "the address stays out of the log")
        self.ntfy.status = 200
        wait_for(lambda: self.ntfy.messages, msg="sent once it can be")

    def test_off_without_an_address(self):
        for url in (None, "", "file:///etc/passwd", "nonsense", 5):
            with self.subTest(url=url):
                b = self.backend(**({"alert_url": url} if url is not None else {}))
                with self.assertRaises(AssertionError):
                    wait_for(lambda: (b.conf / "alerts.json").exists(), timeout=0.7)
        self.assertEqual(self.ntfy.tries, 0)

    def test_only_what_lasts_and_when_it_is_over(self):
        """Look by look, with what is wrong given: in a process of its own, whose settings are a temporary folder's."""
        code = """
import json
from backend import alerts, services
out, wrong, through = [], set(), [True]
alerts.send = lambda url, text: through[0] and (out.append(text) or True)
alerts_problems, alerts.problems = alerts.problems, lambda: set(wrong)
def look(a, *now, n=1):
    wrong.clear(); wrong.update(now); out.clear()
    for _ in range(n): a.look("https://example.com/x")
    return list(out)
a, r = alerts.Alerts(), []
r.append(look(a))                                  # the address is new
r.append(look(a, "gone:Jellyfin", n=2))            # a restart of the server
r.append(look(a))
r.append(look(a, "signin:Podfetch", "disk:", n=6)) # lasts: once, in one message
r.append(look(alerts.Alerts(), "signin:Podfetch", "disk:", n=6))  # Matinee started again
through[0] = False
r.append(look(a, "disk:"))                         # over, but not got through
through[0] = True
r.append(look(a, "disk:", n=3))
r.append([alerts.service_problem(lambda e=e: {"configured": True, "ready": False, "error": e})
          for e in ("nd_auth_rejected", "abs_login_required", "pf_unreachable")])
r.append([alerts.service_problem(lambda: {"configured": False}), alerts.service_problem(lambda: {"configured": True, "ready": True})])
def full(*_):
    raise OSError(28, "No space left on device")
alerts.write_private = full                        # the disk full: alerts.json not written
def look_full(a, *now, n=1):
    wrong.clear(); wrong.update(now); out.clear()
    for _ in range(n):
        try:
            a.look("https://example.com/another")
        except OSError:
            pass
    return list(out)
r.append(look_full(alerts.Alerts(), "disk:", n=6))
print(json.dumps(r))
"""
        home = temp_dir("kino-alerts-")
        env = {**os.environ, "XDG_CONFIG_HOME": home, "XDG_STATE_HOME": home, "XDG_CACHE_HOME": home, "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
        p = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        r = json.loads(p.stdout.splitlines()[-1])
        self.assertEqual(r[0], ["Messages from this TV are on"])
        self.assertEqual(r[1:3], [[], []], "a short one is not told, nor that it is over")
        self.assertEqual(r[3], ["The disk is nearly full\nPodfetch needs you to sign in again"])
        self.assertEqual(r[4], [], "told already, before the restart")
        self.assertEqual(r[5:7], [[], ["Podfetch signed in again"]], "tried again until it gets through, then once")
        self.assertEqual(r[7], ["signin", "signin", "gone"])
        self.assertEqual(r[8], [None, None])
        self.assertEqual(r[9], ["Messages from this TV are on", "The disk is nearly full"], "each once, also with the disk full")


if __name__ == "__main__":
    unittest.main()
