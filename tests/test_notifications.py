"""The Android feed exposes push metadata, never chat history or an agent's stream."""
import http.client
import json
import os
import tempfile
import threading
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
