"""總覽保留舊 JSON，條件式讀取要能看見未存檔及隨時間變化的狀態。"""
import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from rooms.core import Core, ONLINE_SECONDS, USER
from rooms.server import make_handler


class OverviewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.core = Core(tmp.name)
        self.core.register("s1", "codex", "甲")
        self.core.register("s2", "claude", "乙")
        self.rid = self.core.create_room(USER, "第一間")["room_id"]
        for sid in ("s2", "s1"):
            self.core.move(USER, sid, self.rid)

    def test_activity_and_order(self):
        c = self.core
        other = c.create_room(USER, "第二間")["room_id"]
        c.post("s1", self.rid, "一")
        c.post("s2", self.rid, "二")
        c.post("s1", self.rid, "三")
        c.post(USER, self.rid, "四")
        c.move(USER, "s1", other)
        c.post("s1", other, "不列入第一間")
        c.move(USER, "s1", self.rid)
        for _ in range(2):
            tid = c.create_task(USER, self.rid, "整理", "完整")["id"]
            c.claim("s1", tid)
            c.submit("s1", tid, "完成")
        # 歷史裡同一任務有多次 submit 也只算一次。
        task = c.state["tasks"][tid]
        task["history"].append(dict(task["history"][-1]))
        with patch.object(c, "_members", side_effect=AssertionError("總覽不應逐房重掃成員")):
            first, second = c.overview()["rooms"]
        self.assertEqual([m["session"] for m in first["members"]], ["s1", "s2"])
        self.assertEqual(first["members"][0]["did"], {"posts": 2, "submitted": ["T1", "T2"]})
        self.assertEqual(first["members"][1]["did"], {"posts": 1, "submitted": []})
        self.assertEqual(first["members"], c.room(USER, self.rid)["members"])
        self.assertEqual(second["members"], [])
        self.assertEqual([e["text"] for e in first["recent"]], ["二", "三", "四"])
        self.assertEqual(first["last_at"], c.events[self.rid][-1]["at"])

    def start(self, remote=False):
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core, remote=remote))
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.port = server.server_port

    def get(self, tag=None, key=None, path="/api/overview"):
        headers = {}
        if tag:
            headers["If-None-Match"] = tag
        if key:
            headers["Authorization"] = f"Bearer {key}"
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", path, headers=headers)
            response = conn.getresponse()
            body = response.read()
            if path == "/api/overview" and response.status in (200, 304):
                self.assertEqual(response.version, 11)
                self.assertEqual(response.getheader("Cache-Control"), "private, no-cache")
            if response.status == 304:
                self.assertEqual(body, b"")
                self.assertIsNone(response.getheader("Content-Length"))
            return response.status, response.getheader("ETag"), body
        finally:
            conn.close()

    def test_one_connection_serves_many_requests(self):
        """瀏覽器沿用同一條連線：200、304、別的入口、出錯的請求，連線都不斷。"""
        self.start()
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/api/overview")
        first = conn.getresponse()
        first.read()
        tag = first.getheader("ETag")
        sock = conn.sock
        for path, headers, want in (("/api/overview", {"If-None-Match": tag}, 304),
                                    ("/api/nope", {}, 404),
                                    ("/api/overview", {}, 200)):
            conn.request("GET", path, headers=headers)
            response = conn.getresponse()
            response.read()
            self.assertEqual(response.status, want)
            self.assertIs(conn.sock, sock)          # 沒有重開連線
        conn.request("POST", "/api/say", body=b"{bad json", headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        response.read()
        self.assertEqual(response.status, 400)
        conn.request("GET", "/api/overview", headers={"If-None-Match": tag})
        self.assertEqual(conn.getresponse().status, 304)
        self.assertIs(conn.sock, sock)

    def test_unchanged_and_changed(self):
        self.start()
        status, tag, body = self.get()
        self.assertEqual(status, 200)
        self.assertRegex(tag, r'^"[a-f0-9]{64}"$')
        self.assertEqual(json.loads(body), {"ok": True, "result": self.core.overview()})
        self.assertEqual(self.get(), (status, tag, body))
        for validator in (tag, '"old", W/' + tag, "*"):
            self.assertEqual(self.get(validator), (304, tag, b""))
        self.assertEqual(self.get('"other"'), (status, tag, body))
        self.assertEqual(self.get("*", path="/api/calendar")[:2], (200, None))
        self.core.post("s2", self.rid, "新消息")
        status, changed, new = self.get(tag)
        self.assertEqual(status, 200)
        self.assertNotEqual(changed, tag)
        self.assertEqual(json.loads(new)["result"]["rooms"][0]["recent"][-1]["text"], "新消息")
        self.assertEqual(self.get(changed), (304, changed, b""))

    def test_window_expiry_and_heartbeat(self):
        self.start()
        _, old, _ = self.get()
        with patch("rooms.core.time.time", return_value=1000) as clock:
            self.core.set_windows(["s1"])
            status, online, body = self.get(old)
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body)["result"]["agents"][0]["online"])
            self.assertEqual(self.get(online)[0], 304)
            clock.return_value += ONLINE_SECONDS
            status, expired, body = self.get(online)
            self.assertEqual(status, 200)
            self.assertFalse(json.loads(body)["result"]["rooms"][0]["members"][0]["online"])
            self.core.listen("s1", wait=0, consume=False, heartbeat=True)
            self.assertEqual(self.get(expired)[0], 200)

    def test_remote_checks_key_before_conditional_response(self):
        self.start(remote=True)
        key = self.core.issue_key(USER, USER)["key"]
        status, tag, body = self.get(key=key)
        self.assertEqual(status, 200)
        self.assertIs(json.loads(body)["result"]["remote"], True)          # 網頁靠它分入口，本機入口沒有這一欄
        self.assertNotIn("remote", self.core.overview(USER))
        self.assertEqual(self.get(tag, key), (304, tag, b""))
        self.core.revoke_keys(USER, USER)
        self.assertEqual(self.get(tag, key)[:2], (401, None))
