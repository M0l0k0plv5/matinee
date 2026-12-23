"""Navidrome, Audiobookshelf and Podfetch: their clients, and adding them from the settings."""
import base64
import contextlib
import hashlib
import http.client
import ipaddress
import json
import os
import queue
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from . import core
from .core import conf, CONF_DIR, state, VERSION, write_private
from .jellyfin_api import conf_changing, log_net, Pool, setup_jellyfin
from .library import hide, load_hidden


# "navidrome": {"server":…, "username":…} in config.json. Navidrome speaks the Subsonic API, which signs
# every request with md5(password + salt): set-password --navidrome keeps only that token and its salt,
# in their own file (the backend and set-password would otherwise overwrite each other's state.json).
NAVIDROME_FILE = CONF_DIR / "navidrome.json"
ND = conf.get("navidrome") or {}
ND_SERVER = (ND.get("server") or "").rstrip("/")
navidrome = Pool(ND_SERVER) if ND_SERVER else None
SUBSONIC = "1.16.1"
# A server configure_service tries before Matinee uses it: (its Pool, its settings), for that thread's requests only.
# The rest of Matinee stays with the server there is until the new one has taken the sign-in: none of its requests
# carries the sign-in kept for the old server to the new one
trial = threading.local()
# what the UI may ask Navidrome for: reading only
ND_METHODS = {"ping", "getAlbumList2", "getAlbum", "getArtists", "getArtist", "getPlaylists", "getPlaylist",
              "search3", "getRandomSongs", "getCoverArt", "getTopSongs", "getLyricsBySongId", "getStarred2",
              "getInternetRadioStations"}
# changes that made twice are another change (Subsonic has them as GET, which a broken connection would repeat)
ND_ONCE = {"createPlaylist", "updatePlaylist", "deletePlaylist"}
nd_creds = {}


class NavidromeError(Exception):
    """The message is an error code the UI translates: nd_login_required, nd_auth_rejected, nd_unreachable."""
    added = 0  # songs a playlist had taken before it failed (nd_playlist_add)



def read_within(resp, seconds):
    """All of an answer, but not for longer than this: urlopen's timeout counts each read, so one that trickles in
    (a large list, some MB) could otherwise take minutes. A TimeoutError (an OSError) when it takes longer."""
    end = time.monotonic() + seconds
    chunks = []
    while chunk := resp.read(65536):
        chunks.append(chunk)
        if time.monotonic() > end:
            raise TimeoutError(f"the answer took longer than {seconds:g} s")
    return b"".join(chunks)

def nd_load_creds():
    """The token set-password --navidrome stored; read again each time it is missing or rejected."""
    try:
        nd_creds.update(json.loads(NAVIDROME_FILE.read_text()))
    except (OSError, ValueError):
        pass
    return nd_creds.get("token") and nd_creds.get("salt")


def nd_query(params, creds=None):
    if not creds and not nd_creds.get("token") and not nd_load_creds():  # nothing asked of Navidrome since the start
        raise NavidromeError("nd_login_required")
    c = creds or nd_creds
    settings = getattr(trial, "settings", None) or ND
    # the sign-in last: no parameter from the UI can stand in for it
    return urllib.parse.urlencode({**params, "u": settings.get("username", ""), "t": c["token"], "s": c["salt"], "v": SUBSONIC,
                                   "c": "Matinee", "f": "json"}, doseq=True)


def nd_request(method, params, creds=None):
    """A Subsonic request: (status, content type, body), signed in."""
    pool = getattr(trial, "pool", None) or navidrome
    if not pool:
        raise NavidromeError("nd_not_configured")
    if not creds and not nd_creds.get("token") and not nd_load_creds():
        raise NavidromeError("nd_login_required")
    try:
        r = pool.request(f"/rest/{method}?{nd_query(params, creds)}", once=method in ND_ONCE)
    except (OSError, http.client.HTTPException) as e:  # also an answer broken off (IncompleteRead), no OSError
        raise NavidromeError("nd_unreachable") from e
    return r.status, r.headers.get("Content-Type", "application/json"), r.body


def nd(method, creds=None, **params):
    """A Subsonic call: its "subsonic-response". A rejected token is read again from the file once,
    set-password --navidrome may have signed in anew."""
    for attempt in range(2):
        status, _, body = nd_request(method, params, creds)
        try:
            r = json.loads(body)["subsonic-response"]
        except (ValueError, KeyError):
            raise NavidromeError("nd_unreachable") from None
        if r.get("status") == "ok":
            return r
        code = (r.get("error") or {}).get("code")
        if code in (40, 41, 44) and not creds and attempt == 0 and nd_load_creds():
            continue
        raise NavidromeError("nd_auth_rejected" if code in (40, 41, 44) else "nd_unreachable")


def nd_stream_url(song_id):
    """The address mpv plays a song from. It carries the token: mpv only ever gets it over IPC."""
    return f"{ND_SERVER}/rest/stream?{nd_query({'id': song_id})}"


def nd_station(station_id):
    """An internet radio station from Navidrome, as a queue entry; its address comes from Navidrome only."""
    r = nd("getInternetRadioStations").get("internetRadioStations", {})
    st = next((x for x in r.get("internetRadioStation", []) if x.get("id") == station_id), None)
    if not st or urllib.parse.urlsplit(st.get("streamUrl", "")).scheme not in ("http", "https"):
        raise ValueError("no such station")
    return {"id": st["id"], "title": st["name"], "radio": True, "url": st["streamUrl"]}


PLAYLIST_STEP = 100  # songs a request adds: they go in its address


def nd_playlists():
    """The playlists one can change: one's own, but for those Navidrome fills by rules."""
    me = str(ND.get("username", "")).casefold()
    return [{"id": p["id"], "name": p.get("name", "")} for p in nd("getPlaylists").get("playlists", {}).get("playlist") or []
            if str(p.get("owner") or me).casefold() == me and not p.get("readonly")]


def nd_playlist_add(songs, playlist_id=None, name=None):
    """Songs (their ids) at the end of a playlist, or in a new one of this name. The NavidromeError of one that fails
    on the way says how many the playlist there has taken (added): the rest alone is sent again."""
    if playlist_id is None:
        playlist_id = nd("createPlaylist", name=name, songId=songs[:PLAYLIST_STEP])["playlist"]["id"]
        try:
            return nd_playlist_add(songs[PLAYLIST_STEP:], playlist_id)
        except NavidromeError:  # not half a playlist: it is said to have failed, and made again
            try:
                nd("deletePlaylist", id=playlist_id)
            except NavidromeError as e:  # it stays, half filled; what is told is why it failed, not this
                log_net(f"Playlist left half filled: {e}", e)
            raise
    for i in range(0, len(songs), PLAYLIST_STEP):
        try:
            nd("updatePlaylist", playlistId=playlist_id, songIdToAdd=songs[i:i + PLAYLIST_STEP])
        except NavidromeError as e:
            e.added = i
            raise


