import json
import os
os.environ["ROOMS_JUDGE"] = "off"          # 測試不打真的判官；判官另外 mock
import tempfile
import threading
import time
import unittest
from unittest import mock

from rooms.core import NEW_ROOM_GAP, USER, USER_NAME, Core, RoomError
from tests.fakes import notified_by


class CoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(self._tmp.name)
        self.core.register("s-claude", "claude", "主持")
        self.core.register("s-cx1", "codex", "codex-1")
        self.core.register("s-cx2", "codex", "codex-2")
        self.room = self.core.create_room("s-claude", "素材包")["room_id"]
        self.core.move("s-claude", "s-claude", self.room)

    def tearDown(self):
        self._tmp.cleanup()

    def drain(self, session):
        return self.core.listen(session, wait=0)["events"]

    # ── 房間、移動、知識邊界 ─────────────────────────────

    def other_room(self):
        """第二間房：codex-1 當負責人。"""
        rid = self.core.create_room(USER, "標資料", owner="s-cx1")["room_id"]
        self.core.move("s-cx1", "s-cx1", rid)
        self.core.move(USER, "s-cx2", rid)
        return rid

    def test_read_shows_the_newest_messages_and_pages_both_ways(self):
        # 看紀錄要的是最近發生什麼：房間超過 200 則時，預設給最新的 200 則
        for k in range(250):
            self.core.post(USER, self.room, f"第 {k} 則")
        rows = self.core.history(USER, self.room)
        last = self.core.history(USER, self.room, before=10 ** 9, limit=1)[0]["seq"]
        self.assertEqual(len(rows), 200)
        self.assertEqual(rows[-1]["seq"], last)
        older = self.core.history(USER, self.room, before=rows[0]["seq"], limit=10)
        self.assertEqual(older[-1]["seq"], rows[0]["seq"] - 1)
        after = self.core.history(USER, self.room, since=last - 5)
        self.assertEqual([e["seq"] for e in after], list(range(last - 4, last + 1)))

    def test_host_messages_another_host_by_name_or_room_id(self):
        other = self.other_room()
        got = self.core.post("s-claude", self.room, "@codex-1 你那邊的標註格式給我")
        self.assertEqual(got["relayed"], [f"codex-1（{other}）"])
        rows = self.drain("s-cx1")
        self.assertTrue(any("〔從 素材包" in e["text"] and "s-cx1" in e["wake"] for e in rows if e["type"] == "post"))
        self.assertFalse(any("s-cx2" in e.get("wake", ()) for e in self.drain("s-cx2")))   # 對方房的成員沒被叫醒
        self.core.post("s-cx1", other, f"@{self.room} 格式在白板")                 # 直接寫房號也行
        self.assertTrue(any("〔從 標資料" in e.get("text", "") for e in self.drain("s-claude")))

    def test_attachments_follow_the_message_to_the_other_room(self):
        # 帶圖的訊息 @ 別房的人：轉過去的那份也要有圖，而且是那間房自己的檔，那間房的人讀得到（2026-12-30）
        other = self.other_room()
        import base64
        up = self.core.save_file(USER, self.room, "截圖.jpeg", base64.b64encode(b"jpeg bytes").decode())
        self.core.post("s-claude", self.room, "@codex-1 你怎麼看", files=[up])     # 主持轉過去的那份
        copy = [e for e in self.drain("s-cx1") if e["type"] == "post" and e["text"].startswith("〔從")][-1]
        self.assertEqual(len(copy.get("files", [])), 1)
        f = copy["files"][0]
        self.assertTrue(f["rel"].startswith(other + "/"))
        self.assertEqual(f["name"], "截圖.jpeg")
        self.assertEqual(self.core.read_file("s-cx1", f["rel"])[0], b"jpeg bytes")
        # 使用者自己 @ 的：圖留在這間，被請來的主持讀得到這間的檔
        self.core.post(USER, self.room, "@codex-1 這張呢", files=[up])
        self.assertEqual(self.core.read_file("s-cx1", up["rel"])[0], b"jpeg bytes")

    def test_page_sends_the_same_attachment_to_another_room(self):
        # 頁面上 @ 別房的人：附件先傳到這間，再帶著同一份發到那間；看不到來源房的人不能這樣拿別房的檔
        other = self.other_room()
        import base64
        up = self.core.save_file(USER, self.room, "圖.png", base64.b64encode(b"png").decode())
        got = self.core.post(USER, other, "〔從 標資料 發〕看圖", files=[up])
        self.assertTrue(got["files"][0]["rel"].startswith(other + "/"))
        self.assertEqual(self.core.read_file("s-cx1", got["files"][0]["rel"])[0], b"png")
        with self.assertRaises(RoomError):
            self.core.post("s-cx1", other, "偷拿", files=[up])

    def test_a_host_speaking_in_someone_elses_room_relays_from_its_own_room(self):
        # 主持在使用者主持的房講話，@ 別房主持：照它自己那間轉過去（2026-12-30）
        other = self.other_room()
        studio = self.core.create_room(USER, "影片製作")["room_id"]
        self.core.move(USER, "s-claude", studio)
        got = self.core.post("s-claude", studio, "@codex-1 這個觀察轉給你")
        self.assertEqual(got["relayed"], [f"codex-1（{other}）"])
        copy = [e for e in self.drain("s-cx1") if e["type"] == "post" and "這個觀察" in e["text"]][-1]
        self.assertTrue(copy["text"].startswith(f"〔從 素材包（{self.room}）"))      # 標成從它主持的那間發的，對方回話也回到那間
        self.assertEqual(copy["via"], self.room)
        self.assertNotIn("notice", got)
        back = self.core.post("s-cx1", other, "@主持 收到")                # 對方回話回到它主持的那間，它看得到
        self.assertEqual(back["relayed"], [f"主持（{self.room}）"])

    def test_a_member_who_names_someone_elsewhere_is_told_it_did_not_go(self):
        # 不是主持的成員 @ 別間的人：不轉，但要告訴它沒送到，不能讓它以為轉過去了
        other = self.other_room()
        got = self.core.post("s-cx2", other, "@主持 素材包那邊幫我看一下")
        self.assertNotIn("relayed", got)
        self.assertIn("主持 不在這間", got["notice"])
        self.assertNotIn("notice", self.core.post("s-cx2", other, "@codex-1 收到"))      # 房裡的人照常
        self.assertNotIn("notice", self.core.post("s-cx2", other, "寄到 a@b.com，@全部 看一下"))   # 不是成員名字的不算

    def test_user_reaches_another_host_from_a_room_someone_else_hosts(self):
        # 使用者不是這間房的負責人，@ 別房負責人也要送到（2026-12-07）。
        # 2027-01-02 起：訊息留在使用者發的這間，請那位主持來這間看、在這間回，不轉一份到他的房
        other = self.other_room()
        before = len(self.core.events.get(other, []))
        got = self.core.post(USER, self.room, "@codex-1 這邊需要你的格式")
        self.assertNotIn("relayed", got)
        self.assertIn("s-cx1", got["wake"])
        self.assertEqual(len(self.core.events.get(other, [])), before)          # 他的房沒有多一份
        rows = [e for e in self.drain("s-cx1") if e["type"] == "post"]
        self.assertTrue(any(e["room_id"] == self.room and e["text"] == "@codex-1 這邊需要你的格式" for e in rows))
        back = self.core.post("s-cx1", self.room, "格式在這")             # 他在使用者叫他的那間回得了
        self.assertEqual(back["room_id"], self.room)
        self.assertFalse(self.core.threads(USER, self.room) and
                         any(t["whose"] == "s-cx1" for t in self.core.threads(USER, self.room)))

    def test_a_summoned_host_can_see_the_room_only_for_a_while(self):
        other = self.other_room()
        self.assertFalse(self.core._can_see("s-cx1", self.room))
        self.core.post(USER, self.room, "@codex-1 來看一下")
        self.assertTrue(self.core._can_see("s-cx1", self.room))
        self.core.state["rooms"][self.room]["guests"]["s-cx1"] = "2000-01-01T00:00:00+00:00"
        self.assertFalse(self.core._can_see("s-cx1", self.room))

    def test_relay_asks_the_judge_which_rooms_and_logs_the_named_ones(self):
        # 先只記不用：點名的那幾房是答案，判官看不到 @ 了誰
        from unittest import mock
        import json
        from pathlib import Path
        other = self.other_room()
        third = self.core.create_room(USER, "台文", owner="s-cx2")["room_id"]
        self.core.move(USER, "s-cx2", third)
        asked = threading.Event()
        def fake(log_path, state, rooms, meta):
            fake.args = (state, rooms, meta)
            asked.set()
            return None, "skip"
        with mock.patch.dict(os.environ, {"ROOMS_JUDGE": "on", "ROOMS_JUDGE_KEY": "k"}), \
                mock.patch("rooms.judge.relay_rooms", side_effect=fake):
            got = self.core.post("s-claude", self.room, "@codex-1 你們判官的題目怎麼存")
        self.assertTrue(asked.wait(2))
        state, rooms, meta = fake.args
        self.assertEqual(sorted(r for r, _ in rooms), sorted([other, third]))
        self.assertEqual((meta["room_id"], meta["seq"], meta["chosen"]), (self.room, got["seq"], [other]))
        self.assertIn("判官的題目怎麼存", state)
        self.assertNotIn("@codex-1", state)

    def test_host_of_a_new_room_gives_the_old_one_back(self):
        # 一個對話只負責一間：開新房當負責人，原本負責的交還使用者；別房找他，送到新的那間
        main = self.other_room()
        side = self.core.create_room(USER, "對唱一", owner="s-cx1")["room_id"]
        self.assertEqual(self.core.state["rooms"][main]["owner"], USER)
        got = self.core.post("s-claude", self.room, "@codex-1 回你三題")
        self.assertEqual(got["relayed"], [f"codex-1（{side}）"])

    def test_tools_are_registered_by_the_user_and_linked_to_rooms(self):
        # 本機工具：使用者登記、接到房間；房裡的人看得到接上的，看不到別間的
        with self.assertRaises(RoomError):
            self.core.set_tool("s-cx1", {"name": "x", "category": "dashboard", "url": "http://127.0.0.1:1/"})
        with self.assertRaises(RoomError):
            self.core.set_tool(USER, {"name": "x", "category": "別的", "url": "http://127.0.0.1:1/"})
        kit = self.core.set_tool(USER, {"name": "儀表板", "category": "dashboard", "url": "http://127.0.0.1:8790/"})
        other = self.other_room()
        self.core.link_tool(USER, kit["id"], self.room)
        self.assertEqual([t["name"] for t in self.core.room_tools("s-claude", self.room)], ["儀表板"])
        # agent 怎麼讀資料：登記時一起存，房裡的人用 room tools 拿得到
        self.core.set_tool(USER, {"id": kit["id"], "data": "curl -s http://127.0.0.1:8790/api/data"})
        self.assertEqual(self.core.room_tools("s-claude", self.room)[0]["data"], "curl -s http://127.0.0.1:8790/api/data")
        self.assertEqual(self.core.room_tools("s-cx1", other), [])
        self.assertTrue(any(e["type"] == "tool_linked" and not e.get("wake") for e in self.core.history(USER, self.room)))
        moved = self.core.set_tool(USER, {"id": kit["id"], "pos": [10, 20]})
        self.assertEqual((moved["pos"], moved["rooms"]), ([10.0, 20.0], [self.room]))
        self.core.delete_tool(USER, kit["id"])
        self.assertEqual(self.core.room_tools("s-claude", self.room), [])

    def test_posts_carry_files_only_people_in_the_room_can_read(self):
        import base64
        got = self.core.save_file("s-claude", self.room, "截圖.png", base64.b64encode(b"\x89PNG fake").decode())
        self.assertTrue(got["rel"].startswith(self.room + "/") and got["type"] == "image/png")
        event = self.core.post("s-claude", self.room, "", files=[got])          # 只有附件、沒有字也可以
        self.assertEqual(event["files"][0]["name"], "截圖.png")
        self.assertEqual(self.core.read_file(USER, got["rel"])[0], b"\x89PNG fake")
        other = self.other_room()
        with self.assertRaises(RoomError):
            self.core.read_file("s-cx1", got["rel"])                            # 別間房的人拿不到
        with self.assertRaises(RoomError):
            self.core.post("s-cx1", other, "偷用", files=[got])                  # 也不能拿去別間房附
        with self.assertRaises(RoomError):
            self.core.read_file(USER, f"{self.room}/../../state.json")

    def batch(self):
        """判官說這個成員做得好不好有客觀檢查（不靠使用者的品味）：照舊提醒。"""
        return mock.patch.multiple("rooms.core.judge", enabled=mock.Mock(return_value=True),
                                   keep_member=mock.Mock(return_value=({"taste": 0.2}, None)))

    def test_context_alert_skips_continuous_work_and_judge_errors(self):
        self.other_room()
        for probs, error in (({"taste": 0.9}, None), (None, "Timeout")):
            self.core.state["agents"]["s-cx2"].pop("ctx_alerted", None)
            with mock.patch.multiple("rooms.core.judge", enabled=mock.Mock(return_value=True),
                                     keep_member=mock.Mock(return_value=(probs, error))):
                self.assertIsNone(self.core.context_alert("", "s-cx2", 75))
            self.assertEqual(self.core.state["agents"]["s-cx2"]["ctx_alerted"], 75)      # 判過就不再每兩分鐘問一次
            self.assertTrue(self.core.state["agents"]["s-cx2"]["ctx_judged"])
        self.core.state["agents"]["s-cx2"].pop("ctx_alerted", None)
        with mock.patch("rooms.core.judge.enabled", return_value=False):               # 沒設判官：不提醒
            self.assertIsNone(self.core.context_alert("", "s-cx2", 75))

    def test_judge_sees_the_members_recent_exchanges(self):
        room = self.other_room()
        self.core.post(USER, room, "@codex-2 這版節奏太慢")
        state = self.core._keep_member_state("s-cx2")
        self.assertIn("最近的往來", state)
        self.assertIn("［使用者對它說］", state)      # 判官要看得出是使用者自己在跟它來回，還是別的成員派工

    def test_context_alert_wakes_the_owner_once(self):
        other = self.other_room()                                        # codex-1 是負責人，codex-2 是成員
        with self.batch():
            got = self.core.context_alert("", "s-cx2", 73)
        self.assertEqual((got["type"], got["wake"]), ("notice", ["s-cx1"]))
        self.assertIn("73%", got["text"])
        self.assertIsNone(self.core.context_alert("", "s-cx2", 80))     # 同一個成員只提醒一次
        with self.assertRaises(RoomError):
            self.core.context_alert("s-cx2", "s-cx2", 90)                # 成員自己不能發

    def test_context_alert_in_a_room_the_user_hosts_wakes_no_one_and_leaves_it_to_the_user(self):
        room = self.core.create_room(USER, "使用者主持的房")["room_id"]
        self.core.move(USER, "s-cx2", room)
        with self.batch():
            got = self.core.context_alert("", "s-cx2", 74)
        self.assertEqual(got["wake"], [])
        self.assertIn("其他成員不要處理", got["text"])
        self.assertNotIn("開一個新成員從下一筆", got["text"])

    def test_context_alert_text_shows_used_and_window(self):
        self.other_room()
        with self.batch():
            got = self.core.context_alert("", "s-cx2", 72, 144000, 200000, "fixed", 70)
        self.assertIn("用到 72%（14.4 萬／20 萬，固定分母，提醒門檻 70%）", got["text"])

    def test_member_layout_is_user_only_and_persists(self):
        c = self.core
        self.assertEqual(c.overview(USER)["settings"]["member_layout"], "spread")
        with self.assertRaises(RoomError):
            c.set_member_layout("s-claude", "compact")
        for bad in (None, True, "other", []):
            with self.assertRaises(RoomError):
                c.set_member_layout(USER, bad)
        self.assertEqual(c.member_layout(), "spread")
        c.set_member_layout(USER, "compact")
        reloaded = Core(self._tmp.name)
        self.assertEqual(reloaded.overview(USER)["settings"]["member_layout"], "compact")
        reloaded.set_member_layout(USER, "spread")
        self.assertEqual(reloaded.member_layout(), "spread")

    def test_context_settings_are_user_only_and_validated(self):
        c = self.core
        self.assertEqual(c.context_settings(), {})
        with self.assertRaises(RoomError):
            c.set_context_settings("s-cx1", {"mode": "auto"})
        for bad in ({"mode": "x"}, {"mode": "fixed"}, {"mode": "fixed", "window": 5}, {"warn": 0}, {"warn": 101}, {"warn": True}, {"nope": 1}):
            with self.assertRaises(RoomError):
                c.set_context_settings(USER, bad)
        c.set_context_settings(USER, {"mode": "fixed", "window": 200000, "warn": 60})
        self.assertEqual(c.context_settings(), {"mode": "fixed", "window": 200000, "warn": 60})
        self.assertEqual(c.overview(USER)["settings"]["context"]["warn"], 60)
        c.set_context_settings(USER, {"mode": "auto", "warn": None})
        self.assertEqual(c.context_settings(), {"mode": "auto"})
        c.set_context_settings(USER, None)
        self.assertEqual(c.context_settings(), {})

    def test_rewind_only_moves_back_and_only_for_admins(self):
        self.core.ack("s-claude", self.room, 9)
        with self.assertRaises(RoomError):
            self.core.rewind("s-cx1", "s-claude", self.room, 2)
        self.assertEqual(self.core.rewind(USER, "s-claude", self.room, 2), 2)
        self.assertEqual(self.core.rewind(USER, "s-claude", self.room, 5), 2)       # 不會往前推

    def test_only_hosts_relay(self):
        other = self.other_room()
        self.core.post("s-cx2", other, "@主持 我想直接問你")                      # 成員不是負責人：不跨房
        self.assertFalse(any("〔從" in e.get("text", "") for e in self.core.history(USER, self.room)))

    def test_adjacent_rooms_share_boards_read_only(self):
        other = self.other_room()
        self.core.set_whiteboard("s-claude", self.room, "素材包的規矩")
        self.core.set_whiteboard("s-cx1", other, "標資料的規矩")
        self.core.set_room_pos(USER, self.room, 100, 100)
        self.core.set_room_pos(USER, other, 400, 400)
        self.assertEqual(self.core.neighbor_boards("s-claude", self.room), [])
        self.core.set_room_pos(USER, other, 100 + 150 * 0.866, 100 + 75)           # 貼在右後面
        boards = self.core.neighbor_boards("s-claude", self.room)
        self.assertEqual([(b["room_id"], b["whiteboard"]) for b in boards], [(other, "標資料的規矩")])
        self.assertTrue(any(e["type"] == "linked" for e in self.core.history(USER, other)))
        with self.assertRaises(RoomError):
            self.core.set_whiteboard("s-claude", other, "改別人的")              # 看得到，改不了
        self.core.set_whiteboard("s-cx1", other, "新規矩")
        self.assertTrue(any(e["type"] == "whiteboard" and e.get("neighbor") == other
                            for e in self.core.history(USER, self.room)))
        self.core.set_room_pos(USER, other, 100, 100 - 100)                         # 疊在上面也算
        self.assertEqual(self.core.overview()["rooms"][0]["neighbors"], {other: "上"})
        self.core.set_room_pos(USER, other, 600, 600)                               # 拉開就不共用
        self.assertEqual(self.core.neighbor_boards("s-claude", self.room), [])
        self.assertTrue(any(e["type"] == "unlinked" for e in self.core.history(USER, self.room)))

    def test_only_user_deletes_an_empty_room_and_keeps_its_log(self):
        with self.assertRaises(RoomError):
            self.core.delete_room("s-claude", self.room)                   # 負責人不能刪
        with self.assertRaises(RoomError):
            self.core.delete_room(USER, self.room)                          # 還有人在
        for sid in list(self.core._members(self.room)):
            self.core.move(sid, sid, None)
        self.core.delete_room(USER, self.room)
        self.assertEqual(self.core.list_rooms(USER), [])
        self.assertEqual(len(list((self.core.data / "rooms" / "deleted").glob("*.jsonl"))), 1)

    def test_delete_with_evict_only_when_everyone_is_off(self):
        self.core.move(USER, "s-cx1", self.room)
        self.core.set_off(USER, "s-claude", True)
        with self.assertRaises(RoomError):
            self.core.delete_room(USER, self.room, evict=True)              # codex-1 還在線上
        self.core.set_off(USER, "s-cx1", True)
        self.core.delete_room(USER, self.room, evict=True)
        self.assertEqual(self.core.list_rooms(USER), [])
        self.assertIsNone(self.core.state["agents"]["s-cx1"]["room_id"])

    def test_shelve_offline_agents_and_unshelve_on_return(self):
        with self.assertRaises(RoomError):
            self.core.shelve(USER, "s-cx2", True)                           # 還沒下線
        self.core.set_off(USER, "s-cx2", True)
        with self.assertRaises(RoomError):
            self.core.shelve("s-claude", "s-cx2", True)                     # 只有使用者或維修
        self.core.shelve(USER, "s-cx2", True)
        row = next(a for a in self.core.overview()["agents"] if a["session"] == "s-cx2")
        self.assertTrue(row["shelved"])
        self.core.set_off(USER, "s-cx2", False)                             # 叫回來就拿出來
        row = next(a for a in self.core.overview()["agents"] if a["session"] == "s-cx2")
        self.assertFalse(row["shelved"])
        self.core.set_off(USER, "s-claude", True)
        with self.assertRaises(RoomError):
            self.core.shelve(USER, "s-claude", True)                        # 還在房裡

    def test_owner_or_user_renames_room(self):
        self.assertEqual(self.core.rename_room("s-claude", self.room, " 桌遊社 ")["name"], "桌遊社")
        self.assertEqual(self.core.rename_room(USER, self.room, "素材包")["name"], "素材包")
        with self.assertRaises(RoomError):
            self.core.rename_room("s-cx1", self.room, "搶房")
        with self.assertRaises(RoomError):
            self.core.rename_room("s-claude", self.room, " ")

    def test_one_room_at_a_time_and_moves_are_recorded(self):
        other = self.core.create_room(USER, "讀文件")["room_id"]
        self.core.move(USER, "s-cx1", self.room)
        self.core.move("s-cx1", "s-cx1", other)
        self.assertEqual(self.core.state["agents"]["s-cx1"]["room_id"], other)
        moves = self.core.moves("s-cx1", "s-cx1")
        self.assertEqual([(m["from"], m["to"]) for m in moves], [(None, self.room), (self.room, other)])
        self.assertEqual(moves[0]["by"], USER)
        with self.assertRaises(RoomError):
            self.core.moves("s-cx2", "s-cx1")

    def test_agent_cannot_see_other_rooms(self):
        other = self.core.create_room(USER, "別的房")["room_id"]
        self.core.post(USER, other, "這裡的事")
        with self.assertRaises(RoomError) as ctx:
            self.core.history("s-claude", other)
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual([r["room_id"] for r in self.core.list_rooms("s-claude")], [self.room])
        self.assertEqual(len(self.core.list_rooms(USER)), 2)

    def test_after_leaving_the_old_room_is_unreadable(self):
        self.core.move("s-cx1", "s-cx1", self.room)
        self.core.move("s-cx1", "s-cx1", None)
        with self.assertRaises(RoomError):
            self.core.history("s-cx1", self.room)

    def test_moving_someone_outside_to_outside_records_nothing(self):
        # 本來就不在房裡的人放回房外（舊資料可能記成空字串）：不寫移動紀錄、不寫房間事件、不動他負責的房
        self.core.move("s-cx1", "s-cx1", self.room)
        self.core.set_owner(USER, self.room, "s-cx1")
        self.core.move("s-cx1", "s-cx1", None)                              # 自己離開：還是負責人
        path, seen = self.core.data / "moves.jsonl", self.core.history(USER, self.room)
        before = path.read_text(encoding="utf-8")
        for kept in (None, ""):
            for asked in (None, ""):
                self.core.state["agents"]["s-cx1"]["room_id"] = kept
                self.core.move(USER, "s-cx1", asked)
                self.assertEqual(path.read_text(encoding="utf-8"), before)
                self.assertEqual(self.core.history(USER, self.room), seen)
                self.assertEqual(self.core.state["rooms"][self.room]["owner"], "s-cx1")

    def test_latecomer_sees_everything_from_room_creation(self):
        self.core.post("s-claude", self.room, "第一則")
        self.core.set_whiteboard("s-claude", self.room, "規格")
        self.core.move("s-cx1", "s-cx1", self.room)
        texts = [e.get("text") for e in self.drain("s-cx1") if e["type"] == "post"]
        self.assertEqual(texts, ["第一則"])
        self.assertEqual(self.core.history("s-cx1", self.room)[0]["type"], "room_created")

    def test_spawned_member_gets_assignment_without_old_room_backlog(self):
        self.core.post("s-claude", self.room, "別人的舊工作與討論")
        self.core.register("s-new", "claude", "新人", spawned_by="s-claude")
        self.core.move("s-new", "s-new", self.room)
        self.core.post("s-claude", self.room, "@新人 只做這一段")
        texts = [e.get("text") for e in self.drain("s-new") if e["type"] == "post"]
        self.assertEqual(texts, ["@新人 只做這一段"])
        self.assertEqual(self.core.history("s-new", self.room)[0]["type"], "room_created")

    def test_assignment_is_not_buried_under_a_long_backlog(self):
        # 房裡已經幾百則才進來：派工那則一定在第一批，舊的換成一則「還有幾則」，之後不再一批批補送
        for k in range(30):
            self.core.post("s-claude", self.room, f"舊訊息 {k}")
        self.core.move("s-cx1", "s-cx1", self.room)
        self.core.post("s-claude", self.room, "@codex-1 你的指派")
        got = self.core.listen("s-cx1", wait=0, limit=10)["events"]
        self.assertLessEqual(len(got), 10)
        self.assertEqual(got[0]["type"], "backlog")
        self.assertTrue(any(e.get("text") == "@codex-1 你的指派" for e in got))
        self.assertEqual(self.core.listen("s-cx1", wait=0)["events"], [])
        self.assertEqual(len([e for e in self.core.history("s-cx1", self.room) if e["type"] == "post"]), 31)   # 照樣看得到全部

    # ── 訊息與線頭 ─────────────────────────────────────

    def test_mention_opens_thread_and_their_post_closes_it(self):
        self.core.move("s-cx1", "s-cx1", self.room)
        event = self.core.post("s-claude", self.room, "@codex-1 看白板")
        self.assertEqual(event["mentions"], ["s-cx1"])
        open_threads = self.core.threads("s-claude", self.room)
        self.assertEqual([(t["whose"], t["kind"]) for t in open_threads], [("s-cx1", "mention")])
        self.core.post("s-cx1", self.room, "好，看了")
        self.assertEqual(self.core.threads("s-claude", self.room), [])

    def test_full_width_at_sign_mentions_too(self):
        # 中文輸入法常打出全形＠：一樣算點名
        self.core.move("s-cx1", "s-cx1", self.room)
        event = self.core.post("s-claude", self.room, "＠codex-1 看白板")
        self.assertEqual(event["mentions"], ["s-cx1"])

    def test_task_action_or_leaving_answers_the_mention(self):
        self.core.move("s-cx1", "s-cx1", self.room)
        self.core.move("s-cx2", "s-cx2", self.room)
        task = self.core.create_task("s-claude", self.room, "我要做 A", "做完")["id"]
        self.core.post("s-claude", self.room, "@codex-1 @codex-2 誰來領")
        self.core.claim("s-cx1", task)
        self.core.move("s-cx2", "s-cx2", None)
        self.assertEqual([t for t in self.core.threads("s-claude", self.room) if t["kind"] == "mention"], [])

    def test_repeat_mentions_keep_one_thread(self):
        self.core.move("s-cx1", "s-cx1", self.room)
        self.core.post("s-claude", self.room, "@codex-1 第一次")
        self.core.post("s-claude", self.room, "@codex-1 第二次")
        threads = self.core.threads("s-claude", self.room)
        self.assertEqual(len(threads), 1)
        self.assertEqual(threads[0]["text"], "@codex-1 第二次")

    def test_mentioning_someone_outside_the_room_does_nothing(self):
        self.core.post("s-claude", self.room, "@codex-2 你在嗎")
        self.assertEqual(self.core.threads("s-claude", self.room), [])

    def test_mentioning_user_lights_the_room(self):
        self.core.post("s-claude", self.room, f"@{USER} 這裡要你決定")
        self.assertEqual(self.core.room(USER, self.room)["lit"], 1)
        thread = self.core.threads(USER, self.room)[0]
        self.assertTrue(thread["needs_user"])
        self.core.post(USER, self.room, "照 A 做")
        self.assertEqual(self.core.room(USER, self.room)["lit"], 0)

    def test_every_event_says_who_said_it(self):
        self.core.post(USER, self.room, "嗨")
        event = self.core.history("s-claude", self.room)[-1]
        self.assertEqual((event["from"], event["from_name"], event["room_id"]), (USER, USER_NAME, self.room))

    # ── 監聽與勿擾 ─────────────────────────────────────

    def test_listen_skips_own_messages_and_advances(self):
        self.drain("s-claude")
        self.core.post("s-claude", self.room, "自己講的")
        self.assertEqual(self.drain("s-claude"), [])
        self.core.post(USER, self.room, "使用者 講的")
        self.assertEqual([e["text"] for e in self.drain("s-claude")], ["使用者 講的"])
        self.assertEqual(self.drain("s-claude"), [])

    def test_dnd_holds_messages_then_delivers_backlog(self):
        self.drain("s-claude")
        self.core.set_dnd(USER, "s-claude", True)
        self.core.post(USER, self.room, "一")
        self.core.post(USER, self.room, "二")
        got = self.core.listen("s-claude", wait=0)
        self.assertEqual((got["events"], got["dnd"]), ([], True))
        self.core.set_dnd(USER, "s-claude", False)
        self.assertEqual([e["text"] for e in self.drain("s-claude")], ["一", "二"])

    def test_waiting_listener_wakes_on_post(self):
        self.drain("s-claude")
        got = notified_by(self, self.core, lambda: self.core.listen("s-claude", wait=5),
                          lambda: self.core.post(USER, self.room, "醒醒"))
        self.assertEqual([e["text"] for e in got["events"]], ["醒醒"])

    def test_listening_is_presence(self):
        self.assertFalse(self.core.room(USER, self.room)["members"][0]["online"])
        self.drain("s-claude")
        self.assertTrue(self.core.room(USER, self.room)["members"][0]["online"])

    def test_state_survives_restart(self):
        self.core.post(USER, self.room, "存起來")
        again = Core(self._tmp.name)
        self.assertEqual(again.history(USER, self.room)[-1]["text"], "存起來")
        self.assertEqual(again.state["agents"]["s-claude"]["room_id"], self.room)

    # ── 白板與任務 ─────────────────────────────────────

    def test_only_owner_and_user_edit_whiteboard_and_create_tasks(self):
        self.core.move("s-cx1", "s-cx1", self.room)
        with self.assertRaises(RoomError):
            self.core.set_whiteboard("s-cx1", self.room, "亂改")
        with self.assertRaises(RoomError):
            self.core.create_task("s-cx1", self.room, "我要做", "做完")
        self.core.set_whiteboard(USER, self.room, "使用者 改的")
        self.assertEqual(self.core.whiteboard("s-cx1", self.room), "使用者 改的")

    def make_task(self):
        for s in ("s-cx1", "s-cx2"):
            self.core.move(s, s, self.room)
        return self.core.create_task("s-claude", self.room, "我要實作第 1 份規格", "測試全過")["id"]

    def test_task_flow_follows_acc_but_verifier_closes(self):
        task = self.make_task()
        self.assertEqual(self.core.tasks("s-cx1", self.room)[0]["verifier"], "s-claude")
        self.core.claim("s-cx1", task)
        with self.assertRaises(RoomError):
            self.core.claim("s-cx2", task)          # 只有一個人領得到
        with self.assertRaises(RoomError):
            self.core.submit("s-cx2", task, "不是我領的")
        self.core.submit("s-cx1", task, "交了 a.py，跑過測試")
        review = [t for t in self.core.threads("s-claude", self.room) if t["kind"] == "review"]
        self.assertEqual(review[0]["whose"], "s-claude")
        self.assertIn("已交、等待檢查", review[0]["text"])
        with self.assertRaises(RoomError):
            self.core.close_task("s-cx1", task, "achieved", "我自己說好")
        done = self.core.close_task("s-claude", task, "achieved", "逐條核對過")
        self.assertEqual((done["status"], done["closed_by"]), ("achieved", "s-claude"))
        self.assertEqual([t for t in self.core.threads("s-claude", self.room) if t["kind"] == "review"], [])
        actions = [h["action"] for h in self.core.state["tasks"][task]["history"]]
        self.assertEqual(actions, ["create", "claim", "submit", "achieved"])

    def test_park_returns_task_to_the_pool(self):
        task = self.make_task()
        self.core.claim("s-cx1", task)
        self.core.park_task("s-cx1", task, "先改別的")
        self.core.claim("s-cx2", task)
        self.assertEqual(self.core.state["tasks"][task]["holder"], "s-cx2")

    def test_revise_keeps_the_old_version(self):
        task = self.make_task()
        self.core.revise_task("s-claude", task, "我要實作第 1 份規格（含匯出）", "", "使用者 補了匯出")
        last = self.core.state["tasks"][task]["history"][-1]
        self.assertEqual(last["before"]["objective"], "我要實作第 1 份規格")
        self.assertEqual(self.core.state["tasks"][task]["criteria"], "測試全過")

    def test_failed_then_amend(self):
        task = self.make_task()
        self.core.claim("s-cx1", task)
        self.core.submit("s-cx1", task, "交了")
        self.core.close_task("s-claude", task, "failed", "少了匯出")
        self.core.amend_task(USER, task, "achieved", "匯出其實不在範圍內")
        self.assertEqual(self.core.state["tasks"][task]["status"], "achieved")

    def test_drop_only_by_owner(self):
        task = self.make_task()
        with self.assertRaises(RoomError):
            self.core.drop_task("s-cx1", task, "不想做")
        self.core.drop_task("s-claude", task, "不需要了")
        self.assertEqual(self.core.state["tasks"][task]["status"], "dropped")

    def test_task_events_reach_listeners(self):
        task = self.make_task()
        self.drain("s-cx1")
        self.core.claim("s-cx2", task)
        events = self.drain("s-cx1")
        self.assertEqual([(e["type"], e["action"]) for e in events if e["type"] == "task"], [("task", "claim")])

    def saves(self):
        return mock.patch.object(self.core, "_save", wraps=self.core._save)

    def test_idle_listening_does_not_rewrite_the_state_file(self):
        """轉送程式替每個成員掛一條長輪詢：沒有變動就不該整份存檔。"""
        self.core.move("s-cx1", "s-cx1", self.room)
        with self.saves() as save:
            for _ in range(3):
                self.core.listen("s-cx1", wait=0, triggers_only=True, consume=False, heartbeat=False)
            self.assertEqual(save.call_count, 0)
        self.core.post(USER, self.room, "@codex-1 來")
        with self.saves() as save:                                  # 轉送程式看到還沒送：一樣不用存
            got = self.core.listen("s-cx1", wait=0, triggers_only=True, consume=False, heartbeat=False)
            self.assertTrue(got["events"])
            self.assertEqual(save.call_count, 0)

    def test_moving_the_cursor_is_still_saved(self):
        self.core.move("s-cx1", "s-cx1", self.room)
        self.core.post(USER, self.room, "@codex-1 來")
        seq = self.core.listen("s-cx1", wait=0, consume=True, heartbeat=False)["events"][-1]["seq"]
        again = Core(self._tmp.name)
        self.assertEqual(again.state["agents"]["s-cx1"]["cursor"][self.room], seq)
        self.assertEqual(again.listen("s-cx1", wait=0, heartbeat=False)["events"], [])

    def test_ack_is_still_saved(self):
        """轉送程式 consume=0 看完，靠 ack 推游標：這一步一定要落地。"""
        self.core.move("s-cx1", "s-cx1", self.room)
        self.core.post(USER, self.room, "@codex-1 來")
        seq = self.core.listen("s-cx1", wait=0, consume=False, heartbeat=False)["events"][-1]["seq"]
        self.core.ack("s-cx1", self.room, seq)
        self.assertEqual(Core(self._tmp.name).state["agents"]["s-cx1"]["cursor"][self.room], seq)

    def test_heartbeat_is_saved_at_most_every_half_minute(self):
        self.core.listen("s-cx1", wait=0, heartbeat=True)
        with self.saves() as save:
            self.core.listen("s-cx2", wait=0, heartbeat=True)
            self.assertEqual(save.call_count, 0)
            self.core._heartbeat_saved = 0
            self.core.listen("s-cx2", wait=0, heartbeat=True)
            self.assertEqual(save.call_count, 1)
        self.assertTrue(self.core.state["agents"]["s-cx2"]["listening_at"])     # 畫面上的在不在還是即時的

