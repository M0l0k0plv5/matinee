"""Podcasts and audiobooks on this computer's own disk, so they play without the server too (the settings "podstore"
and "bookstore": "device"; "server", as before, keeps them only where Podfetch and Audiobookshelf run).

Podcasts: Matinee keeps, for every podcast followed, the newest episodes not heard yet (KEEP_NEW) and those begun, and
plays them from here. Podfetch's own downloads are turned off meanwhile (its setting autoDownload, on again when the
setting goes back), so the files are not kept twice; what Podfetch downloaded before stays there until its own cleanup.
An episode comes from Podfetch where Podfetch has it, else from where its feed has it. Back on the server, Podfetch
downloads the episodes kept here that are not heard yet once more, and the files here go.

Audiobooks: Matinee keeps a copy of every book begun (Audiobookshelf's "Continue Listening") and of those played here
lately; Audiobookshelf keeps its own files, as always. Back on the server, the copies go.

Without the server (the home network or its internet down): what was shown last of the podcasts and the books (their
lists, pages, pictures) is shown again, what is kept here plays, and where it was heard to goes to the server once it
answers again.

The files: OFFLINE_DIR/podcasts/<podcast id>/<episode id>.<kind>, OFFLINE_DIR/books/<item id>/<track>.<kind>, OFFLINE_DIR/answers/ (what
the server answered last), OFFLINE_DIR/index.json (what is kept, and where it was heard to). Never fuller than to FREE_MIN
left on the disk.
"""
import hashlib
import http.client
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from . import services
from .core import conf, write_private
from .services import _origin, _pf_public_host, _SafeCoverRedirect, AbsError, absj, pf_auth_header, pf_episode, \
    pf_password, pf_url, PF_ID, PfError, pfj

OFFLINE_DIR = Path(os.environ.get("KINO_OFFLINE_DIR")
            or Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "kino" / "offline")
INDEX = OFFLINE_DIR / "index.json"
ANSWERS = OFFLINE_DIR / "answers"
KEEP_NEW = 3                       # the newest episodes not heard yet, of every podcast
KEEP_PLAYED = 2 * 24 * 3600        # seconds an episode played here stays after, even heard to the end
KEEP_BOOK_PLAYED = 14 * 24 * 3600  # and a book
FREE_MIN = int(os.environ.get("KINO_OFFLINE_FREE_MIN", 5 * 1024 ** 3))  # bytes always left free on the disk
FILE_MAX = 4 * 1024 ** 3           # bytes: a larger file is no episode or part of a book
ANSWER_MAX = 20 * 1024 ** 2        # bytes: a larger answer is not kept
ANSWER_DAYS = 90                   # days an answer not given again is kept
EVERY = float(os.environ.get("KINO_OFFLINE_EVERY", 30 * 60))  # seconds between two looks
ITEM_ID = re.compile(r"[\w-]{1,100}", re.ASCII)
# the kinds of file an episode or a book's part may be, by its address's (or name's) ending or the type its server says
KINDS = {"mp3": "mp3", "m4a": "m4a", "m4b": "m4b", "aac": "aac", "ogg": "ogg", "oga": "ogg", "opus": "opus",
         "flac": "flac", "wav": "wav", "mp4": "mp4", "m4v": "mp4", "webm": "webm"}
TYPES = {"audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/mp4": "m4a", "audio/x-m4a": "m4a", "audio/x-m4b": "m4b",
         "audio/aac": "aac", "audio/ogg": "ogg", "audio/opus": "opus", "audio/flac": "flac", "audio/wav": "wav",
         "audio/x-wav": "wav", "video/mp4": "mp4", "audio/webm": "webm", "video/webm": "webm"}

lock = threading.RLock()
wake = threading.Event()
wanted = {"pod": [], "book": []}  # ids asked for while played (streamed meanwhile): fetched first
busy = {}                          # while a file is fetched: {"id", "done" (bytes), "size"}
generation = 0                     # one more each time all kept here is forgotten (forget): a fetch begun before keeps nothing
_index = None


