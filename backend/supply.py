"""Whether a film's stream comes as fast as it plays, watched while there is still film in hand: a connection gone dead or
down to a trickle, on a line that is fine, is made anew before the picture has to stand."""
import ctypes
import errno
import os
import socket
import sys
import threading
import time
import urllib.parse

from .playback import measure_bandwidth

WINDOW = float(os.environ.get("KINO_SUPPLY_WINDOW", "8"))  # seconds looked back on
TOO_SLOW = 0.8  # of the film's own speed: less than this is looked into
BETTER = 2  # times as fast as what comes, and another connection is worth changing to,
WORTH = 0.25  # where it brings at least this much of the film's own speed
AGAIN, AGAIN_MAX = 2 * WINDOW, 600  # seconds until the line is tried again: twice as long each time
HAND = 3  # seconds of film left at which it is loaded again, where its connection could not be cut
# How long mpv waits for a connection fallen silent before it makes a new one (its own default is a minute)
SILENT = float(os.environ.get("KINO_SILENT", "20"))
MIB = 1024 * 1024
BUFFER, BUFFER_MAX = 150 * MIB, 400 * MIB  # film held in memory ahead: mpv's default, and the most


def buffer_size():
    """How much film is held ahead: a twentieth of the memory (two minutes of a 4K film take 400 MB)."""
    try:
        memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (OSError, ValueError):
        return BUFFER
    return max(BUFFER, min(memory // 20, BUFFER_MAX))


def prepare_mpv(mpv, url, whole):
    """mpv's network settings for the address loaded next. whole: a file as it is, not a live or converted stream, whose
    pieces may take the server a while: those keep mpv's own.

    mpv 0.42 fetches with libcurl, which waits for a silent connection for ever (network-timeout is not passed on to it)
    and gives up at once on a server away for a moment. ffmpeg's own client, which it had before and has where it was
    built without libcurl, makes a new connection, and tries for 11 seconds. Only for http: over https libcurl knows
    certificates ffmpeg may not. An mpv without that option says no, and nothing happens."""
    plain = whole and url.startswith("http://")
    if getattr(mpv, "curl", None) is None:
        mpv.curl = bool(mpv.get("curl-enabled"))
    for prop, value in (("curl-enabled", mpv.curl and not plain), ("network-timeout", SILENT if plain else 60),
                        ("demuxer-max-bytes", buffer_size() if whole else BUFFER)):
        mpv.command("set_property", prop, value)


def drop_connections(pid, port):
    """Cut mpv's connections to this port, so that it makes a new one where the old one stopped and plays on from what it
    has in hand. How many were cut: Linux only, where the parent may take hold of its child's sockets (pidfd_getfd)."""
    if sys.platform != "linux" or not pid:
        return 0
    cut = 0
    try:
        libc, proc = ctypes.CDLL(None, use_errno=True), os.pidfd_open(pid)
    except (OSError, AttributeError) as e:
        print(f"Could not reach mpv's connection: {e}", file=sys.stderr)
        return 0
    try:
        for name in os.listdir(f"/proc/{pid}/fd"):
            try:
                if not os.readlink(f"/proc/{pid}/fd/{name}").startswith("socket:"):
                    continue
                fd = libc.syscall(438, proc, int(name), 0)  # pidfd_getfd: the same number on every processor
                if fd < 0 and ctypes.get_errno() != errno.EBADF:  # e.g. kernel.yama.ptrace_scope of 2 or more
                    print(f"Could not reach mpv's connection: {os.strerror(ctypes.get_errno())}", file=sys.stderr)
                    return 0
                if fd < 0:
                    continue  # closed meanwhile
                with socket.socket(fileno=fd) as s:
                    if s.family in (socket.AF_INET, socket.AF_INET6) and s.getpeername()[1] == port:
                        s.shutdown(socket.SHUT_RDWR)
                        cut += 1
            except OSError:
                continue  # closed meanwhile, or not connected
    except OSError:
        pass  # mpv has gone
    finally:
        os.close(proc)
    return cut


class Supply:
    """Looks once a second how much film has come (demuxer-cache-duration, what is there of both picture and sound: the
    cache's own end is that of the one further ahead, seconds after the picture stands). Under TOO_SLOW of the speed it
    plays at for WINDOW seconds, the same address is tried beside it. Only where that is BETTER times as fast is the
    connection made anew: a line that is slow itself is left alone, and tried less and less often."""

    def __init__(self):
        self.pause, self.next = AGAIN, 0
        self.slow = False  # the line itself was too slow when last tried: what stands is waited for longer (Stall)
        self.forget()

    def forget(self):
        """Loaded again, or something else: what came before says nothing about it, only when to try the line next."""
        self.seen = []  # (when, where the film in hand ends, where it plays)
        self.trial = None  # what a trial running finds, and how fast the film came before it
        self.bits = None  # of one second of the film
        self.renewed = None  # when a faster line was found, while no more has come since

    def look(self, mpv, pos, url):
        """url: the address that is played, None where there is none to try. Whether to load it again now: a new connection
        is much faster, but this one could not be cut and the film in hand is nearly over."""
        now = time.monotonic()
        if not url or not url.startswith("http") or pos is None:
            self.seen = []
            return False
        if self.seen and now - self.seen[-1][0] < 0.9:
            return False
        cache = mpv.get("demuxer-cache-state") or {}
        left = mpv.get("demuxer-cache-duration")
        speed = mpv.get("speed") or 1
        if left is None or cache.get("eof") or cache.get("idle"):  # all of it there, or as much as is held
            self.seen, self.trial, self.renewed, self.pause, self.slow = [], None, None, AGAIN, False
            return False
        end = pos + left
        if self.seen:
            then, had, was = self.seen[-1]
            if end < had - 1 or not -1 < pos - was < (now - then) * speed + 3:  # jumped: another place, another time
                self.seen = []
        self.seen.append((now, end, pos))
        while len(self.seen) > 2 and now - self.seen[1][0] >= WINDOW:
            self.seen.pop(0)
        if left > 2 and cache.get("fw-bytes") and not self.trial:
            self.bits = cache["fw-bytes"] * 8 / left
        since, first = self.seen[0][:2]
        if now - since < WINDOW:
            return False
        rate = (end - first) / (now - since)  # seconds of film a second
        if rate >= TOO_SLOW * speed:
            self.trial, self.renewed, self.slow = None, None, False
            return False
        if self.renewed and now - self.renewed > WINDOW and left < HAND * speed and not mpv.props.get("pause"):
            return True
        if self.trial and self.trial[0]:
            (found,), before = self.trial
            self.trial = None
            return self.judge(mpv, url, found, max(before, rate), left, speed)
        if not self.trial and now >= self.next:
            size, length = mpv.get("file-size"), mpv.get("duration")
            if size and length:
                self.bits = size * 8 / length
            if self.bits:
                line = []
                self.trial = line, rate
                enough = self.bits * speed * BETTER
                at = int(max(0, min(end / length, 0.95) * size)) if size and length else 0
                threading.Thread(target=lambda: line.append(measure_bandwidth(url, enough=enough, at=at)), daemon=True).start()
        return False

    def judge(self, mpv, url, found, rate, left, speed):
        now = time.monotonic()
        if not found:  # the server is away: tried again soon, it may be back while there is film left
            self.next = now + AGAIN / 2
            return False
        self.next, self.pause = now + self.pause, min(2 * self.pause, AGAIN_MAX)
        comes = f"{rate * self.bits / 1e6:.1f} of {speed * self.bits / 1e6:.1f} Mbit/s, {left:.0f} s in hand"
        self.slow = found < max(BETTER * rate, WORTH * speed) * self.bits
        if self.slow:
            print(f"The stream comes slowly ({comes}), as the line does ({found / 1e6:.1f})", file=sys.stderr)
            return False
        parts = urllib.parse.urlsplit(url)
        cut = drop_connections(mpv.get("pid"), parts.port or (443 if parts.scheme == "https" else 80))
        print(f"The stream comes slowly ({comes}), another connection is faster ({found / 1e6:.1f}): "
              f"{'made anew' if cut else 'loaded again when that is over'}", file=sys.stderr)
        self.seen = self.seen[-1:] if cut else self.seen
        self.renewed = now if cut else now - WINDOW - 1
        return not cut and left < HAND * speed and not mpv.props.get("pause")


