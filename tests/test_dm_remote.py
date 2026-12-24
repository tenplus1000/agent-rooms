"""使用者私訊雲端成員：三種接法（自己用鑰匙或簽章來讀、網址叫醒、Slack 轉送）送得進去、回答貼回私訊，不漏進房間。"""
import base64
import json
import os
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from rooms import cli, dispatch, i18n, server, slack
from rooms.core import USER, RoomError
from rooms.identity import USER_NAME
from tests import test_fire, test_sigauth, test_slack


def posts(core, room):
    return [(e["from"], e["text"]) for e in core.events[room] if e["type"] == "post"]


def view(core, session):
    return next(a for a in core.overview(USER)["agents"] if a["session"] == session)


class SignedMemberTest(test_sigauth.Remote):
    """自己連核心來讀的：用真的簽章請求走遠端入口。"""

    def setUp(self):
        super().setUp()
        self.core.add_pubkey(USER, "m1", test_sigauth.ssh_line(self.priv))
        self.core.register("s-a", "claude", "甲")
        self.room = self.core.create_room("s-a", "房")["room_id"]
        for sid in ("s-a", "m1"):
            self.core.move(sid, sid, self.room)
        self.core.listen("m1", wait=0)

    def signed(self, method, target, **body):
        raw = json.dumps(body).encode() if body else b""
        status, got = self.req(method, target, test_sigauth.sign(self.priv, method, target, raw), raw)
        return status, got.get("result", got.get("error"))

    def listen(self, consume=1):
        return self.signed("GET", f"/api/listen?session=m1&wait=0&triggers_only=1&consume={consume}")[1]

    def test_private_message_arrives_alone_and_the_answer_goes_back(self):
        self.core.post("s-a", self.room, "@遠端助理 房間的事")
        dm = self.core.open_dm(USER, "m1")["room_id"]
        self.core.post(USER, dm, "只跟你說")
        got = self.listen()
        self.assertEqual((got["room_id"], [e["room_id"] for e in got["events"]]), (dm, [dm]))   # 照 room_id 回就回對地方
        text = got["events"][0]["text"]
        self.assertIn("使用者私訊", text)
        self.assertIn(f"/api/rooms/{dm}/post", text)
        self.assertTrue(text.endswith("只跟你說"))
        self.assertEqual(posts(self.core, dm), [(USER, "只跟你說")])                               # 紀錄裡是原文
        self.assertEqual(view(self.core, "m1")["dm"]["state"], "answering")
        status, _ = self.signed("POST", f"/api/rooms/{dm}/post", text="收到")
        self.assertEqual(status, 200)
        self.assertEqual(posts(self.core, dm)[-1], ("m1", "收到"))
        self.assertEqual((view(self.core, "m1")["dm"]["state"], view(self.core, "m1")["dm"]["unread"]), ("", True))
        self.assertNotIn(("m1", "收到"), posts(self.core, self.room))
        self.assertEqual([e["text"] for e in self.listen()["events"] if e["type"] == "post"], ["@遠端助理 房間的事"])   # 房間的沒漏

    def test_answer_before_confirming_receipt(self):
        """先回、後 ack（常駐助手的習慣）：不會一直掛著等它回；回答途中使用者又傳的那則照樣算還沒收到。"""
        dm = self.core.open_dm(USER, "m1")["room_id"]
        first = self.core.post(USER, dm, "第一件")["seq"]
        self.listen(consume=0)
        self.core.post(USER, dm, "第二件")
        self.assertEqual(self.signed("POST", f"/api/rooms/{dm}/post", text="第一件好了")[0], 200)
        self.assertEqual(view(self.core, "m1")["dm"]["state"], "sent")
        self.signed("POST", "/api/ack", session="m1", room_id=dm, seq=first)
        self.assertEqual(view(self.core, "m1")["dm"]["waiting"], [])
        self.assertTrue(self.listen()["events"][0]["text"].endswith("第二件"))
        self.assertEqual(view(self.core, "m1")["dm"]["state"], "answering")

    def test_reply_context_in_remote_listen(self):
        dm = self.core.open_dm(USER, "m1")["room_id"]
        source = self.core.post(USER, dm, "第一題")
        self.listen()
        self.core.post(USER, dm, "再補充", reply_to=source["seq"])
        event = self.listen()["events"][0]
        self.assertIn(f"回覆 #{source['seq']}：", event["text"])
        self.assertIn("第一題", event["text"])
        self.assertTrue(event["text"].endswith("再補充"))
        self.assertEqual(posts(self.core, dm)[-1], (USER, "再補充"))

    def test_can_answer_but_not_start(self):
        self.assertEqual(self.signed("POST", "/api/dm", session="m1")[0], 403)
        dm = self.core.open_dm(USER, "m1")["room_id"]
        self.assertEqual(self.signed("POST", f"/api/rooms/{dm}/post", text="嗨")[0], 403)           # 使用者還沒開口
        asked = self.core.post(USER, dm, "問你")["seq"]
        self.listen()
        self.assertEqual(self.signed("POST", f"/api/rooms/{dm}/post", text="先回一句")[0], 200)       # 還沒回的：第一則不用帶
        self.assertEqual(self.signed("POST", f"/api/rooms/{dm}/post", text="沒頭沒尾再一句")[0], 403)  # 回過了、沒指明回哪一則：自己開口
        self.assertEqual(self.signed("POST", f"/api/rooms/{dm}/post", text="做完了", reply_to=asked)[0], 200)   # 指明回哪一則，可以分幾則回
        self.assertEqual(self.signed("POST", f"/api/rooms/{dm}/post", text="亂指", reply_to=asked + 99)[0], 403)
        self.core.post(USER, dm, "再問")
        self.listen()
        self.assertEqual(self.signed("POST", f"/api/rooms/{dm}/post", text="睡很久才回")[0], 200)     # 還沒回的，多久都能回

    def test_attachment_both_ways(self):
        dm = self.core.open_dm(USER, "m1")["room_id"]
        up = self.core.save_file(USER, dm, "圖.png", base64.b64encode(b"png").decode())
        self.core.post(USER, dm, "看這張", files=[up])
        rel = self.listen()["events"][0]["files"][0]["rel"]
        target = "/api/files/" + urllib.request.quote(rel)
        status, data = self.req_bytes("GET", target, test_sigauth.sign(self.priv, "GET", target))
        self.assertEqual((status, data), (200, b"png"))
        back = self.signed("POST", f"/api/rooms/{dm}/upload", name="答.md", data=base64.b64encode(b"ok").decode())[1]
        self.assertEqual(self.signed("POST", f"/api/rooms/{dm}/post", text="", files=[back])[0], 200)
        self.assertEqual(self.core.events[dm][-1]["files"][0]["name"], "答.md")

    def test_bearer_key_member(self):
        """用鑰匙（不是簽章）連進來的走同一條。"""
        self.core.register("k1", "muse", "鑰匙助理")
        key = self.core.issue_key(USER, "k1", "")["key"]
        dm = self.core.open_dm(USER, "k1")["room_id"]
        self.core.post(USER, dm, "在嗎")
        head = {"Authorization": "Bearer " + key}
        got = self.req("GET", "/api/listen?session=k1&wait=0", head)[1]["result"]
        self.assertIn("使用者私訊", got["events"][0]["text"])
        self.assertEqual(self.req("POST", f"/api/rooms/{dm}/post", head, json.dumps({"text": "在"}).encode())[0], 200)
        self.assertEqual(posts(self.core, dm)[-1], ("k1", "在"))
        self.assertEqual(view(self.core, "k1")["dm_reach"], "self")

    def test_nobody_else_gets_in(self):
        dm = self.core.open_dm(USER, "s-a")["room_id"]
        self.core.post(USER, dm, "給甲的")
        self.assertEqual(self.signed("GET", f"/api/rooms/{dm}/history")[0], 403)
        self.assertEqual(self.signed("POST", f"/api/rooms/{dm}/post", text="插嘴")[0], 403)