def mode(kind):
    """"device" or "server", for "pod" or "book"."""
    return "device" if conf.get("podstore" if kind == "pod" else "bookstore") == "device" else "server"


def load():
    """{"pod": {episode id: {"podcast", "show", "title", "file", "size", "duration", "chapters", "at", "played"}},
    "book": {item id: {"title", "author", "tracks": [{"file", "duration"}], "size", "duration", "chapters", "at",
    "played"}}, "pos": {"pod:<id>" or "book:<id>": {"pos", "duration", "finished", "sent"}}, "server_off": whether
    Matinee turned Podfetch's own downloads off}"""
    global _index
    with lock:
        if _index is None:
            try:
                d = json.loads(INDEX.read_text())
            except (OSError, ValueError):
                d = {}
            d = d if isinstance(d, dict) else {}
            _index = {k: {i: v for i, v in (d.get(k) or {}).items() if ITEM_ID.fullmatch(i) and isinstance(v, dict)}
                      for k in ("pod", "book")}
            _index["pos"] = {k: v for k, v in (d.get("pos") or {}).items() if isinstance(v, dict)}
            _index["server_off"] = bool(d.get("server_off"))
        return _index


def private_dir():
    """OFFLINE_DIR, made if missing, for this user only (what was heard, the answers kept, the files)."""
    OFFLINE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(OFFLINE_DIR, 0o700)
    except OSError:
        pass


def save():
    with lock:
        private_dir()
        write_private(INDEX, json.dumps(load()))


def inside(rel):
    """A file of the index, never outside OFFLINE_DIR (index.json might have been changed by hand)."""
    f = (OFFLINE_DIR / str(rel or "")).resolve()
    return f if OFFLINE_DIR.resolve() in f.parents else None


def files_of(kind, entry):
    rels = [t.get("file") for t in entry.get("tracks") or []] if kind == "book" else [entry.get("file")]
    return [inside(r) for r in rels]


def complete(kind, item_id):
    entry = load()[kind].get(item_id)
    return bool(entry) and all(f and f.is_file() for f in files_of(kind, entry))


def status(kind):
    """For the settings: where they are kept, and how many are here (and their size), and what is left free."""
    with lock:
        items = load()[kind]
        try:
            free = shutil.disk_usage(next(p for p in (OFFLINE_DIR, OFFLINE_DIR.parent, OFFLINE_DIR.parent.parent, Path.home()) if p.exists())).free
        except (OSError, StopIteration):
            free = None
        return {"mode": mode(kind), "items": len(items), "bytes": sum(int(e.get("size") or 0) for e in items.values()),
                "free": free, "fetching": bool(busy)}


def changed():
    """A setting changed (or a podcast was followed or dropped): a look at once."""
    wake.set()


def want(kind, item_id):
    """Played and not here yet: fetched before all others (it streams meanwhile)."""
    if mode(kind) == "device" and ITEM_ID.fullmatch(item_id):
        with lock:
            if item_id not in wanted[kind]:
                wanted[kind].append(item_id)
        wake.set()


def played(kind, item_id):
    with lock:
        entry = load()[kind].get(item_id)
        if entry:
            entry["played"] = time.time()
            save()


# ---------- What the server answered last, for when it does not answer ----------

def answer_file(service, key):
    return ANSWERS / service / (hashlib.sha256(key.encode()).hexdigest()[:32] + ".json")


def remember(service, key, ctype, body):
    """An answer of Podfetch's ("pf") or Audiobookshelf's ("abs") to the UI, kept while that part is kept here."""
    if mode("pod" if service == "pf" else "book") != "device" or len(body) > ANSWER_MAX:
        return
    f = answer_file(service, key)
    tmp = None
    try:
        private_dir()
        f.parent.mkdir(parents=True, exist_ok=True)
        # a file of its own for each write (two requests for the same page at once), for this user only; no fsync,
        # unlike write_private: it is only what was shown last, written with every answer
        fd, tmp = tempfile.mkstemp(dir=f.parent, prefix=f.name + ".", suffix=".tmp")
        with os.fdopen(fd, "w") as out:
            os.fchmod(out.fileno(), 0o600)
            out.write(json.dumps({"key": key, "type": ctype, "body": body.decode("latin-1"), "at": time.time()}))
        os.replace(tmp, f)
    except OSError as e:
        if tmp:
            Path(tmp).unlink(missing_ok=True)
        print(f"Not kept for later: {e}", file=sys.stderr)


