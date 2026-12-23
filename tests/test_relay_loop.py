"""背景成員沒在房裡回話時的代貼，只給在等回話的人：不能讓兩個都沒事的成員一直互相叫醒。"""
import json
import tempfile
from unittest import mock

from rooms import dispatch
from rooms.core import USER
from rooms.identity import USER_NAME
from tests.test_delivery import LiveServer

MARK = "由房間代貼"


class RelayLoopTest(LiveServer):
    """房裡有主持（s-claude）和兩個背景成員 甲、乙；背景成員每一輪都不用 say，只留最後的輸出。"""

    def setUp(self):
        super().setUp()
        for sid, name in (("s-a", "甲"), ("s-b", "乙")):
            self.core.register(sid, "claude", name)
            self.core.move(sid, sid, self.room)
        self.core.set_hops(USER, self.room, 0)                 # 關掉互相 @ 的暫停：停下來不能是靠它
        self.settle()

    def settle(self):
        for sid in ("s-a", "s-b", "s-claude", "s-cx"):
            self.core.listen(sid, wait=0)

    def turn(self, sid):
        """有人叫醒它就跑一輪（一直不說話）；沒有就回 False。"""
        got = self.core.listen(sid, wait=0, triggers_only=True, consume=False)
        if not got["events"]:
            return False
        proc = mock.Mock(returncode=0, pid=1)
        proc.communicate.return_value = (json.dumps({"type": "result", "result": "沒有要我做的事"}), "")
        with tempfile.TemporaryDirectory() as d, mock.patch.object(dispatch, "CLAUDE_MEMBERS", d), \
                mock.patch.object(dispatch, "claude_member", return_value={"home": d, "cwd": d, "mode": "auto", "account": "a", "started": True}), \
                mock.patch.object(dispatch, "prepare_resume"), mock.patch.object(dispatch, "claude_transcript_path", return_value=None), \
                mock.patch.object(dispatch.subprocess, "Popen", return_value=proc):
            dispatch.HeadlessClaudeWorker(sid).turn(*dispatch.batch_of(got))
        return True

    def run_until_quiet(self, *sids, limit=8):
        turns = 0
        while turns < limit and any([self.turn(sid) for sid in sids]):
            turns += 1
        self.assertLess(turns, limit, "一直互相叫醒，停不下來")

    def relays(self, room=None):
        return [e for e in self.core.events[room or self.room] if e["type"] == "post" and MARK in e["text"]]

    def test_two_silent_members_stop_after_the_first_relay(self):
        self.core.post("s-a", self.room, "@乙 這段你看一下")
        self.run_until_quiet("s-a", "s-b")
        self.assertEqual([(e["from"], e["mentions"], e["wake"]) for e in self.relays()], [("s-b", ["s-a"], ["s-a"])])

    def test_member_who_was_only_kept_informed_is_not_relayed(self):
        """R10 #643 的起頭：@ 的是主持，判官順帶讓乙知道；乙不說話是對的。"""
        event = self.core.post("s-a", self.room, "@主持 交件", judged={"probs": {"乙": 0.9}})
        self.assertEqual(event["fyi"], ["s-b"])
        self.run_until_quiet("s-a", "s-b")
        self.assertEqual(self.relays(), [])
        self.assertEqual(self.core.deliveries()[-1]["action"], "relay_skipped")

    def test_user_and_host_still_get_the_answer(self):
        for who, name in ((USER, USER_NAME), ("s-claude", "主持")):
            with self.subTest(who=who):
                before = len(self.relays())
                self.core.post(who, self.room, "@甲 做到哪了")
                self.run_until_quiet("s-a", "s-b")
                got = self.relays()[before:]
                self.assertEqual([(e["from"], e["mentions"]) for e in got], [("s-a", [who])])
                self.assertTrue(got[0]["text"].startswith(f"@{name} "))
                self.assertIn("沒有要我做的事", got[0]["text"])
                self.assertIn("s-claude", got[0]["wake"])       # 問的是使用者時，由主持轉給他
                self.settle()

    def test_mixed_batch_answers_only_who_asked(self):
        self.core.post("s-b", self.room, "@主持 交件", judged={"probs": {"甲": 0.9}})
        self.core.post("s-claude", self.room, "@甲 換你了")
        self.turn("s-a")
        self.assertEqual([e["mentions"] for e in self.relays()], [["s-claude"]])

    def test_copy_sent_to_another_room_is_not_a_question_either(self):
        """甲、乙各主持一間：代貼 @ 到別房的主持，送過去的那份也不能再被代貼回來。"""
        other = self.core.create_room(USER, "乙的房")["room_id"]
        self.core.move(USER, "s-b", other)
        self.core.set_owner(USER, other, "s-b")
        self.core.set_owner(USER, self.room, "s-a")
        self.settle()
        self.core.post("s-b", other, "@甲 你那邊好了嗎")
        self.run_until_quiet("s-a", "s-b")
        self.assertEqual({e["from"] for e in self.relays() + self.relays(other)}, {"s-a"})
        self.assertTrue(self.relays(other)[0]["stand_in"])

    def test_notice_that_someone_was_unreachable_is_not_a_question(self):
        self.core.record_delivery("s-b", "failed_after", "那一輪沒跑完", notify=["s-a"])
        self.assertTrue(self.turn("s-a"))
        self.assertEqual(self.relays(), [])

    def test_no_reply_notice_skips_who_was_not_waiting(self):
        self.core.post("s-b", self.room, "@主持 交件", judged={"probs": {"甲": 0.9}})
        with mock.patch.object(dispatch.HeadlessClaudeWorker, "dm_done", return_value=True):     # 中途回了使用者的私訊
            self.turn("s-a")
        self.assertEqual([e for e in self.core.events[self.room] if e["type"] == "delivery"], [])


del LiveServer                       # 不然 pytest 會把它當成這個檔的測試再收一次