def nd_playlist_remove(playlist_id, index, song_id):
    """A song off a playlist, by its place there: only if it still stands there (changed elsewhere meanwhile, another
    would go). Whether it did."""
    songs = nd("getPlaylist", id=playlist_id)["playlist"].get("entry") or []
    if index >= len(songs) or songs[index]["id"] != song_id:
        return False
    nd("updatePlaylist", playlistId=playlist_id, songIndexToRemove=index)
    return True


def nd_try(password):
    """Try a password with Navidrome: md5(password + salt) and the salt to keep, never the password."""
    salt = os.urandom(8).hex()
    creds = {"salt": salt, "token": hashlib.md5((password + salt).encode()).hexdigest()}
    nd("ping", creds=creds)
    return creds


def nd_authenticate(password):
    """Sign in to Navidrome (set-password --navidrome): keep md5(password + salt) and the salt, never the password."""
    creds = nd_try(password)
    write_private(NAVIDROME_FILE, json.dumps(creds))
    nd_creds.update(creds)


def nd_session():
    """For the UI: is there a Navidrome, and is Matinee signed in to it?"""
    if not navidrome:
        return {"configured": False}
    try:
        nd("ping")
        return {"configured": True, "ready": True}
    except NavidromeError as e:
        return {"configured": True, "ready": False, "error": str(e)}


ABS_FILE = CONF_DIR / "audiobookshelf.json"
ABS = conf.get("audiobookshelf") or {}
ABS_SERVER = (ABS.get("server") or "").rstrip("/")
audiobookshelf = Pool(ABS_SERVER) if ABS_SERVER else None
# what the UI may read from Audiobookshelf: the libraries, their books, a book, its cover, what is begun, a search
ABS_PATHS = re.compile(r"/api/(libraries|libraries/[\w-]+/(items|search)|items/[\w-]+(/cover)?|me/items-in-progress|authors/[\w-]+)", re.ASCII)
BOOK_SPEEDS = (0.8, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0)
ABS_SYNC = float(os.environ.get("KINO_ABS_SYNC", "15"))  # seconds between two reports of where a book is
# The sign-in as audiobookshelf.json keeps it: {"token"} for an API key (or the token without an end that servers
# before 2.26 gave), {"token", "refresh"} for a user name and password: the token lasts an hour, and the refresh token
# gets the next one, and with it the next refresh token (see abs_renew)
abs_creds = {}
abs_renew_lock = threading.Lock()  # one renewal at a time: each uses the refresh token up
abs_refused = None  # the refresh token Audiobookshelf has refused: not asked about again with every request
ABS_KEEP = 24 * 3600  # seconds after which an unused sign-in is renewed: the refresh token ends after 30 days


class AbsError(Exception):
    """The message is an error code the UI translates: abs_login_required, abs_auth_rejected, abs_unreachable."""


def abs_stored():
    """What audiobookshelf.json holds, {} for none."""
    try:
        kept = json.loads(ABS_FILE.read_text())
    except (OSError, ValueError):
        return {}
    return kept if isinstance(kept, dict) and kept.get("token") else {}


def abs_use(creds):
    global abs_creds
    abs_creds = dict(creds)  # all at once: a request beside it never finds it empty in between


def abs_tokens(body):
    """The sign-in in Audiobookshelf's answer to /login and /auth/refresh: what to keep of it."""
    try:
        user = json.loads(body)["user"]
        access, refresh, old = user.get("accessToken"), user.get("refreshToken"), user.get("token")
    except (ValueError, KeyError, TypeError, AttributeError):  # no answer of Audiobookshelf's
        raise AbsError("abs_unreachable") from None
    if access and refresh and isinstance(access, str) and isinstance(refresh, str):
        return {"token": access, "refresh": refresh}
    if old and isinstance(old, str):  # before 2.26: one token, without an end
        return {"token": old}
    raise AbsError("abs_unreachable")


def abs_login(user, password):
    """Sign in to Audiobookshelf with a user name and password: the tokens to keep, never the password."""
    pool = getattr(trial, "pool", None) or audiobookshelf
    try:
        r = pool.request("/login", "POST", json.dumps({"username": user, "password": password}).encode(),
                         {"Content-Type": "application/json", "x-return-tokens": "true"})
    except (OSError, http.client.HTTPException) as e:
        raise AbsError("abs_unreachable") from e
    if r.status in (401, 403):
        raise AbsError("abs_auth_rejected")
    if r.status >= 400:
        raise AbsError("abs_unreachable")
    return abs_tokens(r.body)


def abs_renew(rejected):
    """Another token in place of the one Audiobookshelf no longer takes: one another thread, or set-password, has got
    meanwhile, else a new one for the refresh token. Whether there is one to try again with."""
    global abs_refused
    with abs_renew_lock:
        if abs_creds.get("token") != rejected:
            return True
        pool, stored = audiobookshelf, abs_stored()
        # "unsaved": the last renewal could not be written (disk full), so the file, still as it was then, is behind
        kept = abs_creds if "unsaved" in abs_creds and abs_creds["unsaved"] == stored else stored
        if kept.get("token") != rejected:  # a new one there, or none any more (abs_login_required)
            abs_use(kept)
            return True
        if not kept.get("refresh") or not pool or kept["refresh"] == abs_refused:
            return False
        try:
            r = pool.request("/auth/refresh", "POST", b"", {"x-refresh-token": kept["refresh"]})
        except (OSError, http.client.HTTPException) as e:
            raise AbsError("abs_unreachable") from e
        if r.status in (400, 401, 403, 404):  # ended, or the server does not know it: a new sign-in is needed
            abs_refused = kept["refresh"]
            return False
        if r.status >= 400:
            raise AbsError("abs_unreachable")
        new = abs_tokens(r.body)
        with configure_lock:
            if audiobookshelf is not pool or abs_stored() != stored:  # another sign-in meanwhile: that one counts
                abs_use(abs_stored())
                return True
            try:
                write_private(ABS_FILE, json.dumps(new))
            except OSError as e:
                print(f"Audiobookshelf's sign-in not saved: {e}", file=sys.stderr)
                new["unsaved"] = stored
            abs_use(new)
        return True


