"""Messages to the phone of whoever looks after this device ("alert_url" in config.json: an ntfy topic, or anything
that takes a POST with text): a server that needs a new sign-in or does not answer, an update that failed, the disk
nearly full. For a TV in another household, whose Status page nobody sees. Off without an address.

Only what lasts is told (seen ALERT_TIMES times in a row), once, and once more when it is over; what was told is kept
over a restart. A message that does not get through is tried again at the next look. A device that is off, or whose
Matinee does not start at all, cannot tell so itself."""
import hashlib
import json
import os
import sys
import threading
import time
import urllib.parse
import urllib.request

from . import core, diagnose, jellyfin_api, services
from .core import conf, CONF_DIR, CUT_SHORT, device_name, read_json, t, write_private
from .jellyfin_api import jf, log_net
from .updates import probation_file, UPDATES

ALERTS_FILE = CONF_DIR / "alerts.json"  # {"for": which address, "told": [problems]}
ALERT_EVERY = float(os.environ.get("KINO_ALERT_EVERY", "600"))  # seconds between two looks
ALERT_TIMES = 3  # looks in a row: a server restarting at night wakes nobody
SIGN_IN = ("_login_required", "_auth_rejected")  # the ends of the services' error codes that only a person can mend


def alert_url():
    """The address messages go to, or None: only http(s), never a file."""
    url = conf.get("alert_url")
    if not isinstance(url, str):
        return None
    try:
        u = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return None
    return url.strip() if u.scheme in ("http", "https") and u.hostname else None


def jellyfin_problem():
    if not core.SERVER:
        return None  # not set up yet
    error = (jellyfin_api.login_error or {}).get("error")
    if error in ("auth_rejected", "signed_out", "login_required"):
        return "signin"
    try:
        jf("/System/Info/Public")
    except Exception:
        return "gone"
    return None


def service_problem(session):
    s = session()
    if not s.get("configured") or s.get("ready"):
        return None
    return "signin" if str(s.get("error", "")).endswith(SIGN_IN) else "gone"


def problems():
    """What is wrong now, as "<what>:<which>" ("signin:Podfetch", "gone:Jellyfin", "update:", "disk:")."""
    found = set()
    for name, check in (("Jellyfin", jellyfin_problem),
                        ("Navidrome", lambda: service_problem(services.nd_session)),
                        ("Audiobookshelf", lambda: service_problem(services.abs_session)),
                        ("Podfetch", lambda: service_problem(services.pf_session))):
        what = check()
        if what:
            found.add(f"{what}:{name}")
    nightly, disk = diagnose.nightly_line(), diagnose.disk_line()
    # a version that did not start is left out by the nights after, which then end well: still one to look at
    if nightly and nightly["state"] == "warn" or UPDATES and probation_file("bad"):
        found.add("update:")
    if disk and disk["state"] == "warn":
        found.add("disk:")
    return found


def words(problem, over=False):
    what, _, name = problem.partition(":")
    return t(f"alert_{what}_over" if over else f"alert_{what}", name=name)


def send(url, text):
    """Whether the message got through. The device's name is its title, ASCII as a header needs it."""
    req = urllib.request.Request(url, text.encode(), {"Title": device_name(), "Content-Type": "text/plain; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=15):
            return True
    except (OSError, CUT_SHORT, ValueError) as e:
        # without the address: its topic is all it takes to read the messages
        log_net(f"A message to the phone was not sent: {getattr(e, 'code', None) or e.__class__.__name__}", e)
        return False


class Alerts:
    def __init__(self):
        self.seen = {}  # problem → looks in a row it was there
        self.kept = None  # what ALERTS_FILE holds, also when it could not be written (the disk full: not said again)

    def keep(self, kept):
        self.kept = kept
        write_private(ALERTS_FILE, json.dumps(kept))

    def look(self, url):
        here = hashlib.sha256(url.encode()).hexdigest()[:16]
        kept = self.kept if self.kept is not None else read_json(ALERTS_FILE)
        if not isinstance(kept, dict) or kept.get("for") != here:  # a new address: says that it works
            if not send(url, t("alert_hello")):
                return
            kept = {"for": here, "told": []}
            self.keep(kept)
        told = {p for p in kept.get("told") or [] if isinstance(p, str)}
        now = problems()
        self.seen = {p: self.seen.get(p, 0) + 1 for p in now}
        new = {p for p in now - told if self.seen[p] >= ALERT_TIMES}
        over = told - now
        if not new and not over:
            return
        if send(url, "\n".join([words(p) for p in sorted(new)] + [words(p, over=True) for p in sorted(over)])):
            self.keep({"for": here, "told": sorted((told | new) - over)})

    def loop(self):
        while True:
            url = alert_url()
            if url:
                try:
                    self.look(url)
                except Exception as e:  # never the end of the messages
                    print(f"Messages to the phone: {e.__class__.__name__}", file=sys.stderr)
            time.sleep(ALERT_EVERY)


def start_alerts():
    threading.Thread(target=Alerts().loop, daemon=True).start()
