"""The Android feed exposes push metadata, never chat history or an agent's stream."""
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from rooms import notifications
from rooms.core import Core, USER
from rooms.server import make_handler


class NotificationsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch.dict(os.environ, ROOMS_FCM_SERVICE_ACCOUNT=""):
            self.core = Core(tmp.name)
        self.core._push = False
        self.key = self.core.issue_key(USER, USER)["key"]
        self.core.register("agent", "claude", "Maple")
        self.member = self.core.issue_key(USER, "agent")["key"]
        self.room = self.core.create_room(USER, "Garden", owner="agent")["room_id"]
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core, remote=True))
        self.addr = server.server_address
        threading.Thread(target=server.serve_forever, args=(.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def open(self, key, status=200, last_id=None, query=""):
        conn = http.client.HTTPConnection(*self.addr, timeout=3)
        self.addCleanup(conn.close)
        headers = {"Authorization": "Bearer " + key} if key else {}
        if last_id:
            headers["Last-Event-ID"] = last_id
        conn.request("GET", "/api/notifications" + query, headers=headers)
        response = conn.getresponse()
        self.addCleanup(response.close)
        self.assertEqual(response.status, status)
        if status != 200:
            response.read()
        if status == 200:
            self.assertEqual(response.getheader("Content-Type").split(";")[0], "text/event-stream")
            self.assertEqual(response.readline(), b": connected\n")
            cursor = response.readline().decode().strip().removeprefix("id: ")
            self.assertEqual(response.readline(), b"\n")
            return response, cursor

    def test_only_user_key(self):
        self.open("", 401, query="?as=" + USER)
        self.open(self.member, 403)
        for heartbeat in ("0", "16", "bad"):
            self.open(self.key, 400, query="?heartbeat=" + heartbeat)

    def test_live_metadata_replay_and_revoke(self):
        self.core._push_user("paused", self.room, "agent")
        stream, first = self.open(self.key, query="?heartbeat=1")
        self.core._push_post(self.room, "agent", [USER], False, False)
        event_id, data = stream.readline(), stream.readline()
        self.assertEqual(stream.readline(), b"\n")
        self.assertEqual(json.loads(data.removeprefix(b"data: ")),
                         self.core.push_message("mention", self.room, "agent"))
        replay, _ = self.open(self.key, last_id=first)
        self.assertEqual(replay.readline(), event_id)
        self.assertEqual(replay.readline(), data)
        self.core.revoke_keys(USER, USER)
        self.core._push_user("paused", self.room, "agent")
        self.assertEqual(stream.readline(), b"")

    def test_text_only_for_the_phone_that_asked(self):
        plain, _ = self.open(self.key)
        asked, _ = self.open(self.key, query="?text=1")
        self.core.post("agent", self.room, f"@{USER} fake secret")
        got = []
        for stream in (plain, asked):
            stream.readline()
            got.append(json.loads(stream.readline().removeprefix(b"data: ")))
        self.assertNotIn("text", got[0])
        self.assertNotIn("fake secret", json.dumps(got[0]))
        self.assertTrue(got[1]["text"].endswith(f"@{USER} fake secret"))

    PHONE = "Dalvik/2.1.0 (Linux; U; Android 15; SM-A546E Build/AP3A.240905.015.A2)"

    def lines(self, count):
        path = self.core.data / "notifications.log"
        for _ in range(100):
            rows = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
            if len(rows) >= count:
                return rows
            time.sleep(.03)
        self.fail(f"expected {count} lines, got {rows}")

    def post(self, key, body):
        conn = http.client.HTTPConnection(*self.addr, timeout=3)
        self.addCleanup(conn.close)
        conn.request("POST", "/api/push/seen", json.dumps(body), {
            "Authorization": "Bearer " + key, "Content-Type": "application/json", "User-Agent": self.PHONE})
        response = conn.getresponse()
        return response.status, json.loads(response.read()).get("result")

    def test_log_tells_connected_sent_seen_and_disconnected(self):
        conn = http.client.HTTPConnection(*self.addr, timeout=3)
        conn.request("GET", "/api/notifications?heartbeat=1",
                     headers={"Authorization": "Bearer " + self.key, "User-Agent": self.PHONE})
        stream = conn.getresponse()
        for _ in range(3):
            stream.readline()
        self.assertRegex(self.lines(1)[0], r"^\S+[+-]\d{4} #1 connected Android 15; SM-A546E heartbeat=1m$")
        self.core._push_user("mention", self.room, "agent")
        event = stream.readline().decode().strip().removeprefix("id: ")
        self.assertRegex(self.lines(2)[1], r" #1 sent alert 1$")
        self.assertEqual(self.post(self.key, {"id": event, "shown": True, "slept": 31, "screen": False, "awake": True}),
                         (200, {"logged": True}))
        self.assertRegex(self.lines(3)[2],
                         r" alert 1 shown by Android 15; SM-A546E after \d+\.\ds \(CPU slept 31s, screen off, kept awake\)$")
        self.assertEqual(self.post(self.key, {"id": "bad\nline-1"}), (200, {"logged": False}))
        self.assertEqual(self.post(self.member, {"id": event})[0], 403)
        stream.close()
        conn.close()
        self.core._push_user("paused", self.room, "agent")       # wakes the feed, which then notices the closed socket
        self.assertRegex(self.lines(4)[3], r" #1 disconnected after \d+s: ")
        text = "\n".join(self.lines(4))
        for private in (self.key, self.room, "Garden", "Maple"):
            self.assertNotIn(private, text)

    def test_log_is_bounded(self):
        with patch.object(notifications, "LOG_BYTES", 200):
            for _ in range(20):
                self.core.notifications.log("#1", "connected")
        old = self.core.data / "notifications.log.1"
        self.assertLess(old.stat().st_size + (self.core.data / "notifications.log").stat().st_size, 600)

    def test_replay_is_bounded(self):
        feed = self.core.notifications
        start = feed.event_id(0)
        with patch.object(notifications.time, "monotonic", return_value=10):
            feed.publish({"room": "old"})
        with patch.object(notifications.time, "monotonic", return_value=200):
            self.assertEqual(feed.wait(feed.start(start), 0)[1], [])
            for n in range(40):
                feed.publish({"n": n})
            events = feed.wait(feed.start(start), 0)[1]
            self.assertEqual(len(events), notifications.MAX_REPLAY)
            self.assertEqual(events[-1][1]["n"], 39)
            self.assertEqual(feed.start(""), feed.seq)
            self.assertEqual(feed.start("previous-server-4"), feed.seq)
            self.assertEqual(feed.start(feed.event_id(39)), 39)
