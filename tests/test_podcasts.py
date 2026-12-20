"""Podcasts from Podfetch: signing in from the settings (with a user name and password, or none), what the backend
gives the UI, and episodes in the music player with their progress going back to Podfetch, against a fake Podfetch."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import HAVE_FFMPEG, HAVE_MPV, ROOT, Backend, fake_mpv_dir, temp_dir, wait_for
from mockjf import MockJellyfin
from mockpf import EPISODE_SECONDS, PF_API_KEY, PF_PASSWORD, PF_USER, MockPodfetch
from test_music import make_audio


def sign_in(b, pf, user=PF_USER, password=PF_PASSWORD):
    return b.request("/service", {"service": "podfetch", "server": pf.url, "username": user, "password": password})


class PodfetchSessionTest(unittest.TestCase):
    def setUp(self):
        self.mock = MockJellyfin().start()
        self.pf = MockPodfetch().start()
        self.b = Backend(self.mock.url).start()

    def tearDown(self):
        self.b.stop()
        self.mock.stop()
        self.pf.stop()

    def conf(self):
        return json.loads((self.b.conf / "config.json").read_text())

    def test_not_set_up(self):
        self.assertEqual(self.b.request("/pf/session")[1], {"configured": False})
        self.assertEqual(self.b.request("/pf/podcasts")[0], 503)
        self.assertEqual(self.b.request("/settings")[1]["podfetch"], None)

    def test_sign_in_from_the_settings(self):
        self.assertEqual(sign_in(self.b, self.pf, password="wrong"), (400, {"error": "service_rejected"}))
        self.assertEqual(sign_in(self.b, self.pf, user="", password=""), (400, {"error": "service_rejected"}),
                         "this Podfetch asks for a sign-in")
        self.assertEqual(sign_in(self.b, self.pf, password=""), (400, {"error": "service_missing_secret"}))
        self.assertNotIn("podfetch", self.conf(), "nothing kept that does not work")
        self.assertEqual(sign_in(self.b, self.pf)[0], 200)
        self.assertEqual(self.conf()["podfetch"], {"server": self.pf.url, "username": PF_USER})
        self.assertEqual(json.loads((self.b.conf / "podfetch.json").read_text()), {"password": PF_PASSWORD})
        self.assertEqual((self.b.conf / "podfetch.json").stat().st_mode & 0o777, 0o600)
        self.assertNotIn(PF_PASSWORD, json.dumps(self.conf()))
        self.assertEqual(self.b.request("/pf/session")[1], {"configured": True, "ready": True})
        self.assertEqual(self.b.request("/settings")[1]["podfetch"], {"server": self.pf.url, "username": PF_USER})
        self.assertIn({"name": "Podfetch", "ok": True}, self.b.request("/overview")[1]["servers"])
        self.assertEqual(self.b.request("/service", {"service": "podfetch", "remove": True})[0], 200)
        self.assertNotIn("podfetch", self.conf())
        self.assertFalse((self.b.conf / "podfetch.json").exists())
        self.assertEqual(self.b.request("/pf/session")[1], {"configured": False})

    def test_a_podfetch_without_sign_in(self):
        self.pf.auth = False
        self.assertEqual(sign_in(self.b, self.pf, user="", password="")[0], 200)
        self.assertEqual(self.conf()["podfetch"], {"server": self.pf.url})
        self.assertFalse((self.b.conf / "podfetch.json").exists())
        self.assertEqual(self.b.request("/pf/session")[1], {"configured": True, "ready": True})
        self.pf.auth = True  # it asks for one now
        self.assertEqual(self.b.request("/pf/session")[1], {"configured": True, "ready": False, "error": "pf_login_required"})

    def test_what_the_ui_gets(self):
        sign_in(self.b, self.pf)
        code, r = self.b.request("/pf/podcasts")
        self.assertEqual(code, 200)
        self.assertEqual([(p["id"], p["name"], p["cover"]) for p in r["podcasts"]],
                         [("p2", "Another Show", True), ("p1", "Zeitfragen", True)], "by their name")
        code, img = self.b.request("/pf/cover/p1")
        self.assertEqual(code, 200)
        self.assertTrue(img.startswith(b"\x89PNG"), "fetched with the API key Podfetch put on its address")
        self.assertEqual(self.b.request("/pf/cover/nope")[0], 404)
        self.pf.heard["e-22222222"] = 2
        code, page = self.b.request("/pf/podcast/p1")
        self.assertEqual(code, 200)
        self.assertEqual(page["podcast"]["author"], "Radio One")
        self.assertEqual([(e["id"], e["date"], e["duration"], e["pos"]) for e in page["episodes"]],
                         [("e-11111111", "2026-10-20", EPISODE_SECONDS, 0), ("e-22222222", "2026-10-01", EPISODE_SECONDS, 2)],
                         "the newest first, with where it was left")
        code, recent = self.b.request("/pf/recent")
        self.assertEqual(code, 200)
        self.assertEqual([(e["id"], e["show"]) for e in recent["begun"]], [("e-22222222", "Zeitfragen")])
        self.assertEqual([e["id"] for e in recent["latest"]], ["e-11111111", "e-33333333", "e-22222222"])
        everything = json.dumps([r, page, recent])
        self.assertNotIn(PF_API_KEY, everything, "Podfetch's addresses with its key stay in the backend")
        self.assertNotIn("127.0.0.1", everything)
        self.assertEqual(self.b.request("/pf/podcast/../podcasts")[0], 404)

    def test_an_episode_begun_taken_off_its_row(self):
        """Podfetch cannot forget where an episode was: Matinee hides it from what is begun, until it is put back."""
        sign_in(self.b, self.pf)
        self.pf.heard["e-22222222"] = 2
        begun = lambda: [e["id"] for e in self.b.request("/pf/recent")[1]["begun"]]
        self.assertEqual(begun(), ["e-22222222"])
        self.assertEqual(self.b.request("/forget", {"what": "episode", "id": "e-22222222"})[0], 200)
        self.assertEqual(begun(), [], "off Continue Listening")
        self.assertEqual(self.pf.heard["e-22222222"], 2, "where it was stays on Podfetch")
        self.assertEqual(self.b.request("/hidden")[1]["episodes"], ["e-22222222"])
        self.assertEqual(self.b.request("/forget/undo", {})[0], 200)
        self.assertEqual(begun(), ["e-22222222"], "put back")

    def test_categories(self):
        sign_in(self.b, self.pf)
        pods = {p["id"]: p for p in self.b.request("/pf/podcasts")[1]["podcasts"]}
        self.assertEqual(pods["p1"]["categories"], ["News", "Society & Culture"], "as the feed gives them")
        self.assertEqual(pods["p2"]["categories"], ["Technology", "News"], "each once, without the spaces")
        self.assertEqual(self.b.request("/pf/podcast/p1")[1]["podcast"]["categories"], ["News", "Society & Culture"])

    def test_find_and_follow(self):
        sign_in(self.b, self.pf)
        code, r = self.b.request("/pf/find?q=zeit")
        self.assertEqual(code, 200)
        self.assertEqual([(p["id"], p["name"], p["following"]) for p in r["podcasts"]],
                         [(111, "Zeitfragen", True), (222, "Zeitgeist Weekly", False)], "the one followed known by its feed")
        self.assertEqual(r["podcasts"][0]["art"], "https://art.example/111.jpg")
        self.assertEqual(r["podcasts"][1]["art"], "", "only a picture over https")
        self.assertEqual(self.b.request("/pf/find?q=z")[1], {"podcasts": []}, "two letters at least")
        self.assertEqual(self.b.request("/pf/find?q=..")[1], {"podcasts": []}, "no part of the path that goes elsewhere")
        code, added = self.b.request("/pf/follow", {"id": 222})
        self.assertEqual(code, 200)
        self.assertEqual(self.pf.followed, [222])
        self.assertIn(added["id"], [p["id"] for p in self.b.request("/pf/podcasts")[1]["podcasts"]], "its id in Podfetch")
        self.assertTrue(self.b.request("/pf/find?q=weekly")[1]["podcasts"][0]["following"], "followed now")
        for bad in ("222", True, -1, 2 ** 31, None):
            self.assertEqual(self.b.request("/pf/follow", {"id": bad})[0], 400, bad)
        self.assertEqual(self.b.request("/pf/follow", {"id": 999})[0], 503, "Podfetch could not add it")
        self.assertEqual(self.pf.followed, [222])

    def test_charts_to_follow(self):
        b = Backend(self.mock.url, env={"KINO_CHARTS": self.pf.url, "KINO_LOOKUP": self.pf.url}).start()
        self.addCleanup(b.stop)
        sign_in(b, self.pf)
        code, r = b.request("/pf/charts?country=de")
        self.assertEqual(code, 200)
        self.assertEqual([(p["id"], p["name"], p["following"], p.get("pf")) for p in r["podcasts"]],
                         [(222, "Zeitgeist Weekly", False, None), (111, "Zeitfragen", True, "p1")],
                         "in the charts' order, one the directory no longer has left out, the one followed with its id")
        self.assertEqual(r["podcasts"][0]["art"], "", "only pictures over https")
        self.assertEqual([p["id"] for p in b.request("/pf/charts?country=us")[1]["podcasts"]], [111])
        for bad in ("xx", "", "../de"):
            self.assertEqual(b.request(f"/pf/charts?country={bad}")[0], 400, bad)
        self.pf.charts_down = True
        self.assertEqual(b.request("/pf/charts?country=de")[0], 200, "kept for a while")
        self.assertEqual(b.request("/pf/charts?country=fr"), (503, {"error": "charts_unreachable"}))
        self.assertEqual(b.request("/pf/follow", {"id": 222})[0], 200)
        self.assertEqual(b.request("/pf/charts?country=de")[1]["podcasts"][0]["following"], True, "followed now")

    def test_unfollow(self):
        sign_in(self.b, self.pf)
        self.assertEqual(self.b.request("/pf/unfollow", {"id": "p2"})[0], 200)
        self.assertEqual(self.pf.deleted, [("p2", False)], "its downloads kept unless asked")
        self.assertEqual([p["id"] for p in self.b.request("/pf/podcasts")[1]["podcasts"]], ["p1"])
        self.assertNotIn("e-33333333", [e["id"] for e in self.b.request("/pf/recent")[1]["latest"]], "its episodes gone too")
        self.assertEqual(self.b.request("/pf/unfollow", {"id": "p1", "files": True})[0], 200)
        self.assertEqual(self.pf.deleted[-1], ("p1", True))
        self.assertEqual(self.b.request("/pf/unfollow", {"id": "p1"})[0], 404, "not there any more")
        self.assertEqual(self.b.request("/pf/unfollow", {"id": "../x"})[0], 400)

    def test_marked_as_heard(self):
        sign_in(self.b, self.pf)
        self.assertEqual(self.b.request("/pf/finished", {"id": "e-11111111", "on": True, "duration": EPISODE_SECONDS})[0], 200)
        self.assertEqual(self.pf.heard["e-11111111"], EPISODE_SECONDS)
        self.assertTrue(self.b.request("/pf/podcast/p1")[1]["episodes"][0]["finished"])
        self.assertEqual(self.b.request("/pf/finished", {"id": "e-11111111", "on": False})[0], 200)
        self.assertEqual(self.pf.heard["e-11111111"], 0, "from the start")
        self.assertEqual(self.b.request("/pf/finished", {"id": "a/b", "on": True})[0], 400)


@unittest.skipUnless(HAVE_MPV and HAVE_FFMPEG, "needs mpv and ffmpeg")
class PodcastPlayerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(temp_dir("kino-podcasts-"))
        cls.audio = make_audio(cls.tmp / "episode.ogg", EPISODE_SECONDS)
        cls.mpv_dir = fake_mpv_dir(cls.tmp, speed=1)

    def setUp(self):
        self.mock = MockJellyfin().start()
        self.pf = MockPodfetch(audio_path=self.audio).start()
        self.b = Backend(self.mock.url, mpv_dir=self.mpv_dir, env={"KINO_ABS_SYNC": "0.5"}).start()
        sign_in(self.b, self.pf)

    def tearDown(self):
        self.b.request("/music/control", {"cmd": "stop"})
        self.b.stop()
        self.mock.stop()
        self.pf.stop()

    def status(self):
        return self.b.request("/music/status")[1]

    def test_plays_an_episode_and_tells_podfetch(self):
        self.assertEqual(self.b.request("/pf/play", {"id": "e-11111111"})[0], 200)
        wait_for(lambda: (self.status().get("pos") or 0) > 0.5, msg="playing")
        s = self.status()
        ep = s["queue"][0]
        self.assertEqual((ep["id"], ep["book"], ep["podcast"], ep["title"], ep["artist"]),
                         ("e-11111111", True, "p1", "Episode 2: Later", "Zeitfragen"))
        self.assertEqual([c["title"] for c in ep["chapters"]], ["Intro", "Main"])
        self.assertNotIn("url", ep)
        self.assertNotIn(PF_API_KEY, json.dumps(s))
        self.assertEqual(self.pf.streamed, ["e-11111111"], "its file, with the key, at the address Matinee knows")
        wait_for(lambda: any(e == "e-11111111" and t > 0 for e, t in self.pf.reports), msg=f"where it is: {self.pf.reports}")
        self.assertEqual(self.b.request("/music/control", {"cmd": "speed", "value": 1.5})[0], 200, "as fast as a book")
        wait_for(lambda: not self.status().get("active"), timeout=EPISODE_SECONDS + 10, msg="played to the end")
        wait_for(lambda: self.pf.heard.get("e-11111111") == EPISODE_SECONDS, msg=f"heard to the end: {self.pf.reports}")
        self.assertNotIn(PF_API_KEY, self.b.logtext())
        self.assertNotIn(PF_PASSWORD, self.b.logtext())

    def test_carries_on_where_it_was_left(self):
        self.pf.heard["e-33333333"] = 2
        self.b.request("/pf/play", {"id": "e-33333333"})
        wait_for(lambda: (self.status().get("pos") or 0) >= 2, msg="from 0:02")
        self.b.request("/music/control", {"cmd": "stop"})
        wait_for(lambda: not self.status().get("active"), msg="stopped")
        self.pf.heard["e-33333333"] = EPISODE_SECONDS  # heard to the end: from the start again
        self.b.request("/pf/play", {"id": "e-33333333"})
        wait_for(lambda: self.status().get("pos") is not None, msg="playing")
        self.assertLess(self.status()["pos"], 1.5)

    def test_an_episode_taken_off_comes_back_when_played(self):
        self.assertEqual(self.b.request("/forget", {"what": "episode", "id": "e-33333333"})[0], 200)
        self.assertEqual(self.b.request("/pf/play", {"id": "e-33333333"})[0], 200)
        self.assertEqual(self.b.request("/hidden")[1]["episodes"], [], "back in Continue Listening")

    def test_unknown_episode(self):
        self.assertEqual(self.b.request("/pf/play", {"id": "nope"})[0], 404)
        self.assertEqual(self.b.request("/pf/play", {"id": "a/b"})[0], 400)


class PodcastsOnThisDeviceTest(unittest.TestCase):
    """The setting "podstore": episodes kept on this computer's disk and played from there, also without Podfetch,
    Podfetch's own downloads off meanwhile; back on the server, Podfetch downloads again and the files here go."""
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(temp_dir("kino-podstore-"))
        cls.audio = make_audio(cls.tmp / "episode.ogg", EPISODE_SECONDS)
        cls.mpv_dir = fake_mpv_dir(cls.tmp, speed=1)

    def setUp(self):
        self.mock = MockJellyfin().start()
        self.pf = MockPodfetch(audio_path=self.audio).start()
        self.b = Backend(self.mock.url, mpv_dir=self.mpv_dir,
                         env={"KINO_OFFLINE_FREE_MIN": "0", "KINO_OFFLINE_EVERY": "1", "KINO_ABS_SYNC": "0.5"}).start()
        sign_in(self.b, self.pf)
        self.root = self.b.tmp / "data" / "kino" / "offline"

    def tearDown(self):
        self.b.request("/music/control", {"cmd": "stop"})
        self.b.stop()
        self.mock.stop()
        self.pf.stop()

    def kept(self):
        try:
            return json.loads((self.root / "index.json").read_text())["pod"]
        except (OSError, ValueError, KeyError):
            return {}

    def status(self):
        return self.b.request("/music/status")[1]

    def test_off_by_default(self):
        s = self.b.request("/settings")[1]
        self.assertEqual((s["podstore"], s["podStore"]["mode"], s["podStore"]["items"]), ("server", "server", 0))
        self.b.request("/pf/podcasts")
        self.assertTrue(self.pf.settings["autoDownload"], "Podfetch's own downloads left alone")
        self.assertFalse((self.root / "podcasts").exists())
        self.assertFalse((self.root / "answers").exists(), "nothing kept for later")

    def test_kept_here_and_played_from_here(self):
        self.pf.heard["e-22222222"] = EPISODE_SECONDS  # heard to the end: not kept
        self.assertEqual(self.b.request("/settings", {"podstore": "device"})[0], 200)
        wait_for(lambda: set(self.kept()) == {"e-11111111", "e-33333333"}, msg=f"the unheard ones kept: {self.kept()}")
        self.assertFalse(self.pf.settings["autoDownload"], "Podfetch downloads no more itself")
        for episode_id, entry in self.kept().items():
            f = self.root / entry["file"]
            self.assertEqual(f.read_bytes(), self.audio.read_bytes(), episode_id)
            self.assertEqual(f.suffix, ".ogg")
        self.assertEqual(self.kept()["e-11111111"]["show"], "Zeitfragen")
        self.assertEqual([c["title"] for c in self.kept()["e-11111111"]["chapters"]], ["Intro", "Main"])
        self.assertFalse(list(self.root.rglob("*.part")))
        s = self.b.request("/settings")[1]
        self.assertEqual((s["podStore"]["mode"], s["podStore"]["items"]), ("device", 2))
        self.assertEqual(s["podStore"]["bytes"], 2 * self.audio.stat().st_size)
        fetched = len(self.pf.streamed)
        self.assertEqual(self.b.request("/pf/play", {"id": "e-11111111"})[0], 200)
        wait_for(lambda: (self.status().get("pos") or 0) > 0.5, msg="playing")
        self.assertEqual(len(self.pf.streamed), fetched, "played from this disk, not fetched again")
        wait_for(lambda: any(e == "e-11111111" and t > 0 for e, t in self.pf.reports), msg="Podfetch still hears where it is")
        self.assertNotIn(PF_API_KEY, self.b.logtext())

    def test_without_podfetch(self):
        self.b.request("/settings", {"podstore": "device"})
        wait_for(lambda: len(self.kept()) == 3, msg=f"kept: {self.kept()}")
        podcasts, page = self.b.request("/pf/podcasts")[1], self.b.request("/pf/podcast/p1")[1]
        self.assertEqual(self.b.request("/pf/cover/p1")[0], 200)
        self.pf.stop()  # the home network away
        try:
            self.assertEqual(self.b.request("/pf/session")[1], {"configured": True, "ready": True, "offline": True})
            self.assertEqual(self.b.request("/pf/podcasts")[1], podcasts, "the podcasts as shown last")
            self.assertEqual(self.b.request("/pf/podcast/p1")[1], page)
            self.assertEqual(self.b.request("/pf/cover/p1")[0], 200, "its picture too")
            self.assertEqual(self.b.request("/pf/recent")[0], 503, "never shown: nothing to show")
            self.assertEqual(self.b.request("/pf/play", {"id": "e-22222222"})[0], 200)
            wait_for(lambda: (self.status().get("pos") or 0) > 1.5, msg="playing from this disk")
            self.assertEqual(self.status()["queue"][0]["title"], "Episode 1: First")
            self.b.request("/music/control", {"cmd": "stop"})
            wait_for(lambda: not self.status().get("active"), msg="stopped")
            heard = json.loads((self.root / "index.json").read_text())["pos"]["pod:e-22222222"]
            self.assertFalse(heard["sent"])
            self.assertGreater(heard["pos"], 1)
            ep = next(e for e in self.b.request("/pf/podcast/p1")[1]["episodes"] if e["id"] == "e-22222222")
            self.assertEqual(ep["pos"], heard["pos"], "the page shows where it was heard to here")
            self.assertEqual(self.b.request("/pf/play", {"id": "e-22222222"})[0], 200)
            wait_for(lambda: (self.status().get("pos") or 0) >= heard["pos"], msg="on from there")
            self.b.request("/music/control", {"cmd": "stop"})
            wait_for(lambda: not self.status().get("active"), msg="stopped")
        finally:
            self.pf.start()  # back
        wait_for(lambda: (self.pf.heard.get("e-22222222") or 0) >= 1, msg=f"told to Podfetch once it answers: {self.pf.reports}")
        wait_for(lambda: json.loads((self.root / "index.json").read_text())["pos"]["pod:e-22222222"]["sent"], msg="sent")
        self.assertNotIn(PF_API_KEY, self.b.logtext())

    def test_back_on_the_server(self):
        self.b.request("/settings", {"podstore": "device"})
        wait_for(lambda: len(self.kept()) == 3, msg=f"kept: {self.kept()}")
        self.b.request("/pf/podcasts")
        self.pf.episodes[0]["status"] = False  # Podfetch's own copy gone meanwhile
        self.assertEqual(self.b.request("/settings", {"podstore": "server"})[0], 200)
        wait_for(lambda: not self.kept(), msg="the files here removed")
        self.assertTrue(self.pf.settings["autoDownload"], "Podfetch downloads again")
        self.assertEqual(self.pf.downloads, ["e-11111111"], "the one Podfetch no longer had, downloaded there again")
        self.assertEqual(list((self.root / "podcasts").rglob("*.*")) if (self.root / "podcasts").exists() else [], [])
        wait_for(lambda: not (self.root / "answers" / "pf").exists(), msg="nothing kept for later any more")

    def test_podfetch_downloads_left_off_by_someone_else(self):
        self.pf.settings["autoDownload"] = False
        self.b.request("/settings", {"podstore": "device"})
        wait_for(lambda: len(self.kept()) == 3, msg="kept")
        self.b.request("/settings", {"podstore": "server"})
        wait_for(lambda: not self.kept(), msg="removed")
        self.assertFalse(self.pf.settings["autoDownload"], "not turned on: Matinee did not turn it off")

    def test_invalid_value(self):
        self.assertEqual(self.b.request("/settings", {"podstore": "elsewhere"})[0], 400)