def recall(service, key):
    """(content type, body) of what was answered last to key, or None; with where things were heard to here since."""
    if mode("pod" if service == "pf" else "book") != "device":
        return None
    try:
        d = json.loads(answer_file(service, key).read_text())
    except (OSError, ValueError):
        return None
    if d.get("key") != key:
        return None
    body = d["body"].encode("latin-1")
    if service == "pf" and str(d.get("type", "")).startswith("application/json"):
        try:
            body = json.dumps(heard_here_pf(json.loads(body), float(d.get("at") or 0))).encode()
        except ValueError:
            pass
    if key == "/progress":
        try:
            body = json.dumps(book_progress_here(json.loads(body), float(d.get("at") or 0))).encode()
        except ValueError:
            pass
    return d.get("type") or "application/octet-stream", body


def offline_ready(service):
    """Whether the part can be shown without its server: something kept from before."""
    return mode("pod" if service == "pf" else "book") == "device" and (ANSWERS / service).is_dir() \
        and any((ANSWERS / service).glob("*.json"))


def since(kind, item_id, then):
    """Where it was heard to, when that changed after then (when an answer was kept): else None."""
    p = load()["pos"].get(f"{kind}:{item_id}")
    return p if p and float(p.get("time") or 0) > then else None


def heard_here_pf(data, then):
    """The episodes in an answer kept at then with where they were heard to since."""
    if isinstance(data, dict):
        p = isinstance(data.get("id"), str) and "pos" in data and since("pod", data["id"], then)
        if p:
            data = {**data, "pos": p["pos"], "finished": bool(p.get("finished")), "at": int(p.get("here") or data.get("at") or 0)}
        return {k: heard_here_pf(v, then) for k, v in data.items()}
    if isinstance(data, list):
        return [heard_here_pf(x, then) for x in data]
    return data


def book_progress_here(progress, then):
    """Audiobookshelf's progress of the books (as /abs/progress gives it, kept at then) with where they were heard to
    since."""
    progress = dict(progress or {})
    with lock:
        keys = list(load()["pos"])
    for key in keys:
        p = key.startswith("book:") and since("book", key[5:], then)
        if p:
            d = float(p.get("duration") or 0)
            progress[key[5:]] = {"progress": min(1, p["pos"] / d) if d else 0, "finished": bool(p.get("finished")),
                                 "at": int(p.get("here") or (progress.get(key[5:]) or {}).get("at") or 0)}
    return progress


# ---------- Where it was heard to ----------

def heard(kind, item_id, pos, duration, finished, sent, here=True):
    """Where an episode or a book was heard to: kept here (for playing it without the server) and, when the server
    did not hear it (sent False), told to it once it answers again. here: heard on this device (when: "here", for Up
    Next), not only said by the server."""
    with lock:
        key = f"{kind}:{item_id}"
        before = load()["pos"].get(key) or {}
        load()["pos"][key] = {"pos": float(pos or 0), "duration": float(duration or 0), "finished": bool(finished),
                              "sent": bool(sent), "time": time.time(), "here": time.time() if here else before.get("here", 0)}
        save()


def heard_there(kind, item_id, pos, duration, finished):
    """Where the server says something kept here was heard to (on another device, say): kept here too, unless what
    was heard here has not reached the server yet."""
    with lock:  # nor what is heard here at this moment (the player's heard)
        p = load()["pos"].get(f"{kind}:{item_id}")
        if p and not p.get("sent"):
            return
        if p and (abs(p["pos"] - float(pos or 0)) < 1 and p.get("finished") == bool(finished)):
            return  # as it is: index.json not written again
        heard(kind, item_id, pos, duration, finished, True, here=False)


def heard_at(kind, item_id):
    return load()["pos"].get(f"{kind}:{item_id}")


