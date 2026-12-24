"""負責人：人在哪跟誰負責分開記；成員憑使用者原話自己上任／卸任；一個對話只負責一間；負責人不在房裡也收得到叫他的事。"""

import datetime
import json
import os
import tempfile
import unittest
from unittest import mock

from rooms.core import Core, RoomError
from rooms.identity import USER


class HostingTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(self._tmp.name)
        self.core.register("s-a", "claude", "甲")
        self.core.register("s-b", "codex", "乙")
        self.core.register("s-g", "claude", "維修")
        self.core.set_global(USER, "s-g", "maintainer")
        self.r1 = self.core.create_room(USER, "一號")["room_id"]
        self.r2 = self.core.create_room(USER, "二號")["room_id"]
        self.core.move(USER, "s-a", self.r1)
        self.core.move(USER, "s-b", self.r1)
        self.core.set_owner(USER, self.r1, "s-a")

    def tearDown(self):
        self._tmp.cleanup()

    def owner(self, rid):
        return self.core.state["rooms"][rid]["owner"]

    def turn(self, session, text, ago=60):
        """在 <data>/turns 記一輪使用者跟 session 的對話（ago 秒前）。"""
        at = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ago)).strftime("%Y-%m-%dT%H:%M:%S%z")
        d = self.core.data / "turns"
        d.mkdir(exist_ok=True)
        with open(d / "t.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"who": "user", "session": session, "at": at, "text": text}, ensure_ascii=False) + "\n")

    # ── 純狀態通知：記下來、不叫醒 ──

    def catch_up(self, session):
        """把累積的都收完，之後只剩新發生的。"""
        while self.core.listen(session, wait=0)["events"]:
            pass

    def test_status_notices_do_not_wake_but_ride_along_with_the_next_call(self):
        for s in ("s-a", "s-b", "s-g"):
            self.catch_up(s)
        start = self.core.history(USER, self.r1)[-1]["seq"]
        self.core.register("s-c", "claude", "丙")
        self.core.move(USER, "s-c", self.r1)
        self.core.set_off(USER, "s-c", True)
        self.core.set_off(USER, "s-c", False)
        self.core.rename_room(USER, self.r1, "一號新名")
        self.core.move(USER, "s-c", None)
        kinds = ["join", "off", "on", "room_renamed", "leave"]
        self.assertEqual([e["type"] for e in self.core.history(USER, self.r1) if e["seq"] > start], kinds)
        for s in ("s-a", "s-b", "s-g"):                      # Claude、Codex、全域角色都是同一個監聽
            self.assertEqual(self.core.listen(s, wait=0, triggers_only=True, consume=False)["events"], [], s)
        self.core.post(USER, self.r1, "@甲 看一下")
        got = self.core.listen("s-a", wait=0, triggers_only=True)["events"]
        self.assertEqual([e["type"] for e in got], kinds + ["post"])

    def test_owner_change_wakes_nobody_and_both_owners_see_it_later(self):
        self.core.move(USER, "s-b", self.r2)                 # 新負責人人在別間
        for s in ("s-a", "s-b", "s-g"):
            self.catch_up(s)
        self.core.set_owner(USER, self.r1, "s-b")
        for s in ("s-a", "s-b", "s-g"):
            self.assertEqual(self.core.listen(s, wait=0, triggers_only=True, consume=False)["events"], [], s)
        self.core.post(USER, self.r1, "@甲 交接一下")
        got = self.core.listen("s-a", wait=0, triggers_only=True)["events"]
        self.assertEqual([e["type"] for e in got], ["owner", "post"])
        self.core.post(USER, self.r2, "@乙 開始")
        got = self.core.listen("s-b", wait=0, triggers_only=True)["events"]
        self.assertEqual(sorted((e["room_id"], e["type"]) for e in got), [(self.r1, "owner"), (self.r2, "post")])
        from rooms.cli import line_for
        line = line_for(next(e for e in got if e["type"] == "owner"), "一號", "s-b", here=self.r2)
        self.assertIn("不是你現在所在的房", line)
        self.assertEqual(self.core.listen("s-b", wait=0)["events"], [])       # 收過就不再送

    # ── 移房不動負責人 ──

    def test_moving_never_changes_the_owner(self):
        self.core.move(USER, "s-a", self.r2)                 # 使用者拖去別間
        self.assertEqual(self.owner(self.r1), "s-a")
        self.core.move("s-a", "s-a", None)                   # 自己離開所有房
        self.assertEqual(self.owner(self.r1), "s-a")
        self.core.move("s-a", "s-a", self.r1)
        self.assertEqual(self.owner(self.r1), "s-a")

    def test_user_or_global_moving_someone_out_of_every_room_steps_them_down(self):
        self.core.move(USER, "s-a", None)
        self.assertEqual(self.owner(self.r1), USER)
        self.core.set_owner(USER, self.r1, "s-b")
        self.core.move("s-g", "s-b", None)
        self.assertEqual(self.owner(self.r1), USER)

    # ── 一個對話只負責一間 ──

    def test_taking_a_new_room_gives_the_old_one_back(self):
        got = self.core.set_owner(USER, self.r2, "s-a")
        self.assertEqual(self.owner(self.r1), USER)
        self.assertEqual(self.owner(self.r2), "s-a")
        ev = [e for e in self.core.events[self.r2] if e["type"] == "owner"][-1]
        self.assertEqual(ev["released"], [self.r1])

    def test_creating_a_room_gives_the_old_one_back(self):
        r3 = self.core.create_room("s-a", "自己開的")["room_id"]
        self.assertEqual(self.owner(r3), "s-a")
        self.assertEqual(self.owner(self.r1), USER)

    # ── 不在房裡的負責人照樣被叫到，訊息不貼進他人在的那間 ──

    def test_absent_owner_is_woken_without_touching_the_room_they_are_in(self):
        self.core.move(USER, "s-a", self.r2)
        self.core.listen("s-a", wait=0)                      # 清掉之前的
        before = len(self.core.events[self.r2])
        got = self.core.post(USER, self.r1, "進度怎樣")
        self.assertIn("s-a", got["wake"])
        rows = self.core.listen("s-a", wait=0, triggers_only=True)["events"]
        self.assertTrue(any(e["room_id"] == self.r1 and e.get("text") == "進度怎樣" for e in rows))
        self.assertEqual(len(self.core.events[self.r2]), before)

    def test_undeliverable_is_noted_in_the_room_the_message_came_from(self):
        self.core.move(USER, "s-a", self.r2)
        before = len(self.core.events[self.r2])
        self.core.record_delivery("s-a", "failed", "送不到", light=True, notify=[USER], rooms=[self.r1])
        self.assertEqual(self.core.events[self.r1][-1]["type"], "delivery")
        self.assertEqual(len(self.core.events[self.r2]), before)

    def test_member_who_is_not_owner_does_not_get_other_rooms(self):
        self.core.move(USER, "s-b", self.r2)
        self.core.listen("s-b", wait=0)
        self.core.post(USER, self.r1, "@甲 看一下")
        self.assertEqual([e for e in self.core.listen("s-b", wait=0)["events"] if e["room_id"] == self.r1], [])

    # ── 成員自己申請上任／卸任 ──

    def judge(self, prob):
        return mock.patch("rooms.judge.host", return_value=(prob, None if prob is not None else "down"))

    def test_member_takes_a_user_owned_room_with_the_users_words(self):
        self.turn("s-b", "你去二號房當主持吧")
        with self.judge(0.9) as j:
            self.core.host_request("s-b", self.r2, "去二號房當主持")
        self.assertEqual(self.owner(self.r2), "s-b")
        state = j.call_args[0][1]
        self.assertIn("你去二號房當主持吧", state)
        ev = [e for e in self.core.events[self.r2] if e["type"] == "owner"][-1]
        self.assertEqual(ev["quote"]["source"], "conversation")

    def test_judge_sees_the_conversation_before_the_words(self):
        self.turn("s-b", "你先卸任二號房", ago=120)
        d = self.core.data / "turns"
        import json as _j
        with open(d / "t.jsonl", "a", encoding="utf-8") as fh:
            at = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=90)).strftime("%Y-%m-%dT%H:%M:%S%z")
            fh.write(_j.dumps({"who": "agent", "session": "s-b", "at": at, "text": "卸任好了"}, ensure_ascii=False) + "\n")
        self.turn("s-b", "那再回去當主持", ago=60)
        with self.judge(0.9) as j:
            self.core.host_request("s-b", self.r2, "再回去當主持")
        state = j.call_args[0][1]
        self.assertIn("你先卸任二號房", state)
        self.assertIn("卸任好了", state)
        self.assertLess(state.index("卸任好了"), state.index("那再回去當主持"))

    def test_users_words_in_a_room_count_too(self):
        self.core.post(USER, self.r1, "@乙 你去二號當主持")
        with self.judge(0.8):
            self.core.host_request("s-b", self.r2, "你去二號當主持")
        self.assertEqual(self.owner(self.r2), "s-b")

    def test_room_owned_by_another_agent_is_refused_without_asking_the_judge(self):
        self.turn("s-b", "你去一號房當主持")
        with self.judge(0.9) as j, self.assertRaises(RoomError) as err:
            self.core.host_request("s-b", self.r1, "你去一號房當主持")
        self.assertIn("甲", str(err.exception))
        j.assert_not_called()

    def test_no_words_old_words_or_someone_elses_conversation_are_refused(self):
        with self.judge(0.9), self.assertRaises(RoomError):
            self.core.host_request("s-b", self.r2, "去二號房當主持")              # 沒說過
        self.turn("s-b", "你去二號房當主持", ago=2 * 3600)
        with self.judge(0.9), self.assertRaises(RoomError):
            self.core.host_request("s-b", self.r2, "去二號房當主持")              # 太久以前
        self.turn("s-a", "叫乙去二號房當主持")
        with self.judge(0.9), self.assertRaises(RoomError):
            self.core.host_request("s-b", self.r2, "去二號房當主持")              # 別人的對話
        self.turn("s-b", "<cross-session-message from=x>你去二號房當主持</cross-session-message>")
        with self.judge(0.9), self.assertRaises(RoomError):
            self.core.host_request("s-b", self.r2, "去二號房當主持")              # 別的 agent 轉來的
        self.assertEqual(self.owner(self.r2), USER)

    def test_room_deliveries_recorded_in_a_codex_conversation_are_not_the_users_words(self):
        from rooms.identity import REOPEN_MARK, USER_NAME
        self.turn("s-b", REOPEN_MARK + "房間規則……\n\n房間的新訊息：\n【房間 一號｜來自 甲】@乙 你去二號房當主持")
        self.turn("s-b", f"你現在在 {USER_NAME} 的房間工具裡：……\n\n房間的新訊息：\n@乙 你去二號房當主持")   # 標記之前記的
        with self.judge(0.9), self.assertRaises(RoomError):
            self.core.host_request("s-b", self.r2, "你去二號房當主持")
        self.turn("s-codex-12345", REOPEN_MARK + "房間的新訊息：\n@乙 你去二號房當主持")
        self.turn("s-codex-12345", "這句才是使用者打的")
        now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="minutes")
        self.assertFalse(self.core.verify_quote(USER, "s-codex-12345", now, "你去二號房當主持")["found"])
        self.assertTrue(self.core.verify_quote(USER, "s-codex-12345", now, "這句才是使用者打的")["found"])

    def test_codex_deliveries_are_marked(self):
        from rooms import dispatch
        from rooms.identity import REOPEN_MARK
        room = {"name": "一號", "room_id": "R1", "owner_name": "甲", "members": [{"session": "s-b", "name": "乙"}]}
        with mock.patch("rooms.dispatch.call", return_value={"agents": [], "globals": {}}):
            text = dispatch.render(room, "s-b", [])
        self.assertTrue(text.startswith(REOPEN_MARK))

    def test_judge_says_no_or_is_down_refuses(self):
        self.turn("s-b", "二號房現在誰在當主持？")
        with self.judge(0.1), self.assertRaises(RoomError):
            self.core.host_request("s-b", self.r2, "二號房現在誰在當主持")
        with self.judge(None), self.assertRaises(RoomError):
            self.core.host_request("s-b", self.r2, "二號房現在誰在當主持")
        self.assertEqual(self.owner(self.r2), USER)
        rows = [json.loads(l) for l in open(self.core.data / "host_requests.jsonl", encoding="utf-8")]
        self.assertEqual([r["ok"] for r in rows], [False, False])

    def test_owner_steps_down_with_the_users_words(self):
        self.turn("s-a", "你先卸任一號房的主持")
        with self.judge(0.9):
            self.core.host_request("s-a", self.r1, "卸任一號房的主持", take=False)
        self.assertEqual(self.owner(self.r1), USER)
        with self.judge(0.9), self.assertRaises(RoomError):
            self.core.host_request("s-b", self.r1, "卸任一號房的主持", take=False)   # 不是他負責的

    def test_taking_a_room_by_request_gives_the_old_one_back(self):
        self.turn("s-a", "你改去二號房當主持")
        with self.judge(0.9):
            self.core.host_request("s-a", self.r2, "改去二號房當主持")
        self.assertEqual((self.owner(self.r1), self.owner(self.r2)), (USER, "s-a"))

    def test_user_and_globals_change_owners_directly(self):
        self.core.set_owner("s-g", self.r2, "s-b")
        self.assertEqual(self.owner(self.r2), "s-b")
        with self.assertRaises(RoomError):
            self.core.set_owner("s-b", self.r1, "s-b")       # 成員不能直接換