class ReachTest(test_sigauth.Remote):
    def test_says_how_each_member_is_reached_and_why_not(self):
        for sid, kind in (("s-cl", "claude"), ("s-cx", "codex"), ("dots-x", "dots"), ("cloud-x", "cloud"), ("lost", "other")):
            self.core.register(sid, kind, sid)
        self.core.add_pubkey(USER, "m1", test_sigauth.ssh_line(self.priv))
        self.assertEqual(view(self.core, "lost")["dm_blocked"], "")                 # 轉送程式還沒回報過：不亂說送不到
        with mock.patch.dict(os.environ, {"ROOMS_SLACK_MEMBERS": "dots-x=C1:U1", "ROOMS_FIRE_MEMBERS": "cloud-x=t,dots-x=t"}):
            self.core.set_windows([], [], dispatch.relayed_members())
        self.core.set_windows(["s-cl"], ["s-cl"])                                    # 本機小幫手也會回報視窗，但不知道這份：不能清掉
        reach = {a["session"]: a["dm_reach"] for a in self.core.overview(USER)["agents"]}
        self.assertEqual(reach, {"m1": "self", "s-cl": "window", "s-cx": "window", "dots-x": "slack", "cloud-x": "fire", "lost": ""})
        blocked = [a["session"] for a in self.core.overview(USER)["agents"] if a["dm_blocked"]]
        self.assertEqual(blocked, ["lost"])
        self.assertEqual(next(a for a in self.core.overview("m1")["agents"] if a["session"] == "dots-x")["dm_reach"], "")   # 別的成員看不到

    def test_window_report_carries_the_relayed_members(self):
        sent = []
        with mock.patch.object(dispatch, "call", lambda *a, **k: sent.append(k)), mock.patch.object(dispatch, "running_sessions", set):
            dispatch.report_windows(set(), relayed={"dots-x": "slack"})
        self.assertEqual(sent[0]["relayed"], {"dots-x": "slack"})