def send_unsent():
    """Where things were heard to without the server, told to it now (stops at the first it still does not hear)."""
    with lock:
        unsent = [(key, p) for key, p in load()["pos"].items() if not p.get("sent")]
        gen = generation
    for key, p in unsent:
        if generation != gen:  # forgotten meanwhile (another account, signed out): never sent to the next one
            return
        if p.get("sent"):
            continue
        kind, item_id = key.split(":", 1)
        try:
            if kind == "pod" and services.podfetch:
                services.pf_heard(item_id, int(p["duration"] if p.get("finished") else p["pos"]))
            elif kind == "book" and services.audiobookshelf:
                d = float(p.get("duration") or 0)
                absj(f"/api/me/progress/{item_id}", "PATCH", {
                    "currentTime": d if p.get("finished") else p["pos"], "duration": d,
                    "progress": 1 if p.get("finished") else (min(1, p["pos"] / d) if d else 0),
                    "isFinished": bool(p.get("finished"))})
            else:
                continue
        except LookupError:
            pass  # the server no longer has it
        except (PfError, AbsError, OSError):
            continue
        with lock:
            p["sent"] = True
            save()


# ---------- Fetching a file ----------

def kind_of(name, ctype=""):
    ext = urllib.parse.urlsplit(name).path.rsplit(".", 1)[-1].lower()
    return KINDS.get(ext) or TYPES.get((ctype or "").split(";", 1)[0].strip().lower()) or "mp3"


def fetch_file(url, headers, own, dest_stem, still):
    """One file onto the disk: its part file first, renamed when whole. Its path, None when it did not come, False when
    there is no room. still(): whether it is still wanted (else stopped)."""
    private_dir()
    dest_stem.parent.mkdir(parents=True, exist_ok=True)
    part = dest_stem.with_suffix(".part")
    opener = urllib.request.build_opener(_SafeCoverRedirect(own))
    req = urllib.request.Request(url, headers={"User-Agent": "Matinee", **headers})
    try:
        with opener.open(req, timeout=30) as r:
            length = r.headers.get("Content-Length") or ""
            size = int(length) if length.isascii() and length.isdigit() else 0  # none, or none that is a size: not known
            if size > FILE_MAX:
                return None
            if shutil.disk_usage(OFFLINE_DIR).free - size < FREE_MIN:
                return False
            f = dest_stem.with_suffix("." + kind_of(r.geturl(), r.headers.get("Content-Type")))
            busy.update({"id": dest_stem.name, "done": 0, "size": size})
            with open(part, "wb") as out:
                while chunk := r.read(1 << 20):
                    out.write(chunk)
                    busy["done"] += len(chunk)
                    if busy["done"] > FILE_MAX or not still():
                        raise OSError("stopped")
                    if busy["done"] % (64 << 20) < len(chunk) and shutil.disk_usage(OFFLINE_DIR).free < FREE_MIN:
                        raise OSError("disk nearly full")
            if size and busy["done"] != size:
                raise OSError(f"{busy['done']} of {size} bytes")
        part.replace(f)
        return f
    except (OSError, http.client.HTTPException) as err:  # also an answer broken off (IncompleteRead), no OSError
        part.unlink(missing_ok=True)
        print(f"Not kept here: {dest_stem.name}: {err}", file=sys.stderr)
        return None if shutil.disk_usage(OFFLINE_DIR).free >= FREE_MIN else False
    finally:
        busy.clear()


def remove(kind, item_id):
    with lock:
        entry = load()[kind].pop(item_id, None)
        for f in files_of(kind, entry) if entry else []:
            if f:
                f.unlink(missing_ok=True)
                try:
                    f.parent.rmdir()  # its folder, once empty
                except OSError:
                    pass
        save()


def drop_answers(service):
    shutil.rmtree(ANSWERS / service, ignore_errors=True)