if __name__ == "__main__":
    unittest.main()


class NewRoomPlacement(unittest.TestCase):
    """新房要放在現有房間群旁邊（看得到），但不能貼上別的房（會自動接上）。"""
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_first_rooms_without_positions_stay_unplaced(self):
        r = self.core.create_room(USER, "a")
        self.assertNotIn("pos", r)

    def touches(self, pos, rid):
        from rooms.core import NEW_ROOM_CLEAR
        return any(abs(r["pos"][0] - pos[0]) < NEW_ROOM_CLEAR and abs(r["pos"][1] - pos[1]) < NEW_ROOM_CLEAR
                   for k, r in self.core.state["rooms"].items() if k != rid and r.get("pos"))

    def test_new_room_goes_next_to_the_rooms_and_touches_nothing(self):
        a = self.core.create_room(USER, "a")["room_id"]
        b = self.core.create_room(USER, "b")["room_id"]
        self.core.set_room_pos(USER, a, 100, 200)
        self.core.set_room_pos(USER, b, 400, 500)
        for name in ("c", "d", "e"):
            r = self.core.create_room(USER, name)
            self.assertFalse(self.touches(r["pos"], r["room_id"]))
            self.assertEqual(self.core.neighbors(r["room_id"]), {})        # 不會自動接上
            near = min(abs(r["pos"][0] - x) + abs(r["pos"][1] - y) for x, y in ((100, 200), (400, 500)))
            self.assertLessEqual(near, 2 * NEW_ROOM_GAP)                    # 就在旁邊一格（斜的是兩個方向各一格）

    def test_hidden_rooms_far_away_do_not_pull_new_rooms_off_screen(self):
        # 2026-12-17：隱藏的房擺在很右邊，新房跟著跑到 x=2700，看得到的房都在 1000 以內
        a = self.core.create_room(USER, "a")["room_id"]
        far = self.core.create_room(USER, "far")["room_id"]
        self.core.set_room_pos(USER, a, 0, 0)
        self.core.set_room_pos(USER, far, 2400, 0)
        self.core.state["rooms"][far]["hidden"] = True
        r = self.core.create_room(USER, "new")
        self.assertLessEqual(abs(r["pos"][0]) + abs(r["pos"][1]), 2 * NEW_ROOM_GAP)


