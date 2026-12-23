"""Short, in-memory replay window for Android connections. The disk log has times and devices, never what a message says."""
import os
import re
import secrets
import threading
import time
from collections import deque

from rooms.handoff import MINUTES as CLIP_MINUTES

REPLAY_SECONDS = 180
MAX_REPLAY = 16
HEARTBEAT_MINUTES = 2
LOG_BYTES = 1_000_000
CLIP_WANTED_HOURS = 24     # a phone that was here this recently still counts: it may only have lost its network


def device_name(user_agent):
    """Android's default is "Dalvik/2.1.0 (Linux; U; Android 15; SM-A546E Build/…)": keep the version and model."""
    found = re.search(r"Android [^;)]*(?:; [^;)]*)?", user_agent or "")
    name = found[0].split(" Build/")[0] if found else user_agent or "?"
    return re.sub(r"[^ -~]", "?", name)[:60]


def for_device(message, text):
    """What one device gets. The excerpt of the message only leaves the core for a device that asked for it."""
    return message if text else {k: v for k, v in message.items() if k != "text"}


class Notifications:
    def __init__(self, log=None):
        self.log_path = log
        self.log_lock = threading.Lock()
        self.connections = 0
        self.changed = threading.Condition()
        self.recent = deque(maxlen=128)
        self.epoch = secrets.token_hex(8)
        self.seq = 0
        self.clip = None            # (seq, wall clock, text): what was last copied on the computer. Only the newest, only here
        self.clip_timer = None
        self.clip_readers = 0
        self.clip_seen = None

    # ── Clipboard sync, computer to phone (docs/mobile-app.md) ──

    def publish_clip(self, text):
        """Replaces the previous one. Gone after 10 minutes, like a handoff."""
        with self.changed:
            self.seq += 1
            seq = self.seq
            self.clip = (seq, time.time(), text)
            if self.clip_timer:
                self.clip_timer.cancel()
            self.clip_timer = threading.Timer(CLIP_MINUTES * 60, self._forget_clip, (seq,))
            self.clip_timer.daemon = True
            self.clip_timer.start()
            self.changed.notify_all()

    def _forget_clip(self, seq):
        with self.changed:
            if self.clip and self.clip[0] == seq:
                self.clip = None

    def clip_between(self, after, upto):
        """(seq, text) for a phone that has not had it yet. Newer than upto waits for the next round. The wall clock counts too: timers stop while a computer sleeps."""
        with self.changed:
            if self.clip and after < self.clip[0] <= upto and time.time() - self.clip[1] < CLIP_MINUTES * 60:
                return self.clip[0], self.clip[2]
            return None

    def clip_reader(self, change):
        with self.changed:
            self.clip_readers += change
            self.clip_seen = time.time()

    def clip_wanted(self):
        """The computer only watches its clipboard while a phone takes part."""
        with self.changed:
            return self.clip_readers > 0 or (self.clip_seen is not None
                                             and time.time() - self.clip_seen < CLIP_WANTED_HOURS * 3600)

    def log(self, connection, what):
        """One line per connect, alert sent, alert seen and disconnect: tells a dropped connection from a sleeping phone."""
        if not self.log_path:
            return
        line = f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {connection} {what}\n"
        try:
            with self.log_lock:
                if self.log_path.exists() and self.log_path.stat().st_size > LOG_BYTES:
                    os.replace(self.log_path, self.log_path.with_suffix(".log.1"))
                with open(self.log_path, "a", encoding="utf-8") as out:
                    out.write(line)
        except OSError:
            pass

    def connected(self, device, heartbeat, resumed):
        with self.log_lock:
            self.connections += 1
            connection = f"#{self.connections}"
        self.log(connection, f"connected {device} heartbeat={heartbeat}m" + (" resumed" if resumed else ""))
        return connection

    def seen(self, event_id, device, report):
        """The phone reports each alert it has handled, so a late one can be told from a lost one."""
        prefix, _, number = event_id.partition("-")
        if prefix != self.epoch or not re.fullmatch(r"[0-9]{1,18}", number):
            return False
        with self.changed:
            sent = next((at for n, at, _ in self.recent if n == int(number)), None)
        if sent is None:
            return False
        slept = report.get("slept")
        state = [f"CPU slept {slept}s"] if type(slept) is int and 0 <= slept < 10**6 else []
        state += [words[report[key]] for key, words in (("screen", ("screen off", "screen on")),
                                                      ("awake", ("may sleep", "kept awake"))) if type(report.get(key)) is bool]
        self.log(f"alert {number}", ("shown" if report.get("shown") is True else "not shown") +
                 f" by {device} after {time.monotonic() - sent:.1f}s" + (f" ({', '.join(state)})" if state else ""))
        return True

    def publish(self, message):
        with self.changed:
            self.seq += 1
            self.recent.append((self.seq, time.monotonic(), message))
            self.changed.notify_all()

    def event_id(self, seq):
        return f"{self.epoch}-{seq}"

    def start(self, last_id):
        """No ID (fresh connection), invalid ID or new server process: start from now."""
        with self.changed:
            prefix, _, number = last_id.partition("-")
            if prefix == self.epoch and len(number) <= 18 and number.isascii() and number.isdigit():
                return min(int(number), self.seq)
            return self.seq

    def wait(self, after, timeout):
        with self.changed:
            self.changed.wait_for(lambda: self.seq > after, timeout=timeout)
            cutoff = time.monotonic() - REPLAY_SECONDS
            events = [(n, event) for n, at, event in self.recent if n > after and at >= cutoff]
            return self.seq, events[-MAX_REPLAY:]