def drop_kept(kind=None):
    """All kept here of the podcasts ("pod"), the books ("book") or both (None) gone: the files, the answers kept, and
    where things were heard to, also what the server has not heard yet (it is the account's or the server's that is
    gone: never sent to the next one). On signing out, taking another account over, removing Podfetch or
    Audiobookshelf. A fetch under way stops and keeps nothing."""
    global generation
    with lock:
        generation += 1
        index = load()
        for k in ("pod", "book") if kind is None else (kind,):
            index[k].clear()
            wanted[k].clear()
            for key in [x for x in index["pos"] if x.startswith(k + ":")]:
                del index["pos"][key]
            shutil.rmtree(OFFLINE_DIR / ("podcasts" if k == "pod" else "books"), ignore_errors=True)
            drop_answers("pf" if k == "pod" else "abs")
            if k == "pod":
                index["server_off"] = False  # that Podfetch is no longer Matinee's to turn back on
        if OFFLINE_DIR.is_dir():
            save()


def prune_answers():
    """Answers not given again for ANSWER_DAYS (a page no longer looked at, a picture's other size) go."""
    for f in ANSWERS.glob("*/*.json") if ANSWERS.is_dir() else []:
        try:
            if time.time() - f.stat().st_mtime > ANSWER_DAYS * 86400:
                f.unlink()
        except OSError:
            pass


# ---------- Podcasts ----------

def server_downloads(on):
    """Podfetch's own downloads on or off (its setting autoDownload, for all its podcasts). Turned off only when it
    was on, and on again only when Matinee was the one who turned it off. False when Podfetch did not let it change."""
    index = load()
    if not on and index["server_off"] or on and not index["server_off"]:
        return True
    try:
        s = pfj("/api/v1/settings")
        if not isinstance(s, dict) or "autoDownload" not in s:
            return False
        if s["autoDownload"] != on:
            pfj("/api/v1/settings", "PUT", {**s, "autoDownload": on})
        with lock:
            index["server_off"] = not on and s["autoDownload"] != on
            save()
    except (PfError, LookupError, OSError) as e:
        print(f"Podfetch's own downloads not turned {'on' if on else 'off'}: {e}", file=sys.stderr)
        return False
    return True


def pod_file(episode_id):
    """The episode's file on this disk, while episodes are kept here: else None."""
    if mode("pod") != "device" or not complete("pod", episode_id):
        return None
    played("pod", episode_id)
    return files_of("pod", load()["pod"][episode_id])[0]


def pod_entry(episode_id, at=None):
    """An episode kept here as an entry of the music player's queue, for playing it without Podfetch (see pf_play)."""
    f = pod_file(episode_id)
    if not f:
        raise PfError("pf_unreachable")
    e = load()["pod"][episode_id]
    p = heard_at("pod", episode_id) or {}
    start = float(p.get("pos") or 0) if at is None else float(at)
    if p.get("finished") and at is None:
        start = 0
    return {"id": episode_id, "book": True, "podcast": e.get("podcast", ""), "url": str(f), "start": start,
            "title": e.get("title") or "", "artist": e.get("show") or "", "duration": e.get("duration") or None,
            "chapters": e.get("chapters") or [], "offline": True}


def pods_to_keep():
    """{episode id: (podcast, the episode from Podfetch)} that belong here now: of every podcast its newest not heard
    yet and those begun; one played here not long ago too."""
    keep = {}
    now = time.time()
    with lock:
        recent = {k for k, v in load()["pod"].items() if now - float(v.get("played") or 0) < KEEP_PLAYED}
    for p in pfj("/api/v1/podcasts"):
        pid = str((p or {}).get("id") or "")
        if not ITEM_ID.fullmatch(pid):
            continue
        items = []
        for x in pfj(f"/api/v1/podcasts/{urllib.parse.quote(pid, safe='')}/episodes"):
            e = (x or {}).get("podcastEpisode") or {}
            ep = pf_episode(e, x.get("podcastHistoryItem"))
            if PF_ID.fullmatch(ep["id"]):
                items.append((ep, e))
        items.sort(key=lambda it: it[0]["date"], reverse=True)
        new = 0
        for ep, e in items:
            begun = ep["pos"] > 0 and not ep["finished"]
            fresh = not ep["finished"] and ep["pos"] == 0 and new < KEEP_NEW
            new += fresh
            with lock:
                asked = ep["id"] in wanted["pod"]
            if begun or fresh or ep["id"] in recent or asked:
                keep[ep["id"]] = (p, e)
                heard_there("pod", ep["id"], ep["pos"], ep["duration"], ep["finished"])
    return keep


