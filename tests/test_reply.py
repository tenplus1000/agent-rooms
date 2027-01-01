"""回覆只引用原對話的一則，送達成員時帶原文摘要。"""
import tempfile
import unittest
from unittest import mock

from rooms import cli
from rooms.core import Core, RoomError, USER


class ReplyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.core = Core(tmp.name)
        self.core.register("a", "claude", "甲")
        self.core.register("b", "claude", "乙")
        self.room = self.core.create_room(USER, "工作房", "a")["room_id"]
        self.core.move(USER, "a", self.room)

    def test_reply_in_room_and_private_chat(self):
        for rid in (self.room, self.core.open_dm(USER, "a")["room_id"]):
            source = self.core.post("a", rid, "第一行\n 第二行" + "字" * 180)
            sent = self.core.post(USER, rid, "用這個", reply_to=str(source["seq"]), sent_from="phone")
            last = self.core.history(USER, rid, limit=1)[0]
            self.assertEqual(last["reply_to"], source["seq"])
            self.assertEqual(last["text"], "用這個")
            self.assertEqual(last["reply_preview"], {"from_name": "甲", "text": "第一行 第二行" + "字" * 153 + "…"})
            line = cli.line_for(last, "工作房")
            self.assertIn(f"〔回覆 #{source['seq']}：甲「第一行 第二行", line)
            self.assertTrue(line.endswith(cli.sent_from_mark(last) + "用這個"))
            follow = self.core.post(USER, rid, "補充", reply_to=sent["seq"])
            self.assertEqual(follow["reply_preview"]["text"], "用這個")

    def test_user_reply_without_mention_wakes_the_author_not_the_host(self):
        self.core.move(USER, "b", self.room)
        source = self.core.post("b", self.room, "我整理好了")
        sent = self.core.post(USER, self.room, "這個日期哪來的", reply_to=source["seq"])
        last = self.core.history(USER, self.room, limit=1)[0]
        self.assertEqual(last["wake"], ["b"])                 # 回的是乙那則：叫乙，不叫主持甲
        named = self.core.post(USER, self.room, "@甲 你看", reply_to=source["seq"])
        self.assertEqual(self.core.history(USER, self.room, limit=1)[0]["wake"], ["a"])   # 有點名就照點名
        mine = self.core.post(USER, self.room, "補一句", reply_to=sent["seq"])
        self.assertEqual(self.core.history(USER, self.room, limit=1)[0]["wake"], ["a"])   # 回自己的那則：照舊找主持

    def test_only_posts_from_this_chat(self):
        dm = self.core.open_dm(USER, "a")["room_id"]
        for seq in (True, 0, -1, 1, 1.0, "1.0", "²", {}, "9" * 5000):
            with self.assertRaises(RoomError):
                self.core.post(USER, self.room, "系統事件或無此訊息", reply_to=seq)
        source = self.core.post("a", self.room, "不可帶過去")
        with self.assertRaises(RoomError):
            self.core.post(USER, dm, "私訊沒有這則", reply_to=source["seq"])
        self.assertFalse(self.core.history(USER, dm))

    def test_relay_never_copies_the_original(self):
        other = self.core.create_room(USER, "別間", "b")["room_id"]
        source = self.core.post("a", self.room, "只在這裡")
        with mock.patch("rooms.core.judge.enabled", return_value=False):
            event = self.core.post(USER, self.room, "@乙 看一下", reply_to=source["seq"])
        self.assertIn("reply_preview", event)
        # 2027-01-02 起使用者 @ 別房主持不轉一份過去，原文只在這間；別間當然也沒有引用的那則
        self.assertFalse(any(e["type"] == "post" for e in self.core.history(USER, other)))
        self.assertFalse(any("只在這裡" in (e.get("text") or "") for e in self.core.history(USER, other)))

    def test_history_gap_does_not_shift_the_reference(self):
        first = self.core.post("a", self.room, "損壞的那一行")
        self.core.post("a", self.room, "下一行")
        self.core.events[self.room].remove(first)
        with self.assertRaises(RoomError):
            self.core.post(USER, self.room, "不要引用到別則", reply_to=first["seq"])

    def test_file_only(self):
        upload = self.core.save_file(USER, self.room, "圖.png", "cG5n")
        source = self.core.post(USER, self.room, "", files=[upload])
        event = self.core.post(USER, self.room, "這一張", reply_to=source["seq"])
        self.assertEqual(event["reply_preview"]["text"], "📎 圖.png")
