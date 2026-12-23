"""deploy/support-inbox against senders that are no Matinee (slow ones, many addresses), and a report sent to an
inbox that answers with another address."""
import http.client
import http.server
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import ROOT, free_port, temp_dir

sys.path.insert(0, str(ROOT / "backend"))
import support  # noqa: E402

GZ = b"\x1f\x8b" + b"x" * 100


class InboxAbuseTest(unittest.TestCase):
    def start(self, **env):
        self.dir = Path(temp_dir("kino-inbox-")) / "in"
        self.port = free_port()
        proc = subprocess.Popen([sys.executable, str(ROOT / "deploy" / "support-inbox"), "--dir", str(self.dir),
                                 "--port", str(self.port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env=dict(os.environ, **env))
        self.addCleanup(lambda: (proc.terminate(), proc.wait(5)))
        for _ in range(100):
            try:
                self.post("/ACD347", b"")
                return
            except OSError:
                time.sleep(0.05)
        raise AssertionError("the inbox did not start")

    def post(self, path, data, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request("POST", "/report" + path, body=data, headers=headers or {})
            return c.getresponse().status
        finally:
            c.close()

    def test_a_trickling_sender_keeps_no_place_for_ever(self):
        self.start(KINO_INBOX_READ_TIME="1")
        held = []
        for _ in range(4):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            c.putrequest("POST", "/report/ACD347")
            c.putheader("Content-Length", "1000")
            c.endheaders()
            c.send(b"\x1f\x8b")
            held.append(c)
        self.addCleanup(lambda: [c.close() for c in held])
        time.sleep(0.3)
        self.assertEqual(self.post("/ACD347", GZ), 503, "all places taken")
        for c in held:  # a byte now and then: within each read's timeout, never done
            c.send(b"x")
        time.sleep(1.2)
        for c in held:
            c.send(b"x")
        self.assertEqual([c.getresponse().status for c in held], [408] * 4)
        self.assertEqual(self.post("/ACD347", GZ), 200, "the places free again")

    def test_a_length_that_is_no_number_is_answered(self):
        self.start()
        for length in ("abc", "-1", "\u00b2"):  # "²" counts as a digit, but int() does not take it
            self.assertEqual(self.post("/ACD347", b"", {"Content-Length": length}), 400, length)

    def test_many_addresses_lock_nobody_out(self):
        self.start()
        for n in range(4100):  # more than it remembers, as from an IPv6 network
            self.assertEqual(self.post("/ACD347", b"not gzip", {"X-Forwarded-For": f"2001:db8::{n:x}"}), 400)
        self.assertEqual(self.post("/ACD347", GZ, {"X-Forwarded-For": "192.0.2.7"}), 200)
        self.assertEqual(len(list(self.dir.iterdir())), 1)


class ReportRedirectedTest(unittest.TestCase):
    def test_a_report_sent_elsewhere_is_not_said_sent(self):
        """A redirect would be followed as a GET without the report, and its 200 taken for "sent"."""
        asked = []

        class Moved(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                asked.append(("POST", self.path))
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self):
                asked.append(("GET", self.path))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Moved)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        conf = temp_dir("kino-support-conf-")
        with mock.patch.dict(os.environ, {"KINO_SUPPORT_URL": f"http://127.0.0.1:{srv.server_port}/report",
                                          "XDG_CONFIG_HOME": conf}):
            self.assertEqual(support.support_send("test"), {"error": "support_failed"})
        self.assertEqual([m for m, _ in asked], ["POST"], "not followed")


if __name__ == "__main__":
    unittest.main()