def pod_source(e):
    """Where to fetch an episode from: (address, headers, Podfetch's own host), or None. Podfetch's copy where it has
    one (with Podfetch's sign-in), else where its feed has it (a public address only)."""
    own = _origin(services.PF_SERVER)
    if e.get("status") and e.get("local_url"):
        url = pf_url(e["local_url"])
        if _origin(url) == own:
            return url, pf_auth_header(services.PF.get("username"), pf_password()), own
    url = str(e.get("url") or "")
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("http", "https") or not _pf_public_host(u.hostname):
        return None
    return url, {}, None  # from where its feed has it: never redirected into the home network, Podfetch's host too


def fetch_pod(episode_id, p, e):
    """An episode onto the disk; False when there is no room."""
    src = pod_source(e)
    if not src:
        return True  # nowhere to fetch it from: streamed, as before
    pid = str(p.get("id"))
    gen = generation
    f = fetch_file(*src, OFFLINE_DIR / "podcasts" / re.sub(r"[^\w-]", "_", pid) / episode_id,
                   lambda: mode("pod") == "device" and generation == gen)
    if not f:
        return f is None
    try:
        chapters = [{"start": c.get("startTime", 0), "end": c.get("endTime", 0), "title": c.get("title") or ""}
                    for c in pfj(f"/api/v1/podcasts/episodes/{urllib.parse.quote(str(e.get('id')), safe='')}/chapters")
                    if isinstance(c, dict)]
    except (PfError, LookupError, OSError):
        chapters = []
    with lock:
        if generation != gen:  # forgotten meanwhile
            f.unlink(missing_ok=True)
            return True
        load()["pod"][episode_id] = {"podcast": pid, "show": p.get("name") or "", "title": e.get("name") or "",
                                     "file": str(f.relative_to(OFFLINE_DIR)), "size": f.stat().st_size,
                                     "duration": e.get("total_time") or 0, "chapters": chapters, "at": time.time(), "played": 0}
        save()
    return True


def keep_pods():
    """Podcasts on this device: Podfetch's downloads off, what no longer belongs here removed, what is missing fetched
    (the episodes asked for while played first, then the newest)."""
    server_downloads(False)
    keep = pods_to_keep()
    for episode_id in list(load()["pod"]):
        if episode_id not in keep:
            remove("pod", episode_id)
    with lock:
        wanted["pod"][:] = [x for x in wanted["pod"] if x in keep]
        order = wanted["pod"] + [x for x in keep if x not in wanted["pod"]]
    for episode_id in order:
        if mode("pod") != "device":
            return
        if complete("pod", episode_id):
            continue
        if not fetch_pod(episode_id, *keep[episode_id]):
            print("Podcast episodes: the disk is nearly full, no more kept", file=sys.stderr)
            return
        with lock:
            if episode_id in wanted["pod"]:
                wanted["pod"].remove(episode_id)


def pods_back():
    """Podcasts on the server again: Podfetch downloads again, also the episodes kept here not heard yet; the files here
    go."""
    eps = load()["pod"]
    if not eps and not load()["server_off"]:
        return
    if not server_downloads(True):
        return  # tried again at the next look: the files stay meanwhile
    for episode_id in list(eps):
        try:
            x = pfj(f"/api/v1/episodes/{urllib.parse.quote(episode_id, safe='')}")
            e = (x or {}).get("podcastEpisode") or {}
            if not e.get("status") and not pf_episode(e, x.get("podcastHistoryItem"))["finished"]:
                pfj(f"/api/v1/podcasts/{urllib.parse.quote(episode_id, safe='')}/episodes/download", "PUT")
        except LookupError:
            pass  # Podfetch no longer has it
        except (PfError, OSError) as err:
            print(f"Podfetch not asked for {episode_id}: {err}", file=sys.stderr)
            return
        remove("pod", episode_id)
    drop_answers("pf")


