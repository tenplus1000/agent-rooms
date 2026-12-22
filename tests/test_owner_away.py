"""主持人暫時在別間：他負責的那間裡叫他的訊息照樣送到（core.pending）。送出後要記在訊息所在的那間，不是他人在的那間。"""
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from rooms import dispatch
from rooms.core import USER, RoomError
from rooms.server import make_handler
from tests.test_delivery import LiveServer


class OwnerAwayBase(LiveServer):
    """s-cx、s-claude 都負責 self.room 以外的一間：人在 R2（別人的房），負責的 R1 裡有人找他。"""

    def away(self, who):
        other = "s-claude" if who == "s-cx" else "s-cx"
        self.home = self.core.create_room(USER, "他現在在的房")["room_id"]
        self.core.set_owner(USER, self.room, who)
        self.core.move(who, who, self.home)
        self.core.listen(who, wait=0)
        for i in range(8):                                    # 負責的那間訊息比較多：編號比他人在的那間大
            self.core.post(other, self.room, f"背景 {i}")
        self.core.listen(who, wait=0)
        self.asked = self.core.post(other, self.room, f"@{self.core.name_of(who)} 主持的事")["seq"]
        self.core.register("s-new", "codex", "同房的人")
        self.core.move("s-new", "s-new", self.home)
        return self.core.listen(who, wait=0, triggers_only=True, consume=False)

    def after(self, who):
        cursor = self.core.state["agents"][who]["cursor"]
        self.assertEqual(self.core.listen(who, wait=0, triggers_only=True, consume=False)["events"], [], "送過的不該再送")
        self.assertGreaterEqual(cursor[self.room], self.asked)
        self.assertLessEqual(cursor[self.home], len(self.core.events[self.home]), "他人在的那間不能被推過頭")
        late = self.core.post("s-new", self.home, f"@{self.core.name_of(who)} 這間的事")["seq"]
        got = self.core.listen(who, wait=0, triggers_only=True, consume=False)["events"]
        self.assertIn((self.home, late), [(e["room_id"], e["seq"]) for e in got], "他人在的那間之後找他的不能漏")


class CodexTest(OwnerAwayBase):
    def test_delivered_once_and_acked_where_it_was_said(self):
        got = self.away("s-cx")
        sent = []

        def adapter(kind, sock, request):
            if request["method"] == "thread/state":
                return {"threadRuntimeStatus": {"type": "idle"}}, None
            sent.append(request["params"]["input"][0]["text"])
            return {"turn": {"id": "t"}}, None
        with mock.patch.object(dispatch, "locate", return_value=("cli", "/s", "x")), mock.patch.object(dispatch, "adapter", adapter), \
                mock.patch.object(dispatch.time, "sleep"), mock.patch.object(dispatch, "user_active", return_value=0), \
                mock.patch.object(dispatch, "edit_blocked", return_value=False), mock.patch.object(dispatch, "codex_member", return_value={}):
            dispatch.Worker("s-cx").deliver(*dispatch.batch_of(got))
        self.assertIn(f"（{self.room}）｜來自 主持】@工人 主持的事", sent[0])
        self.after("s-cx")