def abs_keep():
    """Renew a sign-in not used for a day, so that it does not end while nobody listens to books; write one that could
    not be written before."""
    try:
        with abs_renew_lock, configure_lock:
            kept = abs_stored()
            if "unsaved" in abs_creds and abs_creds["unsaved"] == kept:
                new = {k: v for k, v in abs_creds.items() if k != "unsaved"}
                write_private(ABS_FILE, json.dumps(new))
                abs_use(new)
                return
            if not audiobookshelf or not kept.get("refresh") or abs(time.time() - ABS_FILE.stat().st_mtime) <= ABS_KEEP:
                return
            abs_use(kept)
        abs_renew(kept["token"])
    except (AbsError, OSError) as e:
        print(f"Audiobookshelf's sign-in not renewed: {e}", file=sys.stderr)


def abs_sign_out(server_url, creds):
    """End a sign-in on Audiobookshelf; never mind if the server is not there. An API key stays: it is the user's."""
    if server_url and creds.get("refresh"):
        try:
            Pool(server_url, timeout=5).request("/logout", "POST", b"", {"x-refresh-token": creds["refresh"]})
        except (OSError, http.client.HTTPException):
            pass


def abs_request(path, method="GET", body=None, token=None):
    """A request to Audiobookshelf with the token in its header: (status, content type, body). One it no longer takes
    is renewed (abs_renew)."""
    pool = getattr(trial, "pool", None) or audiobookshelf
    if not pool:
        raise AbsError("abs_not_configured")
    for attempt in range(3):  # the one set-password has stored meanwhile may have ended as well
        key = token or abs_creds.get("token")
        if not key:
            abs_use(abs_stored())
            key = abs_creds.get("token")
        if not key:
            raise AbsError("abs_login_required")
        headers = {"Authorization": f"Bearer {key}"}
        data = None
        if body is not None:
            data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
        try:
            r = pool.request(path, method, data, headers)
        except (OSError, http.client.HTTPException) as e:  # also an answer broken off (IncompleteRead), no OSError
            raise AbsError("abs_unreachable") from e
        if r.status == 401 and not token and attempt < 2 and abs_renew(key):
            continue
        if r.status == 401:
            raise AbsError("abs_auth_rejected")
        return r.status, r.headers.get("Content-Type", "application/json"), r.body


def absj(path, method="GET", body=None, token=None):
    """An Audiobookshelf call: its JSON (some answer a plain "OK", that is {})."""
    status, _, data = abs_request(path, method, body, token)
    if status == 404:
        raise LookupError(path)
    if status >= 400:
        raise AbsError("abs_unreachable")
    try:
        return json.loads(data) if data.strip()[:1] in (b"{", b"[") else {}
    except ValueError:
        raise AbsError("abs_unreachable") from None


def abs_try(user, secret):
    """Try a user name and password, or without a user name an API key (Audiobookshelf: Settings → Users → API keys):
    what to keep of it."""
    creds = abs_login(user, secret) if user else {"token": secret}
    absj("/api/libraries", token=creds["token"])
    return creds


def abs_authenticate(secret):
    """Sign in to Audiobookshelf (set-password --audiobookshelf): the password of the user name in config.json, or an
    API key if there is none."""
    creds = abs_try(ABS.get("username"), secret)
    write_private(ABS_FILE, json.dumps(creds))
    abs_use(creds)


def abs_bookmarks(item_id):
    """A book's bookmarks, in its order: [{"time", "title"}]. They are Audiobookshelf's own, so its app has them too."""
    marks = [{"time": b["time"], "title": str(b.get("title") or "")} for b in absj("/api/me").get("bookmarks") or []
             if b.get("libraryItemId") == item_id and isinstance(b.get("time"), (int, float))]
    return sorted(marks, key=lambda b: b["time"])


def abs_bookmark(item_id, at, title, on):
    """Set a bookmark in a book at a second of it, or take it away."""
    if on:
        absj(f"/api/me/item/{item_id}/bookmark", "POST", {"time": at, "title": title})
    else:
        absj(f"/api/me/item/{item_id}/bookmark/{at}", "DELETE")


def abs_session():
    """For the UI: is there an Audiobookshelf, and does it take Matinee's token?"""
    if not audiobookshelf:
        return {"configured": False}
    try:
        absj("/api/libraries")
        return {"configured": True, "ready": True}
    except AbsError as e:
        return {"configured": True, "ready": False, "error": str(e)}


# Podcasts from Podfetch, by its own API (/api/v1): signed in with a user name and password where Podfetch was set up
# with them (its basic auth), or with nothing where it asks for none. Its OpenID Connect sign-in is not supported.
PF_FILE = CONF_DIR / "podfetch.json"
PF = conf.get("podfetch") or {}
PF_SERVER = (PF.get("server") or "").rstrip("/")
podfetch = Pool(PF_SERVER) if PF_SERVER else None
pf_creds = {}
pf_covers = {}  # podcast id → the address of its picture, as Podfetch listed it last
PF_DONE = 15    # seconds: an episode heard to this close to its end (at most a 20th of it) has been heard
PF_ID = re.compile(r"[\w-]{1,100}", re.ASCII)  # an episode's id (Podfetch gives each a uuid of its own): never a path


class PfError(Exception):
    """The message is an error code the UI translates: pf_not_configured, pf_login_required, pf_auth_rejected,
    pf_unreachable."""


def pf_auth_header(user, password):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()} if user else {}


def pf_password():
    """The password kept for Podfetch (in its own file, read again after it was rejected)."""
    if "password" not in pf_creds:
        try:
            pf_creds.update(json.loads(PF_FILE.read_text()))
        except (OSError, ValueError):
            pass
    return pf_creds.get("password", "")


def pf_request(path, method="GET", body=None, auth=None):
    """A request to Podfetch: (status, content type, body). auth: (user name, password) to try instead of the
    ones kept (the password read again once when Podfetch rejects it)."""
    pool = getattr(trial, "pool", None) or podfetch
    if not pool:
        raise PfError("pf_not_configured")
    for attempt in range(2):
        user, password = auth if auth is not None else (PF.get("username"), pf_password())
        headers = {"Accept": "application/json", **pf_auth_header(user, password)}
        data = None
        if body is not None:
            data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
        try:
            r = pool.request(path, method, data, headers)
        except (OSError, http.client.HTTPException) as e:  # also an answer broken off (IncompleteRead), no OSError
            raise PfError("pf_unreachable") from e
        if r.status in (401, 403):
            if auth is None and attempt == 0:
                pf_creds.clear()
                continue
            raise PfError("pf_auth_rejected" if user else "pf_login_required")
        return r.status, r.headers.get("Content-Type", "application/json"), r.body