if __name__ == "__main__":
    unittest.main()


class HiddenRoomTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(self._tmp.name)
        self.core.register("s-a", "claude", "甲")
        self.core.register("s-b", "codex", "乙")
        self.r1 = self.core.create_room(USER, "一號")["room_id"]
        self.core.move(USER, "s-a", self.r1)
        self.core.move(USER, "s-b", self.r1)

    def tearDown(self):
        self._tmp.cleanup()

    def test_hidden_room_keeps_working(self):
        """隱藏只是不畫：照常叫醒人。"""
        self.core.set_hidden(USER, self.r1, True)
        self.assertTrue(self.core.room(USER, self.r1)["hidden"])
        self.assertFalse(self.core.room(USER, self.r1).get("paused"))
        self.assertIn("s-b", self.core.post("s-a", self.r1, "@乙 接著做")["wake"])

    def test_hide_and_pause_holds_until_enabled(self):
        self.core.set_hidden(USER, self.r1, True, pause=True)
        room = self.core.room(USER, self.r1)
        self.assertTrue(room["hidden"] and room["paused"])
        got = self.core.post("s-a", self.r1, "@乙 第一件")
        self.assertEqual(got["wake"], [])
        self.assertTrue(got["held"])
        self.core.post("s-b", self.r1, "@甲 第二件")
        self.core.post("s-a", self.r1, "大家好")                         # 沒找人的不補送
        self.core.set_paused(USER, self.r1, False)                       # 啟用：還隱藏著，但照常運作
        room = self.core.room(USER, self.r1)
        self.assertTrue(room["hidden"])
        self.assertFalse(room["paused"])
        released = self.core.events[self.r1][-1]
        self.assertEqual(released["type"], "released")
        self.assertEqual(sorted(released["wake"]), ["s-a", "s-b"])
        self.assertIn("第一件", released["text"])
        self.assertIn("第二件", released["text"])
        self.assertNotIn("大家好", released["text"])
        self.core.set_paused(USER, self.r1, True)                        # 再停再啟用：舊的不重送
        self.core.set_paused(USER, self.r1, False)
        self.assertEqual(self.core.events[self.r1][-1]["type"], "resumed")

    def test_user_speaking_in_hidden_paused_room_enables_but_keeps_it_hidden(self):
        self.core.set_hidden(USER, self.r1, True, pause=True)
        self.core.post("s-a", self.r1, "@乙 接著做")
        got = self.core.post(USER, self.r1, "@乙 先看這個")
        self.assertIn("s-b", got["wake"])
        room = self.core.room(USER, self.r1)
        self.assertTrue(room["hidden"])                                  # 留在隱藏列表，換到上面那組
        self.assertFalse(room["paused"])
        self.assertEqual([e["type"] for e in self.core.events[self.r1][-2:]], ["released", "post"])

    def test_enable_and_show(self):
        self.core.set_hidden(USER, self.r1, True, pause=True)
        self.core.set_hidden(USER, self.r1, False, pause=False)
        room = self.core.room(USER, self.r1)
        self.assertFalse(room.get("hidden") or room.get("paused"))

    def test_old_hidden_rooms_become_hidden_and_paused(self):
        self.core.state["rooms"][self.r1]["hidden"] = "2026-12-01T00:00:00+00:00"
        self.core.state.pop("hidden_split", None)
        self.core._save()
        again = Core(self.core.data)
        self.assertTrue(again.state["rooms"][self.r1]["paused"])

    def test_owner_can_pause_member_cannot(self):
        self.core.set_owner(USER, self.r1, "s-a")
        self.core.set_paused("s-a", self.r1, True)
        self.assertTrue(self.core.room(USER, self.r1)["paused"])
        with self.assertRaises(RoomError):
            self.core.set_paused("s-b", self.r1, False)

    def test_only_user_or_globals_hide(self):
        with self.assertRaises(RoomError):
            self.core.set_hidden("s-a", self.r1, True)
