"""mpv's JSON IPC: the client the players talk to mpv with, and texts for its on-screen messages."""
import json
import os
import socket
import sys
import time

MPV_HUNG = float(os.environ.get("KINO_MPV_HUNG", "60"))  # seconds without an answer after which mpv has hung for good


class Mpv:
    """Minimal client for mpv's JSON IPC; keeps any events that arrive in between
    and the latest value of every observed property."""

    previews = None  # the pictures for seeking of what plays in this mpv (trickplay.Previews)
    # whether this mpv still runs, set for the connection that watches a playback: no answer in time is no end then
    # (a computer that is busy, a sound server that is silent), it is waited for. Others get a TimeoutError.
    alive = None
    out = b""  # what the socket has not taken yet: sent before anything else, so that no command is ever cut in two
    done = waiting = ()  # commands sent with later(): those answered, and those not yet
    quitting = False  # told to quit

    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect(str(path))
        self.sock.settimeout(5)
        self.buf = b""
        self.rid = 0
        self.events = []
        self.props = {}

    def _message(self):
        """Read the next message from mpv; events are kept, everything else is returned."""
        while b"\n" not in self.buf:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise OSError("mpv exited")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        msg = json.loads(line.decode("utf-8", "replace"))  # a track's title may be in any encoding
        if msg.get("event") == "property-change":
            self.props[msg["name"]] = msg.get("data")
        if msg.get("request_id") in self.waiting and "event" not in msg:
            self.done = [*self.done, (self.waiting.pop(msg["request_id"]), msg.get("error") == "success")]
            return None
        if "event" in msg:
            if msg.get("event") == "client-message" and (msg.get("args") or [None])[0] == "kino-active":
                system.note_active()  # a key in the player (input.conf)
            self.events.append(msg)
            return None
        return msg

    def _send(self, args, **more):
        self.rid += 1
        self.out += json.dumps({"command": list(args), "request_id": self.rid, **more}).encode() + b"\n"
        since = time.monotonic()
        while self.out:
            try:
                self.out = self.out[self.sock.send(self.out):]
            except TimeoutError:
                self._no_answer(args, since)

    def command(self, *args):
        self.quitting = self.quitting or args[0] == "quit"
        since = time.monotonic()
        self._send(args)
        while True:
            try:
                msg = self._message()
            except TimeoutError:
                self._no_answer(args, since)
                continue
            if msg and msg.get("request_id") == self.rid:
                if time.monotonic() - since >= 5 and self.alive:
                    print(f"mpv answers again after {time.monotonic() - since:.0f} s", file=sys.stderr)
                return msg.get("data")

    def _no_answer(self, args, since):
        """Nothing within the socket's timeout. Returns to wait on while mpv runs, else raises."""
        if not self.alive:
            raise TimeoutError("mpv does not answer")
        if not self.alive():
            raise OSError("mpv exited")
        waited = time.monotonic() - since
        if waited < 10:  # once, after the first timeout
            # the command's name and the property's only: an address has the access to the server in it
            what = " ".join(str(a) for a in args[:2 if "property" in args[0] else 1])
            print(f"mpv has not answered for {waited:.0f} s ({what}), but runs: waiting for it", file=sys.stderr)
        if waited >= MPV_HUNG and not self._answers_others():
            raise OSError("mpv has hung")

    def _answers_others(self):
        """Whether mpv answers on a connection of its own: then it is only this one command that takes so long."""
        try:
            other = Mpv(self.sock.getpeername())
            try:
                other.get("pid")
            finally:
                other.close()
        except OSError:
            return False
        return True

    def later(self, then, *args):
        """A command that may take long (a subtitle file fetched over the network): sent without waiting for its
        answer; then(worked) is called by finish() once it has come."""
        self._send(args, **{"async": True})
        self.waiting = {**dict(self.waiting), self.rid: then}

    def finish(self):
        done, self.done = self.done, ()
        for then, worked in done:
            then(worked)

    def forget_later(self):
        """Another file is loaded: what was still to come for the one before says nothing about it."""
        self.done = self.waiting = ()

    def get(self, prop):
        return self.command("get_property", prop)

    def observe(self, *props):
        """Only the events Matinee needs: changes of these properties and messages from kino.lua."""
        self.command("disable_event", "all")
        self.command("enable_event", "property-change")
        self.command("enable_event", "client-message")
        for i, prop in enumerate(props, 1):
            self.command("observe_property", i, prop)

    def wait(self, timeout):
        """Wait up to `timeout` seconds for an event, so the end of a file or a key press is handled at once."""
        end = time.monotonic() + timeout
        try:
            while not self.events and not self.done:
                left = end - time.monotonic()
                if left <= 0:
                    return
                self.sock.settimeout(left)
                self._message()
        except (socket.timeout, TimeoutError):
            pass
        finally:
            self.sock.settimeout(5)

    def wait_event(self, name, timeout):
        """The first event of this name among those kept or arriving within `timeout` seconds, taken out of them;
        None if none comes."""
        end = time.monotonic() + timeout
        try:
            while True:
                for i, e in enumerate(self.events):
                    if e.get("event") == name:
                        return self.events.pop(i)
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self.sock.settimeout(left)
                self._message()
        except (socket.timeout, TimeoutError):
            return None
        finally:
            self.sock.settimeout(5)

    def close(self):
        self.sock.close()


def osd_text(text):
    """A text for mpv's on-screen messages: mpv expands ${...} in them, so an episode's name like
    "${stream-open-filename}" would put the stream's address with its key on the screen. "$$" is a plain "$"."""
    return text.replace("$", "$$")


# The parts after this one, loaded now that all of it is there: the next first, which loads the one after
# it the same way, so each finds the ones before it complete as it loads
from . import sleeping, system  # noqa: E402,F401
