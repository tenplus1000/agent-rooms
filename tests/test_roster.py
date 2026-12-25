"""網頁用的精簡總覽：下線的只送人數，名單另外要；沒說要精簡的（指令、hook、轉送程式）照舊拿到每一個人。"""
import json
import tempfile
import threading
import unittest
import urllib.parse
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

from rooms.core import USER, Core
from rooms.server import make_handler


class RosterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.core = Core(tmp.name)
        for sid in ("boss", "on", "gone", "loose", "shelf", "chat", "keeper"):
            self.core.register(sid, "claude", "名" + sid)
        self.rid = self.core.create_room(USER, "第一間")["room_id"]
        for sid in ("boss", "on", "gone", "chat"):
            self.core.move(USER, sid, self.rid)
        self.core.set_owner(USER, self.rid, "boss")
        self.core.open_dm(USER, "chat")
        self.core.set_global(USER, "keeper", "maintainer")
        for sid in ("boss", "gone", "loose", "shelf", "chat", "keeper"):
            self.core.set_off(USER, sid, True, "做完了")
        self.core.shelve(USER, "shelf", True)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core))
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.port = server.server_port

    def get(self, path, tag=None, **query):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", path + "?" + urllib.parse.urlencode({"as": USER, **query}), headers={"If-None-Match": tag} if tag else {})
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, resp.getheader("ETag"), json.loads(body)["result"] if body else None

    def names(self, rows):
        return sorted(a["session"] for a in rows)

    def test_full_overview_still_has_everyone(self):
        view = self.get("/api/overview")[2]
        self.assertEqual(len(view["agents"]), 7)
        self.assertNotIn("away", view)
        self.assertEqual(len(view["rooms"][0]["members"]), 4)

    def test_slim_keeps_what_the_page_draws_and_counts_the_rest(self):
        view = self.get("/api/overview", slim=1)[2]
        # 負責人、私訊過的、全域角色下線了照樣要畫
        self.assertEqual(self.names(view["agents"]), ["boss", "chat", "keeper", "on"])
        room = next(r for r in view["rooms"] if r["room_id"] == self.rid)
        self.assertEqual(self.names(room["members"]), ["boss", "chat", "on"])
        self.assertEqual(room["away"]["n"], 1)
        self.assertEqual((view["away"]["n"], view["away"]["shelved"]), (3, 1))

    def test_offline_list_by_room_and_by_session(self):
        self.assertEqual(self.names(self.get("/api/offline")[2]), ["gone", "loose", "shelf"])
        rows = self.get("/api/offline", room=self.rid)[2]
        self.assertEqual([(a["name"], a["room_id"], a["off"]) for a in rows], [("名gone", self.rid, True)])
        self.assertEqual(self.names(self.get("/api/offline", sids="loose,on,nobody")[2]), ["loose"])

    def test_etag_and_fingerprint(self):
        status, tag, view = self.get("/api/overview", slim=1)
        self.assertEqual((status, self.get("/api/overview", tag, slim=1)[0]), (200, 304))
        self.assertNotEqual(tag, self.get("/api/overview")[1])
        self.core.set_role(USER, "gone", "整理標註")               # 下線的人改了：人數一樣，指紋要變
        status, _, new = self.get("/api/overview", tag, slim=1)
        self.assertEqual((status, new["away"]["n"]), (200, 3))
        self.assertNotEqual(new["away"]["rev"], view["away"]["rev"])
        room = lambda v: next(r for r in v["rooms"] if r["room_id"] == self.rid)["away"]["rev"]
        self.assertNotEqual(room(new), room(view))
        self.core.set_off(USER, "gone", False)
        self.assertIn("gone", self.names(self.get("/api/overview", slim=1)[2]["agents"]))

    def test_judge_text_stays_in_the_core(self):
        hint = {"key": "k", "at": 1, "state": "判官看過的原文", "done": .9, "pending": .1, "suggest": True, "why": "交件了"}
        self.core.state["agents"]["gone"]["shelve_hint"] = hint
        full = next(a for a in self.get("/api/overview")[2]["agents"] if a["session"] == "gone")["shelve_hint"]
        self.assertEqual(full, {k: v for k, v in hint.items() if k != "state"})     # 轉送程式靠 key 知道判過了
        row = self.get("/api/offline", sids="gone")[2][0]["shelve_hint"]
        self.assertEqual(row, {"suggest": True, "done": .9, "pending": .1, "why": "交件了"})
        self.assertEqual(hint["state"], "判官看過的原文")
        self.core.state["agents"]["gone"]["shelve_hint"] = dict(hint, suggest=False)
        self.assertEqual(self.get("/api/offline", sids="gone")[2][0]["shelve_hint"], {"suggest": False})


if __name__ == "__main__":
    unittest.main()