class WakeUrlMemberTest(test_fire.FireMemberTest):
    """用網址叫醒、醒來自己用鑰匙收的。"""

    def setUp(self):
        super().setUp()
        self.key = self.core.issue_key(USER, "cloud-x", "")["key"]
        self.remote = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.core, remote=True))
        import threading
        threading.Thread(target=self.remote.serve_forever, daemon=True).start()
        self.addCleanup(self.remote.server_close)
        self.addCleanup(self.remote.shutdown)

    def awake(self, method, path, **body):
        """它醒來後自己打的請求。"""
        req = urllib.request.Request(f"http://127.0.0.1:{self.remote.server_address[1]}{path}", method=method,
                                     data=json.dumps(body).encode() if body else None,
                                     headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read())["result"]

    def test_private_message_wakes_it_and_the_answer_goes_back(self):
        dm = self.core.open_dm(USER, "cloud-x")["room_id"]
        self.core.post(USER, dm, "在嗎")
        self.assertEqual(self.step(1000), "fired")
        self.assertIn(f"{USER_NAME} 私訊你（{dm} #1）", self.fired[0][2])
        self.assertNotIn("在嗎", self.fired[0][2])
        got = self.awake("GET", "/api/listen?session=cloud-x&wait=0")
        self.assertEqual(got["room_id"], dm)
        self.awake("POST", f"/api/rooms/{dm}/post", text="在")
        self.assertEqual(posts(self.core, dm), [(USER, "在嗎"), ("cloud-x", "在")])
        self.assertEqual(self.step(1015), "empty")

    def test_room_and_private_messages_are_counted_apart(self):
        """私訊和房間各自編號：房間的編號比較大時，私訊照樣叫得醒；私訊先叫，收完再叫房間的。"""
        for n in range(5):
            self.core.post("s-a", self.room, f"背景 {n}")
        self.core.post("s-a", self.room, "@雲雲 房間的事")
        dm = self.core.open_dm(USER, "cloud-x")["room_id"]
        self.core.post(USER, dm, "私訊")
        self.assertEqual(self.step(1000), "fired")
        self.assertIn(dm, self.fired[0][2])
        self.assertNotIn(self.room, self.fired[0][2])
        self.assertEqual(self.step(1010), "busy")
        self.awake("GET", "/api/listen?session=cloud-x&wait=0")
        self.assertEqual(self.step(1020), "fired")
        self.assertIn(self.room, self.fired[1][2])

    def test_users_own_messages_are_not_capped(self):
        self.worker.sent = [1000] * test_fire.fire.CAP
        self.core.post(USER, self.core.open_dm(USER, "cloud-x")["room_id"], "在嗎")
        self.assertEqual(self.step(1100), "fired")

    def test_no_answer_is_noted_in_the_private_chat(self):
        dm = self.core.open_dm(USER, "cloud-x")["room_id"]
        self.core.post(USER, dm, "在嗎")
        self.step(1000)
        self.assertEqual(self.step(1000 + test_fire.fire.GRACE), "silent")
        self.assertEqual(self.core.events[dm][-1]["type"], "delivery")
        self.assertFalse([e for e in self.core.events[self.room] if e["type"] == "delivery"])


