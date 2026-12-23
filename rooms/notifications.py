"""Short, in-memory replay window for Android connections. No message text or disk log."""
import secrets
import threading
import time
from collections import deque

REPLAY_SECONDS = 180
MAX_REPLAY = 16
HEARTBEAT_MINUTES = 2


class Notifications:
    def __init__(self):
        self.changed = threading.Condition()
        self.recent = deque(maxlen=128)
        self.epoch = secrets.token_hex(8)
        self.seq = 0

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