def pfj(path, method="GET", body=None, auth=None):
    """A Podfetch call: its JSON (an answer without a body is {})."""
    status, _, data = pf_request(path, method, body, auth)
    if status == 404:
        raise LookupError(path)
    if status >= 400:
        raise PfError("pf_unreachable")
    try:
        return json.loads(data) if data.strip() else {}
    except ValueError:
        raise PfError("pf_unreachable") from None


def pf_session():
    """For the UI: is there a Podfetch, and does it let Matinee in?"""
    if not podfetch:
        return {"configured": False}
    try:
        pfj("/api/v1/podcasts")
        return {"configured": True, "ready": True}
    except PfError as e:
        return {"configured": True, "ready": False, "error": str(e)}
    except LookupError:
        return {"configured": True, "ready": False, "error": "pf_unreachable"}


def pf_url(url):
    """An address Podfetch gave: its own files at the address Matinee knows it by (Podfetch builds them from the
    request, as http:// behind a proxy that does not say otherwise), anything else as it is."""
    if not url:
        return ""
    u, base = urllib.parse.urlsplit(url), urllib.parse.urlsplit(PF_SERVER)
    if not u.scheme:
        return f"{PF_SERVER}/{url.lstrip('/')}"
    if u.hostname == base.hostname:
        return urllib.parse.urlunsplit((base.scheme, base.netloc, u.path, u.query, ""))
    return url


def pf_podcast(p):
    """A podcast for the UI; its picture's address stays here (it may carry Podfetch's API key)."""
    pid = str(p.get("id", ""))
    pf_covers[pid] = p.get("image_url") or p.get("original_image_url") or ""
    return {"id": pid, "name": p.get("name") or "", "author": p.get("author") or "",
            "about": p.get("summary") or "", "cover": bool(pf_covers[pid]), "categories": pf_categories(p)}


def pf_categories(p):
    """A podcast's categories, as its feed gives them (Podfetch keeps the feed's iTunes categories, comma-separated,
    as its keywords), each once."""
    seen = []
    for c in str(p.get("keywords") or "").split(","):
        c = " ".join(c.split())[:60]
        if c and c.casefold() not in (x.casefold() for x in seen):
            seen.append(c)
    return seen[:10]


def pf_episode(e, h=None, podcast=None):
    """An episode for the UI: how long it is, where it was left (pos) and whether it has been heard to the end."""
    total = e.get("total_time") or (h or {}).get("total") or 0
    pos = (h or {}).get("position") or 0
    try:  # when it was heard last (Podfetch's time is UTC), for Up Next
        at = int(datetime.fromisoformat(str((h or {}).get("timestamp"))[:19] + "+00:00").timestamp())
    except ValueError:
        at = 0
    return {"at": at, "id": e.get("episode_id") or "", "podcast": str(e.get("podcast_id") or ""), "title": e.get("name") or "",
            "date": (e.get("date_of_recording") or "")[:10], "duration": total, "pos": pos,
            "finished": bool(total and pos >= total - min(PF_DONE, total * 0.05)), "about": e.get("description") or "",
            **({"show": podcast.get("name") or ""} if podcast else {})}


def pf_podcasts():
    return sorted((pf_podcast(p) for p in pfj("/api/v1/podcasts")), key=lambda p: p["name"].casefold())


def pf_podcast_page(pid):
    """A podcast and its episodes, the newest first (as many as Podfetch gives at once)."""
    podcast = pf_podcast(pfj(f"/api/v1/podcasts/{pid}"))
    episodes = [pf_episode(x.get("podcastEpisode") or {}, x.get("podcastHistoryItem"))
                for x in pfj(f"/api/v1/podcasts/{pid}/episodes")]
    return {"podcast": podcast, "episodes": [e for e in episodes if e["id"]]}


def pf_recent():
    """What is begun (the latest first; not those taken off its row, see library.forget), the podcasts heard (the last
    one first) and the newest episodes of all podcasts, each with its podcast's name."""
    begun, heard, hidden = [], [], set(load_hidden()["episodes"])
    for x in pfj("/api/v1/podcasts/episode/lastwatched"):
        p = pf_podcast(x.get("podcast") or {})
        e = pf_episode(x.get("podcastEpisode") or {}, x.get("episode"), p)
        if e["id"] and e["pos"] > 0 and not e["finished"] and e["id"] not in hidden:
            begun.append(e)
        if p["id"] and p["id"] not in heard:
            heard.append(p["id"])
    try:
        timeline = pfj("/api/v1/podcasts/timeline?favoredOnly=false&notListened=false&favoredEpisodes=false")
    except (PfError, LookupError):
        timeline = {}
    latest = []
    for x in timeline.get("data") or []:
        p = pf_podcast(x.get("podcast") or {})
        e = pf_episode(x.get("podcast_episode") or {}, x.get("history"), p)
        if e["id"]:
            latest.append(e)
    return {"begun": begun, "heard": heard, "latest": latest}


PF_IMAGE_TYPES = ("image/jpeg", "image/png", "image/webp", "image/gif", "image/avif")


def _pf_public_host(host):
    """True when host resolves only to public addresses (blocks SSRF from external RSS cover URLs). Public means
    is_global: is_private leaves out Tailscale's 100.64.0.0/10 (shared address space) and its 100.100.100.100; an
    IPv6 address carrying an IPv4 one (::ffff:a.b.c.d) is judged by that."""
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for _, _, _, _, sa in infos:
        try:
            ip = ipaddress.ip_address(sa[0])
        except ValueError:
            return False
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global or ip.is_multicast:
            return False
    return bool(infos)


def _origin(url):
    """(scheme, host, port) of an address, the port filled in where it goes without saying."""
    u = urllib.parse.urlsplit(url or "")
    try:
        port = u.port or {"http": 80, "https": 443}.get(u.scheme)
    except ValueError:  # not a number, or above 65535
        port = None
    return u.scheme, (u.hostname or "").lower(), port