# The backend loaded in a process of its own with an empty configuration (as display-mode and set-password load it),
# its addresses resolved as the probe says: which may be fetched from a feed, where a redirect may lead, what a broken
# answer becomes, and what is forgotten on signing out.
GUARD_PROBE = r"""
import http.client, json, os, socket, sys, threading, urllib.error, urllib.request
sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
from backend import core, offline, services

out = {"threads": sorted(t.name for t in threading.enumerate() if t is not threading.main_thread())}
ADDRS = {"cdn.example": ["93.184.216.34"], "tailnet.example": ["100.100.100.100"], "cgnat.example": ["100.64.1.2"],
         "mapped.example": ["::ffff:10.0.0.1"], "ula.example": ["fd7a:115c:a1e0::1"], "lan.example": ["192.168.1.2"],
         "mixed.example": ["93.184.216.34", "100.101.102.103"]}
socket.getaddrinfo = lambda host, *a, **k: [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "",
                                             (ip, 0)) for ip in ADDRS.get(host, [])]
out["public"] = {h: services._pf_public_host(h) for h in ADDRS}

def redirect(own, url, auth=True):
    req = urllib.request.Request("http://pf.example:8000/x", headers={"Authorization": "Basic secret"} if auth else {})
    try:
        nxt = services._SafeCoverRedirect(own).redirect_request(req, None, 302, "Found", {}, url)
    except urllib.error.HTTPError:
        return "blocked"
    return "signed in" if nxt.has_header("Authorization") else "followed"

ADDRS["pf.example"] = ["100.90.1.1"]  # Podfetch itself on the tailnet: its own address must keep working
pf = services._origin("http://pf.example:8000")
out["redirects"] = {
    "own": redirect(pf, "http://pf.example:8000/cover.jpg"),
    "own, other port": redirect(pf, "http://pf.example:8096/"),
    "own, to https": redirect(pf, "https://pf.example/cover.jpg"),
    "own, to cdn": redirect(pf, "https://cdn.example/cover.jpg"),
    "feed, to podfetch": redirect(None, "http://pf.example:8000/x", auth=False),
    "feed, to tailnet": redirect(None, "http://tailnet.example/", auth=False),
    "feed, to cdn": redirect(None, "https://cdn.example/a.mp3", auth=False),
}

class Broken:
    def request(self, *a, **k):
        raise http.client.IncompleteRead(b"half")
services.podfetch = Broken()
try:
    services.pfj("/api/v1/podcasts")
except services.PfError as e:
    out["broken"] = str(e)

# a Podfetch away keeps the books from being kept no longer
core.conf.update(podstore="device", bookstore="device")
services.audiobookshelf = object()
def away():
    raise services.PfError("pf_unreachable")
looked = []
offline.keep_pods, offline.keep_books = away, lambda: looked.append("books")
offline.send_unsent = lambda: None
offline.look()
out["books kept"] = looked

# signing out: all kept here gone, the progress not sent yet with it
f = offline.OFFLINE_DIR / "podcasts" / "p1" / "e1.mp3"
f.parent.mkdir(parents=True)
f.write_bytes(b"x")
offline.load()["pod"]["e1"] = {"file": "podcasts/p1/e1.mp3"}
offline.heard("pod", "e1", 10, 100, False, False)
offline.heard("book", "b1", 20, 100, False, False)
offline.remember("pf", "/podcasts", "application/json", b"[]")
out["modes"] = sorted({oct(p.stat().st_mode & 0o777) for p in offline.OFFLINE_DIR.rglob("*.json")})
offline.drop_kept("pod")
d = json.loads(offline.INDEX.read_text())
out["after pod"] = [sorted(d["pod"]), sorted(d["pos"]), f.exists(), (offline.ANSWERS / "pf").exists()]
offline.drop_kept()
out["after all"] = sorted(json.loads(offline.INDEX.read_text())["pos"])
print(json.dumps(out))
"""


class GuardsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.out = cls.probe()

    @staticmethod
    def probe():
        with tempfile.TemporaryDirectory(prefix="kino-guards-") as tmp:
            env = dict(XDG_CONFIG_HOME=f"{tmp}/config", XDG_RUNTIME_DIR=tmp, XDG_CACHE_HOME=f"{tmp}/cache",
                       XDG_DATA_HOME=f"{tmp}/data", KINO_OFFLINE_DIR=f"{tmp}/offline", PATH="/usr/bin:/bin", HOME=tmp)
            server_dir = str(Path(os.environ.get("KINO_SERVER", str(ROOT / "server.py"))).parent)
            r = subprocess.run([sys.executable, "-c", GUARD_PROBE, server_dir], env=env, capture_output=True, text=True,
                               timeout=30)
        if r.returncode:
            raise AssertionError(r.stderr[-2000:])
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_nothing_started_on_loading(self):
        self.assertFalse([t for t in self.out["threads"] if "worker" in t or "reporter" in t],
                         f"display-mode and set-password load the backend too: {self.out['threads']}")

    def test_only_public_addresses_from_a_feed(self):
        self.assertEqual(self.out["public"], {"cdn.example": True, "tailnet.example": False, "cgnat.example": False,
                                              "mapped.example": False, "ula.example": False, "lan.example": False,
                                              "mixed.example": False})

    def test_redirects(self):
        self.assertEqual(self.out["redirects"], {
            "own": "signed in", "own, other port": "blocked", "own, to https": "signed in", "own, to cdn": "followed",
            "feed, to podfetch": "blocked", "feed, to tailnet": "blocked", "feed, to cdn": "followed"})

    def test_broken_answer_is_podfetch_unreachable(self):
        self.assertEqual(self.out.get("broken"), "pf_unreachable")

    def test_podfetch_away_does_not_stop_the_books(self):
        self.assertEqual(self.out["books kept"], ["books"])

    def test_kept_files_private_and_forgotten(self):
        self.assertEqual(self.out["modes"], ["0o600"])
        self.assertEqual(self.out["after pod"], [[], ["book:b1"], False, False])
        self.assertEqual(self.out["after all"], [])


if __name__ == "__main__":
    unittest.main()