class BackgroundClaudeTest(OwnerAwayBase):
    def turn(self, got, out, code=0):
        proc = mock.Mock(returncode=code, pid=1)
        proc.communicate.return_value = (json.dumps(out), "")
        self.inputs = proc.communicate
        with tempfile.TemporaryDirectory() as d, mock.patch.object(dispatch, "CLAUDE_MEMBERS", d), \
                mock.patch.object(dispatch, "claude_member", return_value={"home": d, "cwd": d, "mode": "auto", "account": "a", "started": True}), \
                mock.patch.object(dispatch, "prepare_resume"), mock.patch.object(dispatch, "claude_transcript_path", return_value=None), \
                mock.patch.object(dispatch.subprocess, "Popen", return_value=proc) as popen:
            dispatch.HeadlessClaudeWorker("s-claude").turn(*dispatch.batch_of(got))
            self.runs = popen.call_count

    def test_delivered_once_and_acked_where_it_was_said(self):
        self.turn(self.away("s-claude"), {"type": "result", "result": "處理好了"})
        self.after("s-claude")

    def test_quota_puts_it_back_in_the_right_room(self):
        got = self.away("s-claude")
        self.turn(got, {"type": "result", "is_error": True, "result": "You've hit your session limit"}, 1)
        again = self.core.listen("s-claude", wait=0, triggers_only=True, consume=False)
        self.assertEqual([(e["room_id"], e["seq"]) for e in again["events"]], [(e["room_id"], e["seq"]) for e in got["events"]])

    def said(self, room):
        return [e["text"] for e in self.core.events[room] if e["type"] == "post" and e["from"] == "s-claude"]

    def test_silent_turn_is_relayed_to_the_room_that_asked(self):
        self.turn(self.away("s-claude"), {"type": "result", "result": "處理好了"})
        self.assertEqual(len(self.said(self.room)), 1)
        self.assertTrue(self.said(self.room)[0].startswith("@工人 "))
        self.assertIn("處理好了", self.said(self.room)[0])
        self.assertEqual(self.core.events[self.room][-1]["wake"], ["s-cx"])        # 叫醒找他的人
        self.assertEqual(self.said(self.home), [])                                 # 他人在的那間沒人找他，不貼

    def test_batch_across_rooms_answers_each_room_that_asked(self):
        self.away("s-claude")
        self.core.post("s-new", self.home, "@主持 這間也有事")
        got = self.core.listen("s-claude", wait=0, triggers_only=True, consume=False)
        self.turn(got, {"type": "result", "result": "兩邊都好了"})
        self.assertEqual([t.split()[0] for t in self.said(self.room)], ["@工人"])
        self.assertEqual([t.split()[0] for t in self.said(self.home)], ["@同房的人"])

    def test_speaking_where_he_sits_does_not_answer_the_other_room(self):
        self.away("s-claude")
        self.core.post("s-new", self.home, "@主持 這間也有事")
        got = self.core.listen("s-claude", wait=0, triggers_only=True, consume=False)
        real = dispatch.HeadlessClaudeWorker.dm_done

        def spoke_here(worker, *a, **k):                                           # 那一輪裡他自己在所在的房回了
            self.core.post("s-claude", self.home, "@同房的人 好了")
            return real(worker, *a, **k)
        with mock.patch.object(dispatch.HeadlessClaudeWorker, "dm_done", spoke_here):
            self.turn(got, {"type": "result", "result": "都好了"})
        self.assertEqual(self.said(self.home), ["@同房的人 好了"])
        self.assertEqual(len(self.said(self.room)), 1)

    def test_moved_away_in_the_middle_of_the_turn(self):
        self.core.post("s-cx", self.room, "@主持 做這個")
        self.core.post("s-cx", self.room, "@all 補一句")
        self.core._emit(self.room, "whiteboard", "s-cx", chars=1)                  # 這一批最後一則不是叫他的
        got = self.core.listen("s-claude", wait=0, triggers_only=True, consume=False)
        self.home = self.core.create_room(USER, "別間")["room_id"]
        real = dispatch.HeadlessClaudeWorker.dm_done

        def moved(worker, *a, **k):
            self.core.move(USER, "s-claude", self.home)
            return real(worker, *a, **k)
        with mock.patch.object(dispatch.HeadlessClaudeWorker, "dm_done", moved):
            self.turn(got, {"type": "result", "result": "做好了"})
        self.assertEqual(len(self.said(self.room)), 1)
        self.assertEqual(self.said(self.home), [])

    def test_refused_relay_is_rewritten_and_relayed_again(self):
        """他去不了那間 say：被拒收時請他把改好的內容當最後的輸出，再代貼一次；補的那一輪又被拒就停。"""
        got = self.away("s-claude")
        with mock.patch.object(self.core, "screen_rights", side_effect=[RoomError("判官的理由", 422), None]):
            self.turn(got, {"type": "result", "result": "結果"})
        self.assertEqual(self.runs, 2)
        prompt = self.inputs.call_args.kwargs["input"]
        self.assertIn("判官的理由", prompt)
        self.assertIn(self.room, prompt)
        self.assertIn("不能用 room say", prompt)
        self.assertEqual(len(self.said(self.room)), 1)

    def test_only_the_relay_may_post_there_not_the_member(self):
        got = self.away("s-claude")
        path = f"/api/rooms/{self.room}"
        me = {"as": "s-claude"}
        with self.assertRaises(dispatch.Refused):                                  # 還沒送到他手上：不能代貼
            dispatch.call("POST", path + "/post", text="x", relay=self.asked, **me)
        self.turn(got, {"type": "result", "result": ""})
        with self.assertRaises(dispatch.Refused):                                  # 他本人發言：照舊擋
            dispatch.call("POST", path + "/post", text="x", **me)
        with self.assertRaises(dispatch.Refused):                                  # 紀錄也照舊看不到
            dispatch.call("GET", path + "/history", **me)
        self.assertEqual(dispatch.call("GET", path + "/spoke", since=self.asked, **me), {"spoke": False})
        with self.assertRaises(dispatch.Refused):                                  # 不是他負責的房
            dispatch.call("POST", path + "/post", text="x", relay=self.asked, **{"as": "s-new"})

    def test_remote_member_cannot_claim_a_relay(self):
        self.turn(self.away("s-claude"), {"type": "result", "result": ""})
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core, remote=True))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with mock.patch.object(self.core, "identity_for_key", return_value="s-claude"):
            for method, sub, body in (("POST", "post", {"text": "x", "relay": self.asked}), ("GET", f"spoke?since={self.asked}", None)):
                req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/api/rooms/{self.room}/{sub}", method=method,
                                             data=json.dumps(body).encode() if body else None, headers={"Authorization": "Bearer k"})
                with self.assertRaises(urllib.error.HTTPError) as refused:
                    urllib.request.urlopen(req, timeout=10)
                self.assertEqual(refused.exception.code, 403)
        self.assertEqual(self.said(self.room), [])


if __name__ == "__main__":
    unittest.main()