# ---------- Audiobooks ----------

def book_tracks(item):
    """A book's parts as Audiobookshelf plays them (its expanded item's tracks): [{"ino", "duration"}], in their
    order."""
    tracks = [t for t in ((item.get("media") or {}).get("tracks") or []) if isinstance(t, dict) and not t.get("exclude")]
    tracks.sort(key=lambda t: (t.get("startOffset") or 0, t.get("index") or 0))
    return [{"ino": str(t.get("ino") or ""), "duration": float(t.get("duration") or 0)}
            for t in tracks if ITEM_ID.fullmatch(str(t.get("ino") or ""))]


def book_files(item_id):
    """A book's files on this disk ([(path, seconds)]), while books are kept here: else None."""
    if mode("book") != "device" or not complete("book", item_id):
        return None
    played("book", item_id)
    return [(f, float(t.get("duration") or 0)) for f, t in zip(files_of("book", load()["book"][item_id]),
                                                                load()["book"][item_id]["tracks"])]


def book_url(files):
    """A book's files as one address for mpv: the file itself, or mpv's edl of them all (its chapters across them)."""
    if len(files) == 1:
        return str(files[0][0])
    return "edl://" + ";".join(f"%{len(str(f).encode())}%{f},length={d}" for f, d in files)


def book_entry(item_id, at=None):
    """A book kept here as an entry of the music player's queue, for playing it without Audiobookshelf (see abs_book)."""
    files = book_files(item_id)
    if not files:
        raise AbsError("abs_unreachable")
    b = load()["book"][item_id]
    duration = float(b.get("duration") or sum(d for _, d in files))
    p = heard_at("book", item_id) or {}
    start = float(p.get("pos") or 0) if at is None else float(at)
    if start >= duration - 10:
        start = 0
    return {"id": item_id, "book": True, "session": None, "url": book_url(files), "start": start,
            "v": b.get("v"), "title": b.get("title") or "", "artist": b.get("author") or "", "duration": duration,
            "chapters": b.get("chapters") or [], "offline": True}


def books_to_keep():
    """{item id: True} for the books that belong here now: those begun, and those played here lately."""
    now = time.time()
    with lock:
        keep = {k: True for k, v in load()["book"].items() if now - float(v.get("played") or 0) < KEEP_BOOK_PLAYED}
    for li in absj("/api/me/items-in-progress").get("libraryItems") or []:
        if isinstance(li, dict) and ITEM_ID.fullmatch(str(li.get("id") or "")) and li.get("mediaType", "book") == "book":
            keep[li["id"]] = True
    with lock:
        keep.update(dict.fromkeys(wanted["book"], True))
    for mp in absj("/api/me").get("mediaProgress") or []:
        if isinstance(mp, dict) and mp.get("libraryItemId") in keep and not mp.get("episodeId"):
            heard_there("book", mp["libraryItemId"], mp.get("currentTime"), mp.get("duration"), mp.get("isFinished"))
    return keep