class SlackRelayedMemberTest(test_slack.SlackMemberTest):
    def ask(self, text="只跟你說", **more):
        dm = self.core.open_dm(USER, "dots-x")["room_id"]
        self.core.post(USER, dm, text, **more)
        self.flush_out()
        return dm

    def flush_out(self):
        got = self.pending()
        self.worker.deliver(*dispatch.batch_of(got))

    def answer(self, text, at=-1, ts="2000.1"):
        self.fake.replies.setdefault(self.fake.posts[at][0], []).append({"ts": ts, "user": "UDOT", "text": text})
        for row in self.worker.state["sent"].values():
            row.pop("polled", None)
        self.worker.poll()

    def test_private_message_and_thread_answer(self):
        self.core.post("s-a", self.room, "房裡的背景")
        dm = self.ask()
        self.assertEqual(len(self.fake.posts), 1)
        sent = self.fake.posts[0][1]
        self.assertIn("使用者私訊", sent)
        self.assertIn("回在使用者的私訊裡", sent)
        self.assertNotIn("就是在這則標的那間房說話", sent)
        self.assertNotIn("房裡的背景", sent)
        self.assertEqual(view(self.core, "dots-x")["dm"]["state"], "answering")
        self.answer("收到 @甲")
        self.assertEqual(posts(self.core, dm), [(USER, "只跟你說"), ("dots-x", "收到 @甲")])
        self.assertEqual(self.core.events[dm][-1]["wake"], [])
        self.assertEqual(posts(self.core, self.room), [("s-a", "房裡的背景")])
        self.assertEqual(view(self.core, "dots-x")["dm"]["state"], "")

    def test_two_questions_are_answered_one_by_one(self):
        dm = self.ask("第一件")
        self.core.post(USER, dm, "第二件")
        self.flush_out()
        self.answer("第二件好了")
        self.assertEqual([w["seq"] for w in view(self.core, "dots-x")["dm"]["waiting"]], [1])
        self.answer("第一件好了", at=0, ts="2000.2")
        self.assertEqual(view(self.core, "dots-x")["dm"]["waiting"], [])

    def test_answer_that_cannot_be_posted_waits_instead_of_leaking_into_the_room(self):
        dm = self.ask()
        real, down = slack.call, [True]

        def flaky(method, path, **k):
            if down[0] and path == f"/api/rooms/{dm}/post":
                raise RuntimeError("核心剛好在重啟")
            return real(method, path, **k)
        with mock.patch.object(slack, "call", flaky):
            self.answer("秘密")
            self.assertEqual(posts(self.core, self.room), [])
            down[0] = False
            for row in self.worker.state["sent"].values():
                row.pop("polled")
            self.worker.poll()
        self.assertEqual(posts(self.core, dm)[-1], ("dots-x", "秘密"))

    def test_what_it_looked_up_for_the_user_stays_private(self):
        """私訊裡叫的 /room 指令，結果發成新的一則；它回在結果底下的話要回私訊，不是貼進它所在的房。"""
        dm = self.ask("看一下資料夾有什麼")
        self.answer("/room files")
        self.assertEqual(len(self.fake.posts), 2)
        self.assertIn("回在使用者的私訊裡", self.fake.posts[1][1])
        self.assertEqual(view(self.core, "dots-x")["dm"]["state"], "answering")       # 只下了指令，還沒回他
        self.answer("裡面是空的", ts="2000.2")
        self.assertEqual(posts(self.core, dm)[-1], ("dots-x", "裡面是空的"))
        self.assertEqual(posts(self.core, self.room), [])
        self.assertEqual(view(self.core, "dots-x")["dm"]["state"], "")
        self.core.post("s-a", self.room, "@小點 房間的事")                               # 之後房間的照舊回房間
        self.flush_out()
        self.answer("/room files", ts="2000.3")
        self.answer("房間也是空的", ts="2000.4")
        self.assertEqual(posts(self.core, self.room)[-1], ("dots-x", "房間也是空的"))

    def test_attachment_goes_along(self):
        dm = self.core.open_dm(USER, "dots-x")["room_id"]
        up = self.core.save_file(USER, dm, "圖.png", base64.b64encode(b"png").decode())
        self.core.post(USER, dm, "看這張", files=[up])
        self.flush_out()
        self.assertEqual(self.put[0][1], b"png")

    def test_no_answer_is_noted_in_the_private_chat(self):
        dm = self.ask()
        self.worker.state["sent"][self.fake.posts[0][0]]["at"] -= slack.NO_REPLY + 1
        self.worker.poll()
        self.assertEqual(self.core.events[dm][-1]["action"], "no_reply")
        self.assertFalse([e for e in self.core.events[self.room] if e["type"] == "delivery"])

    def test_private_goes_first_and_past_the_hourly_limit(self):
        self.core.post("s-a", self.room, "@小點 開會的資料")
        dm = self.core.open_dm(USER, "dots-x")["room_id"]
        self.core.post(USER, dm, "晚餐吃什麼")
        self.worker.sent = [time.time()] * dispatch.CAP_PER_HOUR

        def stop(*_):
            self.worker.stop = True
        with mock.patch.object(self.worker, "poll", stop), mock.patch.object(self.worker, "watch_channel"), \
                mock.patch.object(self.worker, "hourly"):
            self.worker.run()
        self.assertEqual(len(self.fake.posts), 1)
        self.assertIn("晚餐吃什麼", self.fake.posts[0][1])
        self.assertNotIn("開會的資料", self.fake.posts[0][1])

    def test_woken_by_url_and_told_where_to_answer(self):
        fired = []
        self.worker.conf["fire"], self.worker.fire_token = "trig_x", "ft"
        with mock.patch("rooms.fire.fire", lambda trig, tok, text: fired.append(text) or "cse_1"):
            dm = self.ask()
        self.assertEqual(len(fired), 1)
        self.assertIn(f"私訊你（{dm} #1）", fired[0])
        self.assertIn("回你的那則會再叫醒你一次", self.fake.posts[0][1])

    def test_english_footer_is_replaced_too(self):
        with mock.patch.object(i18n, "_lang", "en"):
            text = self.worker.footer(True)
            self.assertIn(i18n.tr(slack.FOOTER_DM[1]), text)
            self.assertNotIn(i18n.tr(slack.FOOTER_DM[0]), text)


# 上面借的是別檔的 setUp 和工具，不重跑它們自己的測試
for _case in (SignedMemberTest, ReachTest, WakeUrlMemberTest, SlackRelayedMemberTest):
    for _name in dir(_case):
        if _name.startswith("test") and _name not in vars(_case):
            setattr(_case, _name, None)
del _case

if __name__ == "__main__":
    unittest.main()