def _same_server(url, own):
    """Whether url is on the server own (an _origin, or None for none) names: the very same scheme, host and port,
    or the same host turned to https (a proxy in front of it may send http:// there). Not another port of that host
    (Jellyfin on 8096, say), nor https turned to http."""
    if not own or not own[1]:
        return False
    o = _origin(url)
    return o == own or (o[1] == own[1] and o[0] == "https" and o[2] == 443)


class _SafeCoverRedirect(urllib.request.HTTPRedirectHandler):
    """Redirects only to public addresses, or to the server own names (an _origin; None for an address from a feed,
    which may never lead to the server's own network); its sign-in (Authorization) only ever goes to that server."""

    def __init__(self, own):
        self.own = own

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        u = urllib.parse.urlsplit(newurl)
        own = _same_server(newurl, self.own)
        if u.scheme not in ("http", "https"):
            raise urllib.error.HTTPError(newurl, code, "blocked redirect", headers, fp)
        if not own and not _pf_public_host(u.hostname):
            raise urllib.error.HTTPError(newurl, code, "blocked redirect", headers, fp)
        nxt = super().redirect_request(req, fp, code, msg, headers, newurl)
        if nxt and not own:
            nxt.remove_header("Authorization")
        return nxt


def pf_cover(pid):
    """A podcast's picture: (content type, bytes), from Podfetch (signed in) or from where its feed has it."""
    url = pf_covers.get(pid)
    if url is None:
        url = pf_covers.get(pf_podcast(pfj(f"/api/v1/podcasts/{pid}"))["id"], "")
    url = pf_url(url)
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise LookupError(pid)
    own = _origin(url) == _origin(PF_SERVER)  # Podfetch's own (pf_url gave it Podfetch's address)
    if not own and not _pf_public_host(u.hostname):
        raise LookupError(pid)
    headers = {"User-Agent": "Matinee", **(pf_auth_header(PF.get("username"), pf_password()) if own else {})}
    opener = urllib.request.build_opener(_SafeCoverRedirect(_origin(PF_SERVER) if own else None))
    with opener.open(urllib.request.Request(url, headers=headers), timeout=15) as r:
        ctype = (r.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        data = r.read(10_000_001)
    if ctype not in PF_IMAGE_TYPES or len(data) > 10_000_000:
        raise LookupError(pid)
    return ctype, data


def pf_play(episode_id, at=None):
    """An episode as an entry of the music player's queue, played like a book (faster or slower, 30 s back and on,
    the sleep timer), from where it was left or at "at". Its address may carry Podfetch's API key: mpv only ever
    gets it over IPC."""
    try:
        x = pfj(f"/api/v1/episodes/{urllib.parse.quote(episode_id, safe='')}")
    except PfError as err:
        if str(err) != "pf_unreachable":
            raise
        return offline.pod_entry(episode_id, at)  # Podfetch away: kept here, it plays all the same
    e = x.get("podcastEpisode") or {}
    url = pf_url(e.get("local_url") or e.get("url"))
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        raise LookupError(episode_id)
    here = offline.pod_file(str(e.get("episode_id") or episode_id))  # kept on this computer's disk
    if here:
        url = str(here)
    else:
        offline.want("pod", str(e.get("episode_id") or episode_id))  # streamed now, kept here for the next time
    try:
        podcast = pf_podcast(pfj(f"/api/v1/podcasts/{urllib.parse.quote(str(e.get('podcast_id')), safe='')}"))
    except (PfError, LookupError):
        podcast = {"id": str(e.get("podcast_id") or ""), "name": ""}
    ep = pf_episode(e, x.get("podcastHistoryItem"))
    try:
        chapters = pfj(f"/api/v1/podcasts/episodes/{urllib.parse.quote(str(e.get('id')), safe='')}/chapters")
    except (PfError, LookupError):
        chapters = []
    duration = float(ep["duration"] or 0)
    start = float(ep["pos"]) if at is None else float(at)
    if ep["finished"] and at is None:  # heard to the end: from the start again
        start = 0
    hide("episodes", ep["id"], on=False)  # played again: back in "Continue Listening"
    return {"id": ep["id"], "book": True, "podcast": podcast["id"], "url": url, "start": start,
            "title": ep["title"], "artist": podcast["name"], "duration": duration or None,
            "chapters": [{"start": c.get("startTime", 0), "end": c.get("endTime", 0), "title": c.get("title") or ""}
                         for c in chapters if isinstance(c, dict)]}


def _followed():
    """The podcasts followed in Podfetch: their feed (as compared) → their id there."""
    return {str(p.get("rssfeed") or "").rstrip("/").lower(): str(p.get("id") or "") for p in pfj("/api/v1/podcasts")}


def _directory(results, followed):
    """Podcasts of the podcast directory (iTunes' answers) for the UI: [{"id" (the directory's), "name", "author", "art",
    "genre", "episodes", "following", "pf" (its id in Podfetch, when followed)}]."""
    out = []
    for r in results:
        pid = r.get("collectionId") or r.get("trackId") if isinstance(r, dict) else None
        if not isinstance(pid, int) or not r.get("feedUrl"):
            continue  # nothing Podfetch could add
        art = r.get("artworkUrl600") or r.get("artworkUrl100") or ""
        own = followed.get(str(r["feedUrl"]).rstrip("/").lower())
        out.append({"id": pid, "name": r.get("collectionName") or r.get("trackName") or "", "author": r.get("artistName") or "",
                    "art": art if art.startswith("https://") else "", "genre": r.get("primaryGenreName") or "",
                    "episodes": r.get("trackCount") or 0, "following": own is not None, **({"pf": own} if own else {})})
    return out


def pf_find(term):
    """Podcasts to follow, from the podcast directory through Podfetch's search, the ones already followed marked (by
    their feed)."""
    if term in (".", ".."):  # quote leaves dots as they are: a part of the path that would go elsewhere
        return []
    found = pfj(f"/api/v1/podcasts/0/{urllib.parse.quote(term, safe='')}/search")
    return _directory((found.get("results") or []) if isinstance(found, dict) else [], _followed())[:30]


# The most popular podcasts of a country, to look through without a search term: Apple's charts (its podcast
# directory is the one Podfetch adds from), each asked for in full at the directory by its id, for its feed
CHARTS = os.environ.get("KINO_CHARTS", "https://rss.marketingtools.apple.com")  # the tests use their own
LOOKUP = os.environ.get("KINO_LOOKUP", "https://itunes.apple.com")
CHART_COUNTRIES = {"de", "us", "fr", "es", "nl"}
CHART_KEEP = 6 * 3600  # they change once a day or so
charts = {}  # country → (when asked, the directory's answers in the charts' order)


def pf_charts(country):
    """The charts of a country (CHART_COUNTRIES), as pf_find's podcasts. PfError("charts_unreachable") without Apple."""
    if country not in CHART_COUNTRIES:
        raise ValueError(country)
    kept = charts.get(country)
    if not kept or time.time() - kept[0] > CHART_KEEP:
        try:
            req = urllib.request.Request(f"{CHARTS}/api/v2/{country}/podcasts/top/100/podcasts.json", headers={"User-Agent": "Matinee"})
            with urllib.request.urlopen(req, timeout=10) as r:
                ids = [str(x.get("id")) for x in json.loads(read_within(r, 15))["feed"]["results"] if str(x.get("id", "")).isdigit()]
            req = urllib.request.Request(f"{LOOKUP}/lookup?id={','.join(ids)}&entity=podcast&country={country}",
                                         headers={"User-Agent": "Matinee"})
            with urllib.request.urlopen(req, timeout=10) as r:
                found = {x.get("collectionId"): x for x in json.loads(read_within(r, 15)).get("results") or [] if isinstance(x, dict)}
        except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException) as e:
            log_net(f"Podcast charts ({country}): {e}", e)
            if kept:  # the ones from before, rather than nothing
                return _directory(kept[1], _followed())
            raise PfError("charts_unreachable") from None
        kept = charts[country] = (time.time(), [found[int(i)] for i in ids if int(i) in found])
    return _directory(kept[1], _followed())


