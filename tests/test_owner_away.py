"""主持人暫時在別間：他負責的那間裡叫他的訊息照樣送到（core.pending）。送出後要記在訊息所在的那間，不是他人在的那間。"""
import importlib.util
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from rooms import cli, dispatch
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
        self.assertIn(f"【房間 房（{self.room}）｜來自 主持】〔不是你現在所在的房，回這間要帶 room_id={self.room}〕@工人 主持的事", sent[0])
        self.assertIn(f'room_id="{self.room}"', sent[0])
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

    def test_refused_relay_tells_him_which_room_to_answer(self):
        """被拒收時交回他自己改寫：人在別間，要帶那間的房號才回得到找他的人。"""
        got = self.away("s-claude")
        with mock.patch.object(self.core, "screen_rights", side_effect=[RoomError("判官的理由", 422), None]):
            self.turn(got, {"type": "result", "result": "結果"})
        self.assertEqual(self.runs, 2)
        prompt = self.inputs.call_args.kwargs["input"]
        self.assertIn("判官的理由", prompt)
        self.assertIn(f"--room {self.room}", prompt)

    def test_prompt_says_where_he_can_speak(self):
        self.turn(self.away("s-claude"), {"type": "result", "result": "好"})
        prompt = self.inputs.call_args.kwargs["input"]
        self.assertIn(f"【房間 房（{self.room}）｜來自 工人】〔不是你現在所在的房，回這間要加 --room {self.room}〕", prompt)
        self.assertIn(f"你現在人在 他現在在的房（{self.home}），同時是 房（{self.room}）的", prompt)
        self.assertIn("兩間都能發言、看紀錄", prompt)