class QuoteCheck(unittest.TestCase):
    """原話查核：逐字吻合才回原文；時間、對話不對就查無；只給之後幾則，不給內容；每次都編號記錄。"""
    def setUp(self):
        import json as _json
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(self._tmp.name)
        turns = os.path.join(self._tmp.name, "turns")
        os.makedirs(turns)
        rows = [
            {"at": "2026-12-12T00:32:46+0800", "session": "aaaa1111-x", "who": "user", "text": "好 做吧，原話查核\n先做這個"},
            {"at": "2026-12-12T00:33:00+0800", "session": "aaaa1111-x", "who": "agent", "text": "收到，好 做吧"},
            {"at": "2026-12-12T00:40:00+0800", "session": "aaaa1111-x", "who": "user", "text": "等等先不要"},
            {"at": "2026-12-12T00:32:50+0800", "session": "bbbb2222-y", "who": "user", "text": "別的對話的話"},
        ]
        with open(os.path.join(turns, "2026-12.jsonl"), "w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(_json.dumps(r, ensure_ascii=False) + "\n")

    def tearDown(self):
        self._tmp.cleanup()

    def test_exact_quote_found_with_later_count_only(self):
        got = self.core.verify_quote("m1", "aaaa1111", "2026-12-12T00:35+08:00", "原話查核 先做這個")
        self.assertTrue(got["found"])
        self.assertEqual(got["at"], "2026-12-12T00:32:46+0800")
        self.assertIn("先做這個", got["text"])
        self.assertEqual(got["later_count"], 1)
        self.assertNotIn("等等先不要", json.dumps(got, ensure_ascii=False))

    def test_not_found_cases(self):
        self.assertFalse(self.core.verify_quote("m1", "aaaa1111", "2026-12-12T00:35+08:00", "原話查核先做那個")["found"])   # 字不同
        self.assertFalse(self.core.verify_quote("m1", "aaaa1111", "2026-12-12T02:00+08:00", "原話查核")["found"])          # 時間太遠
        self.assertFalse(self.core.verify_quote("m1", "bbbb2222", "2026-12-12T00:35+08:00", "原話查核")["found"])          # 別的對話
        self.assertFalse(self.core.verify_quote("m1", "aaaa1111", "2026-12-12T00:33+08:00", "收到，好")["found"])          # agent 說的不算

    def test_time_without_zone_means_the_records_local_time(self):
        self.assertTrue(self.core.verify_quote("m1", "aaaa1111", "2026-12-12T00:32", "原話查核")["found"])
        self.assertTrue(self.core.verify_quote("m1", "aaaa1111", "2026-12-12 00:35", "原話查核")["found"])

    def test_checks_are_numbered_and_logged_and_short_quotes_refused(self):
        a = self.core.verify_quote("m1", "aaaa1111", "2026-12-12T00:35+08:00", "原話查核")
        b = self.core.verify_quote("m1", "aaaa1111", "2026-12-12T00:35+08:00", "原話查核")
        self.assertEqual(b["check"], a["check"] + 1)
        with open(os.path.join(self._tmp.name, "quote_checks.jsonl"), encoding="utf-8") as fh:
            self.assertEqual(len(fh.readlines()), 2)
        with self.assertRaises(RoomError):
            self.core.verify_quote("m1", "aaaa1111", "", "好")            # 一個字沒給時間：擋（有時間的見 test_quotes）


class WindowsTest(unittest.TestCase):
    """轉送程式回報視窗開著：Codex、背景成員不會一直來聽房間，視窗開著也要算線上（網頁畫綠框）。"""
    def setUp(self):
        self.core = Core(tempfile.mkdtemp())
        self.core.register("s-cx", kind="codex", name="編曲")
        self.core.register("s-cl", kind="claude", name="挑音")

    def online(self, sid):
        return next(a for a in self.core.overview()["agents"] if a["session"] == sid)["online"]

    def test_open_window_counts_as_online_and_closing_it_does_not(self):
        self.assertFalse(self.online("s-cx"))
        self.core.set_windows(["s-cx", "不認識的"])
        self.assertTrue(self.online("s-cx"))
        self.assertFalse(self.online("s-cl"))
        self.core.set_windows([])                       # 視窗關了：下一次回報就不在名單上
        self.assertFalse(self.online("s-cx"))

    def test_report_expires_when_the_dispatcher_stops(self):
        from rooms import core as core_mod
        self.core.set_windows(["s-cx"])
        with mock.patch.object(core_mod.time, "time", return_value=time.time() + core_mod.ONLINE_SECONDS + 1):
            self.assertFalse(self.online("s-cx"))


class AutoNameTest(unittest.TestCase):
    """成員名字照它在 Claude／Codex 裡的對話名稱：只換房間自動取的名字，手動取的、派工取的不動。"""
    def setUp(self):
        self.core = Core(tempfile.mkdtemp())

    def name(self, sid):
        return self.core.state["agents"][sid]["name"]

    def test_new_conversation_takes_the_conversation_name(self):
        self.core.register("s-new-0001", kind="claude", name="agent-rooms", auto_name=True)
        got = self.core.set_auto_names({"s-new-0001": {"title": "房間工具自我叫醒測試", "cwd": "/h/agent-rooms"}})
        self.assertEqual(got["renamed"], {"s-new-0001": "房間工具自我叫醒測試"})
        self.core.set_auto_names({"s-new-0001": {"title": "換了主題", "cwd": "/h/agent-rooms"}})
        self.assertEqual(self.name("s-new-0001"), "換了主題")          # 還是自動的：跟著對話名稱走

    def test_old_conversations_with_an_automatic_name_are_renamed_too(self):
        for sid, name in (("abcd1234-x", "abcd1234"), ("s-folder", "v3-brazil"), ("s-manual", "編曲")):
            self.core.register(sid, kind="codex")
            self.core.state["agents"][sid]["name"] = name
            self.core.state["agents"][sid].pop("auto_name", None)      # 12-17 以前登記的沒有這個標記
        found = {sid: {"title": f"{sid} 的名稱", "cwd": "/h/v3-brazil"} for sid in ("abcd1234-x", "s-folder", "s-manual")}
        self.core.set_auto_names(found)
        self.assertEqual(self.name("abcd1234-x"), "abcd1234-x 的名稱")
        self.assertEqual(self.name("s-folder"), "s-folder 的名稱")
        self.assertEqual(self.name("s-manual"), "編曲")                 # 手動取的不動

    def test_manual_rename_and_spawned_members_are_left_alone(self):
        self.core.register("s-a", kind="claude", name="a-dir", auto_name=True)
        self.core.rename(USER, "s-a", "我取的")
        self.core.register("s-sp", kind="codex", name="標10b8", spawned_by=USER)
        self.core.state["agents"]["s-sp"]["name"] = "s-sp"[:8]
        self.core.set_auto_names({"s-a": {"title": "對話名稱"}, "s-sp": {"title": "對話名稱"}})
        self.assertEqual(self.name("s-a"), "我取的")
        self.assertEqual(self.name("s-sp"), "s-sp")

    def test_a_name_someone_else_has_gets_a_number(self):
        self.core.register("s-1", kind="claude", name="x1", auto_name=True)
        self.core.register("s-2", kind="claude", name="x2", auto_name=True)
        self.core.set_auto_names({"s-1": {"title": "同一個名稱"}, "s-2": {"title": "同一個名稱"}})
        self.assertEqual({self.name("s-1"), self.name("s-2")}, {"同一個名稱", "同一個名稱 2"})


class SelfMentionInTurnTest(unittest.TestCase):
    """一輪還在跑時寫到自己的名字（例如交代別人「好了 @我」）不叫醒自己；排程在那一輪結束後才發的照樣叫醒。"""
    def setUp(self):
        self.core = Core(tempfile.mkdtemp())
        self.core.register("s-me", kind="codex", name="編曲")
        self.core.register("s-other", kind="claude", name="挑音")
        self.room = self.core.create_room(USER, "測試")["room_id"]
        for sid in ("s-me", "s-other"):
            self.core.move(sid, sid, self.room)

    def test_mentioning_yourself_inside_your_own_turn_does_not_wake_you(self):
        ev = self.core.post("s-me", self.room, "@挑音 可以測了再 @編曲", in_turn=True)
        self.assertEqual(ev["wake"], ["s-other"])
        self.assertTrue(ev.get("self_in_turn"))
        self.assertNotIn("self_call", ev)

    def test_assigning_a_taken_role_switches_in_one_step(self):
        self.core.register("r1", "claude", "甲常駐"); self.core.register("r2", "claude", "乙測試")
        self.core.set_global(USER, "r1", "resident", alias="常駐")
        got = self.core.set_global(USER, "r2", "resident")             # 一行就換人
        self.assertEqual((got["alias"], got["replaced"]), ("常駐", ["甲常駐"]))
        self.assertNotIn("r1", self.core._globals())
        back = self.core.set_global(USER, "r1", "resident")             # 換回來也是一行
        self.assertEqual(back["replaced"], ["乙測試"])
        self.core.set_global(USER, "r2", "maintainer", alias="修")
        with self.assertRaises(RoomError):
            self.core.set_global(USER, "r2", "maintainer", alias="常駐")  # 別的職位的叫法不能搶

    def test_user_mentioning_a_global_role_in_its_own_desk_wakes_it_once(self):
        self.core.register("s-g", kind="claude", name="維修員")
        self.core.set_global(USER, "s-g", "maintainer")
        desk, _ = self.core._desk_room(USER, "s-g")
        ev = self.core.post(USER, desk, "@維修員 看一下")
        self.assertEqual(ev["wake"], ["s-g"])

    def test_a_scheduled_self_call_after_the_turn_still_wakes_you(self):
        ev = self.core.post("s-me", self.room, "@編曲 背景測試跑完了")
        self.assertIn("s-me", ev["wake"])
        self.assertTrue(ev.get("self_call"))


class UserPostSourceTest(unittest.TestCase):
    """掛使用者名字的發言記下從哪裡發：不是房間網頁打的，房裡標出來，也不算他親自回到房裡。"""
    def setUp(self):
        self.core = Core(tempfile.mkdtemp())
        self.core.register("s-a", kind="claude", name="甲")
        self.room = self.core.create_room(USER, "測試")["room_id"]
        self.core.move("s-a", "s-a", self.room)

    def test_page_posts_look_as_before(self):
        ev = self.core.post(USER, self.room, "@甲 你好", via="page")
        self.assertEqual(ev["from_name"], USER_NAME)
        self.assertNotIn("via", ev)

    def test_other_sources_are_labelled(self):
        ev = self.core.post(USER, self.room, "@甲 測試", via="挑 sample 頁面")
        self.assertEqual(ev["from_name"], f"{USER_NAME}（經由 挑 sample 頁面）")
        self.assertEqual(ev["from"], USER)                      # 權限照舊是使用者
        self.assertEqual(self.core.post(USER, self.room, "@甲 x", via="cli")["via"], "room 指令")
        self.assertIn("s-a", ev["wake"])

    def test_only_a_post_from_the_page_resumes_a_paused_room(self):
        self.core.state["rooms"][self.room]["paused"] = True
        self.core.post(USER, self.room, "@甲 程式發的", via="program")
        self.assertTrue(self.core.state["rooms"][self.room]["paused"])
        self.core.post(USER, self.room, "@甲 我回來了", via="page")
        self.assertFalse(self.core.state["rooms"][self.room]["paused"])


class AccountTest(unittest.TestCase):
    def test_reported_account_shows_with_the_member(self):
        core = Core(tempfile.mkdtemp())
        core.register("s-1", kind="codex", name="房效能")
        room = core.create_room(USER, "r")["room_id"]
        core.move("s-1", "s-1", room)
        self.assertEqual(core.set_accounts({"s-1": "work-2", "不認識": "x"})["changed"], 1)
        self.assertEqual(next(a for a in core.overview()["agents"] if a["session"] == "s-1")["account"], "work-2")
        self.assertEqual(core.room_view(USER, room)["members"][0]["account"], "work-2") if hasattr(core, "room_view") else None
        self.assertEqual(core.set_accounts({"s-1": "work-2"})["changed"], 0)       # 沒變不存檔


class FyiWakeTest(unittest.TestCase):
    """訊息已經 @ 了別人：判官順帶叫醒的只是讓他知道；被 @ 的照做，順帶叫醒的不做。"""
    def setUp(self):
        self.core = Core(tempfile.mkdtemp())
        for sid, name in (("s-a", "編曲"), ("s-b", "選音"), ("s-c", "選音測codex")):
            self.core.register(sid, kind="codex", name=name)
        self.room = self.core.create_room(USER, "r")["room_id"]
        for sid in ("s-a", "s-b", "s-c"):
            self.core.move(sid, sid, self.room)

    def test_extra_wakes_on_a_message_that_names_someone_are_fyi(self):
        judged = {"probs": {"選音": 0.2, "選音測codex": 0.75}}
        ev = self.core.post("s-a", self.room, "@選音 注意選音測codex 改了程式", judged=judged)
        self.assertEqual(ev["wake"], ["s-b", "s-c"])
        self.assertEqual(ev["fyi"], ["s-c"])
        from rooms.cli import FYI_NOTE, line_for
        self.assertIn(FYI_NOTE, line_for(ev, "r", "s-c"))
        self.assertNotIn(FYI_NOTE, line_for(ev, "r", "s-b"))          # 被 @ 的照常
        self.assertNotIn(FYI_NOTE, line_for(ev, "r"))

    def test_without_any_mention_the_judges_pick_is_who_it_is_for(self):
        ev = self.core.post("s-a", self.room, "誰可以幫忙看一下測試", judged={"probs": {"選音": 0.8, "選音測codex": 0.1}})
        self.assertEqual(ev["wake"], ["s-b"])
        self.assertNotIn("fyi", ev)


class MemberSettingsTest(unittest.TestCase):
    def test_background_members_show_their_model(self):
        core = Core(tempfile.mkdtemp())
        core.register("s-bg", kind="codex", name="背景")
        core.register("s-win", kind="claude", name="視窗")
        core.set_accounts({}, {"s-bg": {"model": "m-1", "effort": "high"}})
        agents = {a["session"]: a for a in core.overview()["agents"]}
        self.assertEqual((agents["s-bg"]["model"], agents["s-bg"]["effort"], agents["s-bg"]["background"]), ("m-1", "high", True))
        self.assertEqual((agents["s-win"]["model"], agents["s-win"]["background"]), ("", False))
        core.set_accounts({}, {})                               # 不再是背景成員（例如移出房間、設定檔刪了）
        self.assertFalse(next(a for a in core.overview()["agents"] if a["session"] == "s-bg")["background"])


class RoleTitleTest(unittest.TestCase):
    """兩個全域職位的叫法：使用者可改、沒人當也記著、指定時用它、改名時現任跟著改。"""
    def setUp(self):
        self.core = Core(tempfile.mkdtemp())
        self.core.register("s-a", kind="claude", name="甲")
        self.core.register("s-b", kind="codex", name="乙")

    def test_defaults_and_editing_without_holder(self):
        self.assertEqual(self.core.overview()["role_titles"], {"maintainer": "維修", "resident": "常駐"})
        self.core.set_role_title(USER, "resident", "管家")
        self.assertEqual(self.core.overview()["role_titles"]["resident"], "管家")
        with self.assertRaises(RoomError):
            self.core.set_role_title(USER, "maintainer", "管家")        # 跟另一個職位撞名
        with self.assertRaises(RoomError):
            self.core.set_role_title(USER, "maintainer", "甲")          # 跟某個對話撞名
        with self.assertRaises(RoomError):
            self.core.set_role_title("s-a", "maintainer", "工具人")      # 只有使用者能改

    def test_title_and_name_are_separate(self):
        self.core.set_role_title(USER, "maintainer", "工具人")
        self.core.set_global(USER, "s-a", "maintainer")
        self.assertEqual(self.core.name_of("s-a"), "甲")                 # 名字不動
        self.assertEqual(self.core.overview()["globals"]["s-a"]["alias"], "工具人")
        self.core.set_role_title(USER, "maintainer", "修理")             # 改職位：只改叫法
        self.assertEqual((self.core.name_of("s-a"), self.core.overview()["globals"]["s-a"]["alias"]), ("甲", "修理"))
        self.core.rename(USER, "s-a", "阿甲")                            # 改名：只改名字
        self.assertEqual(self.core.overview()["globals"]["s-a"]["alias"], "修理")
        room = self.core.create_room(USER, "房")["room_id"]
        self.core.move(USER, "s-b", room)
        for call in ("@修理 壞了", "@阿甲 壞了"):
            self.assertIn("s-a", self.core.post("s-b", room, call)["wake"])
        self.core.set_global(USER, "s-a", "")
        self.assertEqual(self.core.name_of("s-a"), "阿甲")
        self.assertEqual(self.core.overview()["role_titles"]["maintainer"], "修理")   # 職位叫法留著

    def test_old_data_takes_the_holders_alias(self):
        self.core.set_global(USER, "s-b", "resident", alias="菲")
        self.core.state.pop("role_titles", None)
        self.assertEqual(self.core.role_titles()["resident"], "菲")