def pf_follow(directory_id):
    """Follow a podcast from the podcast directory: Podfetch adds it (and fetches its episodes). Its id in Podfetch."""
    added = pfj("/api/v1/podcasts/itunes", "POST", {"trackId": int(directory_id), "userId": 0})
    offline.changed()
    return str((added or {}).get("id") or "")


def pf_unfollow(pid, files):
    """Unfollow a podcast: Podfetch drops it with its episodes and where they were heard, and with files=True also the
    episodes it downloaded."""
    pfj(f"/api/v1/podcasts/{pid}", "DELETE", {"delete_files": bool(files)})
    pf_covers.pop(pid, None)
    offline.changed()


def pf_heard(episode_id, seconds):
    """Tell Podfetch where an episode is (seconds; its whole length: heard to the end)."""
    pfj("/api/v1/podcasts/episode", "POST", {"podcastEpisodeId": episode_id, "time": int(seconds)})


# Adding Navidrome, Audiobookshelf or Podfetch from the settings, while Matinee runs: the server (and user name) go into
# config.json, the sign-in into its own file as with set-password; nothing is kept unless the sign-in works.
SERVICE_FILES = {"navidrome": NAVIDROME_FILE, "audiobookshelf": ABS_FILE, "podfetch": PF_FILE}


SERVER_HOST = re.compile(r"[A-Za-z0-9.-]+|[0-9A-Fa-f:.]+")  # a name or IPv4 address, or an IPv6 one (its brackets off)


def service_url(value):
    """A server's address as typed: https:// when no scheme is given, no slash at the end. Words with spaces, a host of
    other marks or a port that is none are no address (said at once, not as a server that does not answer)."""
    url = str(value or "").strip().rstrip("/")
    if url and "://" not in url:
        url = "https://" + url
    try:
        u = urllib.parse.urlsplit(url)
        port_ok = u.port is None or u.port > 0
    except ValueError:  # not a number, or above 65535; a bracket not closed ("http://[::1")
        raise ValueError("service_bad_server") from None
    if (u.scheme not in ("http", "https") or not u.hostname or len(url) > 300 or u.query or u.fragment
            or u.username is not None or any(c.isspace() for c in url) or not SERVER_HOST.fullmatch(u.hostname) or not port_ok):
        raise ValueError("service_bad_server")
    return url


def use_service(name, settings):
    """Point Matinee at a Navidrome, Audiobookshelf or Podfetch (settings None: at none)."""
    global ND, ND_SERVER, navidrome, ABS, ABS_SERVER, audiobookshelf, PF, PF_SERVER, podfetch
    if name == "podfetch":
        PF = settings or {}
        PF_SERVER = (PF.get("server") or "").rstrip("/")
        podfetch = Pool(PF_SERVER) if PF_SERVER else None
        pf_creds.clear()
        pf_covers.clear()
    elif name == "navidrome":
        ND = settings or {}
        ND_SERVER = (ND.get("server") or "").rstrip("/")
        navidrome = Pool(ND_SERVER) if ND_SERVER else None
        nd_creds.clear()
    else:
        ABS = settings or {}
        ABS_SERVER = (ABS.get("server") or "").rstrip("/")
        audiobookshelf = Pool(ABS_SERVER) if ABS_SERVER else None
        abs_use({})


configure_lock = threading.Lock()  # a service's settings, its file and the client in use change together


@contextlib.contextmanager
def trying(server_url, settings):
    """This thread's requests go to a server being set up (see trial)."""
    trial.pool, trial.settings = Pool(server_url), settings
    try:
        yield
    finally:
        trial.pool = trial.settings = None


def take_service(name, settings, secret_file, kept):
    """A service that has taken the sign-in: its file, the client and config.json, all at once."""
    with configure_lock:
        # both files or neither: the sign-in for one server is never kept beside the other's address
        with conf_changing({secret_file: None if kept is None else json.dumps(kept)}) as c:
            c[name] = settings
        use_service(name, settings)  # in use once kept: a disk full (507) leaves the one there was
        conf[name] = settings