class OwnRoomTest(OwnerAwayBase):
    """人在別間的負責人，在自己負責的那間照樣能發言、附檔、看紀錄；其他房照舊只能在所在的那間。"""

    def setUp(self):
        super().setUp()
        self.away("s-claude")

    def do(self, method, sub, who="s-claude", room=None, **body):
        return dispatch.call(method, f"/api/rooms/{room or self.room}{sub}", **body, **{"as": who})

    def test_owner_posts_attaches_and_reads(self):
        rel = self.do("POST", "/upload", name="交件.md", data="5aW9")
        got = self.do("POST", "/post", text="@工人 收到", files=[rel])
        self.assertEqual((got["room_id"], got["wake"], got["files"][0]["name"]), (self.room, ["s-cx"], "交件.md"))
        self.assertEqual(self.do("GET", "/history", since=self.asked)[-1]["text"], "@工人 收到")
        self.assertEqual(self.core.state["agents"]["s-claude"]["room_id"], self.home)          # 人沒有被移過去

    def test_naming_him_counts_even_with_someone_else_named(self):
        self.core.listen("s-claude", wait=0)
        self.core.register("s-two", "codex", "二號")
        self.core.move("s-two", "s-two", self.room)
        for sender, text, wake in (("s-cx", "@主持 @二號 一起看", ["s-claude", "s-two"]), (USER, "@主持 @二號 一起看", ["s-claude", "s-two"]),
                                   ("s-cx", "@主持 看一下", ["s-claude"]), (USER, "@主持 看一下", ["s-claude"]),
                                   ("s-cx", "@二號 看一下", ["s-two"])):
            got = self.core.post(sender, self.room, text)
            self.assertEqual(sorted(got["wake"]), wake, (sender, text))
            self.assertEqual("s-claude" in got["mentions"], "@主持" in text)

    def test_task_actions_reach_him_while_away(self):
        def woken():
            got = self.core.listen("s-claude", wait=0, triggers_only=True)["events"]
            return [(e["room_id"], e["action"]) for e in got if e["type"] == "task"]
        self.core.listen("s-claude", wait=0)
        task = self.core.create_task("s-claude", self.room, "做這個", "做完")          # 檢查者沒指定：就是負責人
        self.core.claim("s-cx", task["id"])
        self.assertEqual(woken(), [])                                              # 領走只是記錄，照舊不叫
        self.core.submit("s-cx", task["id"], "交了")
        self.assertEqual(woken(), [(self.room, "submit")])
        mine = self.core.create_task(USER, self.room, "他自己做的", "做完", USER)
        self.core.claim("s-claude", mine["id"])
        self.core.submit("s-claude", mine["id"], "交了")
        self.core.close_task(USER, mine["id"], "achieved", "好")
        self.assertEqual(woken(), [(self.room, "achieved")])                       # 他是做的人：結案也叫得到

    def test_task_actions_reach_a_global_verifier_but_not_someone_who_left(self):
        self.core.set_global(USER, "s-new", "maintainer")
        task = self.core.create_task("s-claude", self.room, "給維修看", "做完", "s-new")
        self.core.claim("s-cx", task["id"])
        self.core.submit("s-cx", task["id"], "交了")
        self.assertEqual(self.core.events[self.room][-1]["wake"], ["s-new"])
        self.core.move("s-cx", "s-cx", self.home)                                  # 一般成員離開了：那間的事送不到他手上
        self.core.close_task("s-new", task["id"], "achieved", "好")
        self.assertEqual(self.core.events[self.room][-1]["wake"], [])

    def test_everyone_else_still_only_where_they_are(self):
        self.core.register("s-x", "codex", "路人")
        for who in ("s-new", "s-x"):
            for method, sub, body in (("POST", "/post", {"text": "x"}), ("GET", "/history", {}), ("GET", "/files", {}),
                                      ("POST", "/upload", {"name": "a.md", "data": "5aW9"})):
                with self.assertRaises(dispatch.Refused, msg=(who, sub)):
                    self.do(method, sub, who, **body)
        third = self.core.create_room(USER, "跟他無關的房")["room_id"]
        with self.assertRaises(dispatch.Refused):                                  # 負責人也只多自己負責的那一間
            self.do("POST", "/post", room=third, text="x")

    def test_stepping_down_closes_it(self):
        self.core.set_owner(USER, self.room, USER)
        with self.assertRaises(dispatch.Refused):
            self.do("POST", "/post", text="x")
        with self.assertRaises(dispatch.Refused):
            self.do("GET", "/history")

    def test_current_room_is_still_where_he_sits(self):
        self.assertEqual([r["room_id"] for r in self.core.list_rooms("s-claude")], [self.home, self.room])
        self.assertEqual(cli.current_room("s-claude"), self.home)
        spec = importlib.util.spec_from_file_location("rooms_mcp", os.path.join(dispatch.ROOT, "adapters", "mcp", "server.py"))
        mcp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mcp)
        with mock.patch.dict(os.environ, {"ROOMS_URL": cli.BASE}):
            self.assertEqual(mcp.current_room("s-claude"), self.home)
            mcp.invoke("room_say", {"session": "s-claude", "room_id": self.room, "text": "從 MCP 回"})
        self.assertEqual(self.core.events[self.room][-1]["text"], "從 MCP 回")

    def test_hook_marks_the_other_room(self):
        env = mock.patch.dict(os.environ, {"ROOMS_DISPATCHED": ""})                # 在背景成員裡跑測試時也一樣
        env.start()
        self.addCleanup(env.stop)
        text = self.run_hook("s-claude", "UserPromptSubmit")
        self.assertIn(f"【房間 房（{self.room}）｜來自 工人】〔不是你現在所在的房，回這間要加 --room {self.room}〕", text)
        self.assertIn("兩間都能發言、看紀錄", text)
        self.assertNotIn("兩間都能發言", self.run_hook("s-new", "UserPromptSubmit"))

    def test_remote_owner_follows_the_same_rule(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core, remote=True))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def post(who):
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/api/rooms/{self.room}/post", method="POST",
                                         data=json.dumps({"text": "遠端回"}).encode(), headers={"Authorization": "Bearer k"})
            with mock.patch.object(self.core, "identity_for_key", return_value=who), urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status
        self.assertEqual(post("s-claude"), 200)
        with self.assertRaises(urllib.error.HTTPError) as refused:
            post("s-new")
        self.assertEqual(refused.exception.code, 403)


if __name__ == "__main__":
    unittest.main()