def fetch_book(item_id):
    """A book onto the disk, all its parts; False when there is no room."""
    item = absj(f"/api/items/{item_id}?expanded=1")
    tracks = book_tracks(item)
    if not tracks:
        return True
    media = item.get("media") or {}
    own = _origin(services.ABS_SERVER)
    folder = OFFLINE_DIR / "books" / item_id
    gen = generation
    done = []
    for i, t in enumerate(tracks):
        stem = folder / f"{i + 1:03d}"
        have = next((f for f in folder.glob(f"{i + 1:03d}.*") if f.suffix != ".part"), None) if folder.is_dir() else None
        if not have:
            url = f"{services.ABS_SERVER}/api/items/{item_id}/file/{t['ino']}"
            for _ in range(2):
                token = services.abs_creds.get("token")
                have = fetch_file(url, {"Authorization": f"Bearer {token}"}, own, stem,
                                  lambda: mode("book") == "device" and generation == gen)
                if have is not None or generation != gen:
                    break
                absj("/api/libraries")  # a token that ended during the parts before is renewed
                if services.abs_creds.get("token") == token:
                    break
            if not have:
                return have is None
        done.append({"file": str(have.relative_to(OFFLINE_DIR)), "duration": t["duration"]})
    meta = media.get("metadata") or {}
    with lock:
        if generation != gen:  # forgotten meanwhile
            shutil.rmtree(folder, ignore_errors=True)
            return True
        load()["book"][item_id] = {
            "title": meta.get("title") or "", "author": meta.get("authorName") or "", "tracks": done, "v": item.get("updatedAt"),
            "size": sum(inside(x["file"]).stat().st_size for x in done), "duration": float(media.get("duration") or 0),
            "chapters": [{"start": c.get("start", 0), "end": c.get("end", 0), "title": c.get("title", "")}
                         for c in media.get("chapters") or [] if isinstance(c, dict)],
            "at": time.time(), "played": (load()["book"].get(item_id) or {}).get("played", 0)}
        save()
    return True


def keep_books():
    keep = books_to_keep()
    for item_id in list(load()["book"]):
        if item_id not in keep:
            remove("book", item_id)
    # and a book begun onto the disk but not whole (no room, the server gone) that is no longer wanted: its parts
    # are in no entry of the index (only this thread fetches books)
    books = OFFLINE_DIR / "books"
    for folder in list(books.iterdir()) if books.is_dir() else []:
        if folder.name not in keep and folder.name not in load()["book"]:
            shutil.rmtree(folder, ignore_errors=True)
    with lock:
        wanted["book"][:] = [x for x in wanted["book"] if x in keep]
        order = wanted["book"] + [x for x in keep if x not in wanted["book"]]
    for item_id in order:
        if mode("book") != "device":
            return
        if complete("book", item_id):
            continue
        try:
            room = fetch_book(item_id)
        except LookupError:
            continue  # Audiobookshelf no longer has it
        if not room:
            print("Audiobooks: the disk is nearly full, no more kept", file=sys.stderr)
            return
        with lock:
            if item_id in wanted["book"]:
                wanted["book"].remove(item_id)


def books_back():
    for item_id in list(load()["book"]):
        remove("book", item_id)
    shutil.rmtree(OFFLINE_DIR / "books", ignore_errors=True)
    drop_answers("abs")


# ---------- The looks ----------

def look():
    """Where things were heard to without the server first, then what is kept here: the podcasts and the books each
    on their own (Podfetch away does not keep the books from being kept, nor the other way round)."""
    services.abs_keep()
    send_unsent()
    prune_answers()
    for kind, there, keep, back in (("pod", services.podfetch, keep_pods, pods_back),
                                    ("book", services.audiobookshelf, keep_books, books_back)):
        if not there:
            continue
        try:
            if mode(kind) == "device":
                keep()
            else:
                back()
        except (PfError, AbsError, LookupError, OSError) as e:
            print(f"{'Podcasts' if kind == 'pod' else 'Audiobooks'} not kept here: {e}", file=sys.stderr)


def worker():
    wake.set()  # once at the start
    while True:
        wake.wait(EVERY)
        wake.clear()
        try:
            look()
        except (PfError, AbsError, LookupError, OSError) as e:
            print(f"Podcasts and audiobooks not kept here: {e}", file=sys.stderr)
        except Exception as e:  # never the end of the looks
            print(f"Podcasts and audiobooks here: {e!r}", file=sys.stderr)


worker_thread = None


def start():
    """The looks, in a thread of their own (once). Only the server itself starts it (server.py): display-mode and
    set-password load the backend too, for its config, and must not fetch, write index.json or change Podfetch's
    settings alongside the server (at the TV's start they run at the same time)."""
    global worker_thread
    with lock:
        if worker_thread is None:
            worker_thread = threading.Thread(target=worker, daemon=True)
            worker_thread.start()



# The parts after this one, loaded now that all of it is there: the next first, which loads the one after
# it the same way, so each finds the ones before it complete as it loads
from . import music_player  # noqa: E402,F401