def configure_service(body):
    """{"service": "navidrome", "server", "username", "password"}, {"service": "audiobookshelf", "server",
    "username", "password"} (an API key as "key", or as the password without a user name), {"service": "podfetch",
    "server", "username", "password"} (both left empty for a Podfetch without sign-in),
    or {"service": …, "remove": true}. Raises ValueError with an error code the UI translates."""
    name = body.get("service") if isinstance(body, dict) else None
    if name not in SERVICE_FILES:
        raise ValueError("service_unknown")
    if body.get("remove"):
        if name == "audiobookshelf":
            abs_sign_out(ABS_SERVER, abs_stored())
        with configure_lock:
            with conf_changing() as c:
                c.pop(name, None)
            conf.pop(name, None)
            SERVICE_FILES[name].unlink(missing_ok=True)
            use_service(name, None)
        if name in ("podfetch", "audiobookshelf"):  # what was kept here of it, and its progress not sent yet, go too
            offline.drop_kept("pod" if name == "podfetch" else "book")
        return
    server_url = service_url(body.get("server"))
    if name == "podfetch":
        return configure_podfetch(server_url, body)
    secret = str(body.get("password") or (body.get("key") if name == "audiobookshelf" else "") or "")
    if not secret or len(secret) > 4096:
        raise ValueError("service_missing_secret")
    user = str(body.get("username") or "").strip()
    if len(user) > 200 or not user and name == "navidrome":
        raise ValueError("service_missing_user")
    settings = {"server": server_url, **({"username": user} if user else {})}
    try:
        with trying(server_url, settings):  # what was there stays, signed in as before, until this has worked
            kept = nd_try(secret) if name == "navidrome" else abs_try(user, secret)
    except Exception as e:  # also what is no answer of either (a 404 there, one that cannot be read)
        code = str(e) if isinstance(e, (NavidromeError, AbsError)) else ""
        raise ValueError("service_rejected" if code.endswith("auth_rejected") else "service_unreachable") from None
    take_service(name, settings, SERVICE_FILES[name], kept)


# Where Navidrome, Audiobookshelf and Podfetch usually listen, and what only each of them answers there: so Sign In
# Everywhere finds them on Jellyfin's computer when they are not set up yet (a new TV computer, all on one server).
# KINO_BESIDE_PORTS ({"navidrome": [port], …}) puts other ports in their place (the tests' servers)
BESIDE_JELLYFIN = {
    "navidrome": ((4533,), "/rest/ping.view?f=json&v=1.16.1&c=Matinee",
                  lambda d: d.get("subsonic-response", {}).get("type") == "navidrome"),
    "audiobookshelf": ((13378, 13379), "/status", lambda d: d.get("app") == "audiobookshelf"),
    "podfetch": ((8000,), "/api/v1/sys/config", lambda d: "podindexConfigured" in d),
}
for _name, _ports in json.loads(os.environ.get("KINO_BESIDE_PORTS") or "{}").items():
    BESIDE_JELLYFIN[_name] = (tuple(_ports),) + BESIDE_JELLYFIN[_name][1:]


def beside_jellyfin(name, jellyfin_url):
    """The address of this service on Jellyfin's computer, at one of its usual ports, or None: each tried at once, in
    Jellyfin's scheme first, and only one answering as that service counts."""
    u = urllib.parse.urlsplit(jellyfin_url or "")
    if not u.hostname or u.scheme not in ("http", "https"):
        return None
    host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
    ports, path, answers = BESIDE_JELLYFIN[name]
    tried = [f"{scheme}://{host}:{port}" for scheme in (u.scheme, "http" if u.scheme == "https" else "https") for port in ports]
    found = [None] * len(tried)

    def probe(i):
        try:
            with urllib.request.urlopen(tried[i] + path, timeout=4) as r:
                data = json.loads(read_within(r, 4))
            found[i] = isinstance(data, dict) and answers(data)
        except (OSError, ValueError, AttributeError, http.client.HTTPException):
            pass

    threads = [threading.Thread(target=probe, args=(i,), daemon=True) for i in range(len(tried))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(8)
    return next((url for url, ok in zip(tried, found) if ok), None)


def sign_in_everywhere(body):
    """Settings → Account → Sign In Everywhere: one user name and password for every service set up on this device,
    and for those not set up yet that run on Jellyfin's computer at their usual ports (beside_jellyfin). Jellyfin not
    set up yet (a new TV computer): its address comes along as "server". Each refusing them stays signed in as it was.
    {service: "ok" | "rejected" | "unreachable" | "not_set_up"}; Jellyfin last, as another user there starts its part
    of Matinee anew."""
    if not isinstance(body, dict):
        raise ValueError("service_unknown")
    user, password = str(body.get("username") or "").strip(), str(body.get("password") or "")
    if not user or len(user) > 200:
        raise ValueError("service_missing_user")
    if len(password) > 4096:
        raise ValueError("service_missing_secret")
    jellyfin_url = core.SERVER or (service_url(body["server"]) if str(body.get("server") or "").strip() else None)
    if not (jellyfin_url or ND.get("server") or ABS_SERVER or PF.get("server")):
        raise ValueError("everywhere_need_server")  # nothing to sign in to, nor a computer to look on
    results = {}

    def attempt(name, server_url, sign_in):
        server_url = server_url or (beside_jellyfin(name, jellyfin_url) if name in BESIDE_JELLYFIN else None)
        if not server_url:
            results[name] = "not_set_up"
            return
        try:
            sign_in(server_url)
            results[name] = "ok"
        except ValueError as e:
            results[name] = "unreachable" if str(e) == "service_unreachable" else "rejected"

    attempt("navidrome", ND.get("server"), lambda url: configure_service(
        {"service": "navidrome", "server": url, "username": user, "password": password}))
    attempt("audiobookshelf", ABS_SERVER, lambda url: configure_service(
        {"service": "audiobookshelf", "server": url, "username": user, "password": password}))
    attempt("podfetch", PF.get("server"), lambda url: configure_service(
        {"service": "podfetch", "server": url, "username": user, "password": password}))
    attempt("jellyfin", jellyfin_url, lambda url: setup_jellyfin({"server": url, "username": user, "password": password}))
    return results


def configure_podfetch(server_url, body):
    """Podfetch with a user name and password, or with neither (one without sign-in)."""
    user = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    if len(user) > 200 or len(password) > 4096:
        raise ValueError("service_missing_user")
    if user and not password:
        raise ValueError("service_missing_secret")
    if password and not user:
        raise ValueError("service_missing_user")
    settings = {"server": server_url, **({"username": user} if user else {})}
    try:
        with trying(server_url, settings):  # what was there stays, signed in as before, until this has worked
            pfj("/api/v1/podcasts", auth=(user, password))
    except (PfError, LookupError) as e:
        code = str(e)
        raise ValueError("service_rejected" if code in ("pf_auth_rejected", "pf_login_required") else "service_unreachable") from None
    take_service("podfetch", settings, PF_FILE, {"password": password} if user else None)


def abs_book(item_id, at=None):
    """A book as an entry of the music player's queue: Audiobookshelf opens a listening session for it, its files
    become one (mpv's edl, so its chapters can be reached across them), and it starts where it was left
    (or at "at", e.g. a chapter). The address carries the API key, or the session's id where the token would end within
    the hour: mpv only ever gets it over IPC."""
    try:
        s = absj(f"/api/items/{item_id}/play", "POST", {
            "deviceInfo": {"clientName": "Matinee", "deviceId": state["device_id"], "clientVersion": VERSION},
            "forceDirectPlay": True, "mediaPlayer": "mpv",
            "supportedMimeTypes": ["audio/mpeg", "audio/mp4", "audio/x-m4b", "audio/aac", "audio/ogg", "audio/flac",
                                   "audio/opus", "audio/webm", "audio/wav"]})
    except AbsError as err:
        if str(err) != "abs_unreachable":
            raise
        return offline.book_entry(item_id, at)  # Audiobookshelf away: kept here, it plays all the same
    tracks = sorted(s.get("audioTracks") or [], key=lambda x: x.get("startOffset", 0))
    if not tracks:
        raise LookupError("no audio")
    creds = dict(abs_creds)
    if creds.get("refresh"):  # open for as long as the session is, however long the book runs or is paused
        urls = [f"{ABS_SERVER}/public/session/{s['id']}/track/{x['index']}" for x in tracks]
    else:
        urls = [f"{ABS_SERVER}{x['contentUrl']}?token={urllib.parse.quote(creds['token'], safe='')}" for x in tracks]
    url = urls[0] if len(urls) == 1 else "edl://" + ";".join(
        f"%{len(u.encode())}%{u},length={x['duration']}" for u, x in zip(urls, tracks))
    here = offline.book_files(item_id)  # kept on this computer's disk: played from there
    if here:
        url = offline.book_url(here)
    else:
        offline.want("book", item_id)
    duration = float(s.get("duration") or sum(x.get("duration", 0) for x in tracks))
    start = float(s.get("currentTime") or 0) if at is None else float(at)
    if start >= duration - 10:  # heard to the end: from the start again
        start = 0
    hide("books", item_id, on=False)  # played again: back in "Continue Listening"
    return {"id": item_id, "book": True, "session": s["id"], "url": url, "start": start,
            "v": (s.get("libraryItem") or {}).get("updatedAt"),  # for the cover's address, see bookCover()
            "title": s.get("displayTitle") or "", "artist": s.get("displayAuthor") or "", "duration": duration,
            "chapters": [{"start": c.get("start", 0), "end": c.get("end", 0), "title": c.get("title", "")}
                         for c in s.get("chapters") or []]}


# The reports of where a book or episode is go one after another, in the order made, from one thread: each in a thread
# of its own, a report from before (where it was a second ago) could arrive after the one of its end and undo it
book_reports = queue.Queue()
BOOK_REPORT_RETRY = 2  # seconds before the report of an end is sent once more


book_reporter_lock = threading.Lock()
book_reporter_thread = None


def book_reporter():
    while True:
        progress, what, report, finished = book_reports.get()
        try:
            progress._send(what, report, finished)
        except Exception as e:  # never the end of the reports
            print(f"Progress report failed: {e}", file=sys.stderr)


def book_report(item):
    """A report onto the queue, its thread started with the first one (not on loading: display-mode and set-password
    load the backend too, for its config, and send none)."""
    global book_reporter_thread
    with book_reporter_lock:
        if book_reporter_thread is None:
            book_reporter_thread = threading.Thread(target=book_reporter, daemon=True)
            book_reporter_thread.start()
    book_reports.put(item)


class BookProgress:
    """While a book plays, Audiobookshelf hears where it is every ABS_SYNC seconds and when it stops, so its own
    app (on the phone, say) carries on from there; heard to the end, it is marked as finished. A podcast's episode
    (Podfetch) the same way: Podfetch hears where it is, at the end its whole length."""

    def __init__(self, book):
        self.book, self.pos, self.listened = book, book.get("start", 0), 0.0
        self.at = self.synced = time.monotonic()

    def chapter_ends(self, now, lead):
        """Whether playing on from the last position to now passed the point lead seconds before a chapter's end
        (not a jump: that is no chapter played to its end)."""
        before = self.pos
        if before is None or now is None or not 0 < now - before < 8:
            return False
        return any(before < c["end"] - lead <= now for c in self.book.get("chapters") or [])

    def tick(self, pos, paused):
        now = time.monotonic()
        if pos is not None and not paused and pos != self.pos:
            self.listened += min(now - self.at, 5)
        if pos is not None:
            self.pos = pos
        self.at = now
        if now - self.synced >= ABS_SYNC:
            self.synced = now
            self.send("sync")

    def send(self, what, finished=False):
        report = {"currentTime": (self.book["duration"] or self.pos) if finished else self.pos,
                  "timeListened": round(self.listened, 1), "duration": self.book["duration"]}
        self.listened = 0.0
        book_report((self, what, report, finished))

    def _send(self, what, report, finished):
        b = self.book
        kind = "pod" if b.get("podcast") is not None else "book"
        here = lambda sent: report["currentTime"] is not None and offline.heard(  # noqa: E731
            kind, b["id"], report["currentTime"], b.get("duration"), finished, sent)
        if kind == "pod":
            for attempt in range(2 if finished else 1):  # the end once more: else it stays unheard
                try:
                    if report["currentTime"] is not None:
                        pf_heard(b["id"], report["currentTime"])
                    here(True)
                    return
                except (PfError, LookupError, OSError) as e:
                    log_net(f"Podfetch progress failed: {e}", e)
                    if attempt == 0 and finished:
                        time.sleep(BOOK_REPORT_RETRY)
            here(False)  # told to Podfetch once it answers again
            return
        if not b.get("session"):  # played without Audiobookshelf: told to it once it answers again
            here(False)
            return
        try:
            try:
                absj(f"/api/session/{b['session']}/{what}", "POST", report)
            except LookupError:  # the session is gone (Audiobookshelf restarted): the progress all the same
                absj(f"/api/me/progress/{b['id']}", "PATCH", {
                    "currentTime": report["currentTime"], "duration": b["duration"],
                    "progress": min(1, report["currentTime"] / b["duration"]) if b["duration"] else 0})
            if finished:
                absj(f"/api/me/progress/{b['id']}", "PATCH", {"isFinished": True})
            here(True)
        except (AbsError, LookupError, OSError) as e:
            print(f"Audiobookshelf progress failed: {e}", file=sys.stderr)
            here(False)


# The parts after this one, loaded now that all of it is there: the next first, which loads the one after
# it the same way, so each finds the ones before it complete as it loads
from . import offline  # noqa: E402,F401
