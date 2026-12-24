"""待辦：記事本（使用者的草稿）、看板管理者、看板（一個專案一張卡），以及行程的可見範圍與每輪帶給 agent 的內容。"""
import contextlib
import datetime
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

_tmp = tempfile.mkdtemp(prefix="rooms-test-data-")
os.environ.setdefault("ROOMS_DATA_DIR", _tmp)
REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from rooms import cli, core as core_mod, server  # noqa: E402
from rooms.core import Core, RoomError  # noqa: E402
from rooms.identity import USER  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.core = Core(pathlib.Path(self.tmp.name))
        self.addCleanup(self.stop_notebook_timer, self.core)
        c = self.core
        for sid in ("maint", "resi", "m1", "m2", "loose"):
            c.register(sid, "claude", sid)
        c.set_global(USER, "maint", "maintainer")
        c.set_global(USER, "resi", "resident")
        self.r1 = c.create_room(USER, "甲房")["room_id"]
        self.r2 = c.create_room(USER, "乙房")["room_id"]
        c.move(USER, "m1", self.r1)
        c.move(USER, "m2", self.r2)

    def stop_notebook_timer(self, core):
        """取消這個核心的記事本計時器（同一個資料夾上每多開一個會計時的核心，都要各登記一次）；已經開始跑的等它跑完：它發完那則還會寫 gates.json，這時候刪暫存資料夾會刪不掉。"""
        timer = getattr(core, "_notebook_wait", None)
        if timer:
            timer.cancel()
            timer.join(10)

    def card(self, title="專案", rooms=(), rows=()):
        card = self.core.plan_add(USER, title, rooms=rooms)
        for row in rows:
            card = self.core.plan_row_add(USER, card["id"], row)
        return card


class BoardRights(Base):
    def test_card_fields_ids_and_restart(self):
        card = self.card("網站改版", [self.r1], [{"text": "畫草圖", "status": "doing", "room": self.r1, "note": "等素材"}])
        self.assertEqual(card["id"], "P1")
        self.assertEqual(card["status"], "todo")
        self.assertEqual(card["rooms"], [self.r1])
        self.assertIsNone(card["pos"])
        self.assertEqual(card["rows"][0]["status"], "doing")
        self.assertTrue(card["by"] and card["at"])
        self.assertEqual(self.core.plan_add(USER, "第二張")["id"], "P2")
        again = Core(pathlib.Path(self.tmp.name)).plan(USER)["cards"]
        self.assertEqual([c["id"] for c in again], ["P1", "P2"])

    def test_no_room_card_is_allowed(self):
        self.assertEqual(self.core.plan_add(USER, "還沒有房間的事")["rooms"], [])

    def test_unknown_room_status_or_task_is_refused(self):
        with self.assertRaises(RoomError):
            self.core.plan_add(USER, "x", rooms=["R99"])
        with self.assertRaises(RoomError):
            self.core.plan_add(USER, "x", status="maybe")
        card = self.card()
        with self.assertRaises(RoomError):
            self.core.plan_row_add(USER, card["id"], {"text": "x", "task": "T9"})
        with self.assertRaises(RoomError):
            self.core.plan_row_add(USER, card["id"], {"text": " "})

    def test_globals_read_and_write_everything(self):
        card = self.card("甲", [self.r1])
        self.card("沒房")
        for sid in ("maint", "resi"):
            self.assertEqual(len(self.core.plan(sid)["cards"]), 2)
        self.core.plan_set("resi", card["id"], title="甲改", status="doing", rooms=[self.r1, self.r2])
        self.core.plan_row_add("maint", card["id"], {"text": "一列"})
        got = self.core.plan(USER)["cards"][0]
        self.assertEqual((got["title"], got["status"], got["rooms"], len(got["rows"])), ("甲改", "doing", [self.r1, self.r2], 1))
        self.assertEqual(got["by"], "maint")

    def test_member_sees_only_cards_of_own_room(self):
        self.card("甲的", [self.r1])
        self.card("乙的", [self.r2])
        self.card("兩房", [self.r1, self.r2])
        self.card("沒房")
        self.assertEqual([c["title"] for c in self.core.plan("m1")["cards"]], ["甲的", "兩房"])
        self.assertEqual([c["title"] for c in self.core.plan("m2")["cards"]], ["乙的", "兩房"])
        self.assertEqual(self.core.plan("loose")["cards"], [])
        self.assertFalse(self.core.plan("m1")["admin"])

    def test_member_cannot_change_cards_or_other_rooms_rows(self):
        card = self.card("兩房", [self.r1, self.r2], [{"text": "甲的列", "room": self.r1}, {"text": "乙的列", "room": self.r2},
                                                      {"text": "沒房的列"}])
        other = self.card("乙的", [self.r2], [{"text": "乙", "room": self.r2}])
        for call in (lambda: self.core.plan_add("m1", "x"),
                     lambda: self.core.plan_set("m1", card["id"], status="done"),
                     lambda: self.core.plan_remove("m1", card["id"]),
                     lambda: self.core.plan_row_add("m1", other["id"], {"text": "x"}),           # 看不到的卡不能加列
                     lambda: self.core.plan_row_add("m1", card["id"], {"text": "x", "room": self.r2}),  # 新列不能標別房
                     lambda: self.core.plan_row_remove("m1", card["id"], 1),                     # 刪列只限使用者、全域角色
                     lambda: self.core.plan_row_set("m1", card["id"], 2, {"status": "done"}),     # 別房的列
                     lambda: self.core.plan_row_set("m1", card["id"], 1, {"room": self.r2}),
                     lambda: self.core.plan_set("m1", card["id"], rank=1, rank_room=self.r1),     # 排名只限使用者、全域角色
                     lambda: self.core.plan_row_set("m1", other["id"], 1, {"status": "done"})):  # 看不到的卡
            with self.assertRaises(RoomError) as hit:
                call()
            self.assertEqual(hit.exception.status, 403)

    def test_assigned_room_adds_and_edits_rows_with_a_log(self):
        card = self.card("派給甲", [self.r1], [{"text": "原本的", "room": self.r1}, {"text": "沒房的"}])
        got = self.core.plan_row_add("m1", card["id"], {"text": "新加的", "status": "doing"})
        self.assertEqual(got["rows"][-1]["text"], "新加的")
        got = self.core.plan_row_set("m1", card["id"], 1, {"text": "改過的"})
        got = self.core.plan_row_set("m1", card["id"], 2, {"status": "done", "note": "好了"})   # 沒標房的列也能改
        self.assertEqual((got["rows"][0]["text"], got["rows"][1]["status"]), ("改過的", "done"))
        log = [e for e in got["log"] if e["by"] == "m1"]
        self.assertEqual([(e["action"], e["row"], e["by"]) for e in log], [("add", 3, "m1"), ("set", 1, "m1"), ("set", 2, "m1")])
        self.assertEqual((log[1]["before"]["text"], log[1]["after"]["text"]), ("原本的", "改過的"))
        self.assertIsNone(log[0]["before"])
        later = datetime.datetime.fromisoformat(got["rows"][0]["at"]) + datetime.timedelta(seconds=1)
        with mock.patch.object(core_mod, "_now", return_value=later.isoformat()):
            self.core.plan_row_set("m1", card["id"], 1, {"text": "改過的"})  # 跨秒重送，內容沒變也不記
        self.assertEqual(len([e for e in self.core.plan("m1")["cards"][0]["log"] if e["by"] == "m1"]), 3)

    def test_member_reports_progress_on_own_rows(self):
        card = self.card("甲的", [self.r1], [{"text": "做 A", "room": self.r1}])
        got = self.core.plan_row_set("m1", card["id"], 1, {"status": "blocked", "note": "等金鑰"})
        self.assertEqual((got["rows"][0]["status"], got["rows"][0]["note"]), ("blocked", "等金鑰"))
        self.assertEqual(got["by"], "m1")
        self.core.plan_row_set("m1", card["id"], 1, {"note": ""})
        self.assertNotIn("note", self.core.plan(USER)["cards"][0]["rows"][0])

    def test_owner_away_still_counts_as_own_room(self):
        self.core.set_owner(USER, self.r1, "m2")           # m2 在乙房、負責甲房
        card = self.card("甲的", [self.r1], [{"text": "做 A", "room": self.r1}])
        self.assertEqual([c["id"] for c in self.core.plan("m2")["cards"]], [card["id"]])
        self.core.plan_row_set("m2", card["id"], 1, {"status": "done"})

    def test_drag_position_keeps_last_editor(self):
        card = self.card("甲")
        self.core.plan_set("resi", card["id"], title="甲二")
        moved = self.core.plan_set(USER, card["id"], pos={"x": 12.34, "y": -5})
        self.assertEqual(moved["pos"], {"x": 12.3, "y": -5.0})
        self.assertEqual(moved["by"], "resi")

    def test_rows_set_and_remove(self):
        card = self.card("甲", rows=[{"text": "一"}, {"text": "二"}])
        self.core.plan_row_set(USER, card["id"], 2, {"text": "二改", "room": self.r2, "task": ""})
        self.assertEqual(self.core.plan(USER)["cards"][0]["rows"][1]["room"], self.r2)
        self.core.plan_row_set(USER, card["id"], 2, {"room": ""})
        self.assertNotIn("room", self.core.plan(USER)["cards"][0]["rows"][1])
        self.core.plan_row_remove(USER, card["id"], 1)
        self.assertEqual([r["text"] for r in self.core.plan(USER)["cards"][0]["rows"]], ["二改"])
        with self.assertRaises(RoomError):
            self.core.plan_row_set(USER, card["id"], 5, {"status": "done"})


class Rank(Base):
    """優先序＝房內排名：卡在它連的每間房各排第幾（1 最優先），沒連房的卡另成全域一組。"""

    def ranks(self, group):
        """這一組照名次排的卡號。"""
        cards = [c for c in self.core.plan(USER)["cards"] if group in (c.get("rank") or {})]
        got = sorted(cards, key=lambda c: c["rank"][group])
        self.assertEqual([c["rank"][group] for c in got], list(range(1, len(got) + 1)))     # 不重複、從 1 連續
        return [c["id"] for c in got]

    def test_new_cards_go_last_in_each_room_and_global(self):
        self.card("甲一", [self.r1])
        self.card("甲乙", [self.r1, self.r2])
        self.card("沒房", [])
        self.card("又沒房", [])
        self.assertEqual(self.ranks(self.r1), ["P1", "P2"])
        self.assertEqual(self.ranks(self.r2), ["P2"])
        self.assertEqual(self.ranks("_"), ["P3", "P4"])
        self.assertEqual(self.core.plan(USER)["cards"][1]["rank"], {self.r1: 2, self.r2: 1})

    def test_jumping_the_queue_pushes_the_rest_back(self):
        for t in "一二三四":
            self.card(t, [self.r1])
        self.core.plan_set(USER, "P4", rank=1)                       # 只連一間房：可以不寫房號
        self.assertEqual(self.ranks(self.r1), ["P4", "P1", "P2", "P3"])
        self.core.plan_set(USER, "P4", rank=3, rank_room=self.r1)
        self.assertEqual(self.ranks(self.r1), ["P1", "P2", "P4", "P3"])
        self.core.plan_set(USER, "P1", rank=99, rank_room=self.r1)     # 超過就排最後
        self.assertEqual(self.ranks(self.r1), ["P2", "P4", "P3", "P1"])
        again = Core(pathlib.Path(self.tmp.name))                      # 重開還在
        self.assertEqual([c["rank"] for c in again.plan(USER)["cards"]], [{self.r1: 4}, {self.r1: 1}, {self.r1: 3}, {self.r1: 2}])

    def test_rank_is_per_room(self):
        self.card("甲", [self.r1])
        self.card("兩房", [self.r1, self.r2])
        self.card("乙", [self.r2])
        self.core.plan_set(USER, "P2", rank=2, rank_room=self.r2)
        self.assertEqual(self.ranks(self.r2), ["P3", "P2"])
        self.assertEqual(self.ranks(self.r1), ["P1", "P2"])             # 別間房不受影響
        with self.assertRaises(RoomError) as hit:
            self.core.plan_set(USER, "P2", rank=1)                     # 連好幾間：要指定哪一間
        self.assertIn("要指定", str(hit.exception))
        with self.assertRaises(RoomError):
            self.core.plan_set(USER, "P1", rank=1, rank_room=self.r2)  # 不在那間房
        with self.assertRaises(RoomError):
            self.core.plan_set(USER, "P1", rank=0)
        with self.assertRaises(RoomError):
            self.core.plan_set(USER, "P1", rank="第一")

    def test_leaving_a_room_closes_the_gap_and_joining_goes_last(self):
        for t in "一二三":
            self.card(t, [self.r1])
        self.card("乙一", [self.r2])
        self.core.plan_set(USER, "P1", rooms=[self.r2])               # 從甲房移到乙房
        self.assertEqual(self.ranks(self.r1), ["P2", "P3"])            # 甲房後面的往前補
        self.assertEqual(self.ranks(self.r2), ["P4", "P1"])            # 乙房排最後
        self.core.plan_set(USER, "P2", rooms=[])                       # 拿掉房間：進全域那組
        self.assertEqual(self.ranks(self.r1), ["P3"])
        self.assertEqual(self.ranks("_"), ["P2"])
        self.core.plan_set(USER, "P2", rank=1, rank_room="_")          # 全域寫 _
        self.core.plan_remove(USER, "P4")
        self.assertEqual(self.ranks(self.r2), ["P1"])                  # 刪卡也補位

    def test_old_high_mid_low_becomes_rank(self):
        plan = self.core.state["plan"] = {"keeper": "resident", "seq": 5, "cards": {}}
        for n, (pri, rooms) in enumerate([("low", [self.r1]), (None, [self.r1]), ("high", [self.r1, self.r2]), ("mid", []), ("high", [])], 1):
            plan["cards"][f"P{n}"] = {"id": f"P{n}", "title": str(n), "status": "todo", "rooms": rooms, "pos": None,
                                       "rows": [{"text": "列", "status": "todo", "priority": "high"}], **({"priority": pri} if pri else {})}
        self.assertEqual(self.ranks(self.r1), ["P3", "P1", "P2"])         # 高、低、未定
        self.assertEqual(self.ranks(self.r2), ["P3"])
        self.assertEqual(self.ranks("_"), ["P5", "P4"])
        cards = self.core.plan(USER)["cards"]
        self.assertFalse(any("priority" in c for c in cards))
        self.assertFalse(any("priority" in r for c in cards for r in c["rows"]))

    def test_rows_have_no_priority_and_old_param_is_refused_over_http(self):
        card = self.card("甲", [self.r1], [{"text": "一", "priority": "high"}])
        self.assertNotIn("priority", card["rows"][0])
        self.assertNotIn("priority", core_mod.PLAN_ROW_FIELDS)

    def test_member_cannot_rank(self):
        card = self.card("甲", [self.r1])
        self.card("甲二", [self.r1])
        with self.assertRaises(RoomError) as hit:
            self.core.plan_set("m1", card["id"], rank=2)
        self.assertEqual(hit.exception.status, 403)
        self.core.plan_set("maint", card["id"], rank=2)                 # 全域角色可以
        self.assertEqual(self.ranks(self.r1), ["P2", "P1"])

    def test_summaries_carry_room_rank(self):
        self.card("急的", [self.r1], [{"text": "甲要做的", "room": self.r1}])
        self.card("兩房", [self.r1, self.r2])
        self.card("沒房", [])
        self.core.plan_set(USER, "P2", rank=1, rank_room=self.r1)
        keeper = cli.keeper_plan_text(self.core.plan("maint"))
        self.assertIn(f"P1 急的｜還沒開始｜{self.r1} 第 2 優先｜{self.r1}", keeper)
        self.assertIn(f"P2 兩房｜還沒開始｜{self.r1} 第 1 優先、{self.r2} 第 1 優先｜", keeper)
        self.assertIn("P3 沒房｜還沒開始｜全域 第 1 優先｜還沒有房間", keeper)
        member = cli.room_plan_text(self.core.plan("m2"), self.r2)
        self.assertIn(f"P2 兩房（還沒開始・{self.r2} 第 1 優先）", member)     # 成員只看到自己房的名次
        self.assertNotIn(f"{self.r1} 第", member)
        self.assertIn(f"甲要做的（{self.r1}）", cli.room_plan_text(self.core.plan("m1"), self.r1))
        self.core.set_owner(USER, self.r1, "m1")
        self.assertIn(f"（{self.r1} 第 2 優先）", self.core.plan_start(USER, "P1", dry=True)["text"].splitlines()[0])


class Stacking(Base):
    """疊卡：card["after"]＝接在哪張後面（在等它）。"""

    def test_attach_detach_and_restart(self):
        a, b = self.card("第二版"), self.card("看板")
        got = self.core.plan_set(USER, b["id"], after=a["id"].lower())
        self.assertEqual(got["after"], a["id"])
        self.assertEqual(Core(pathlib.Path(self.tmp.name)).plan(USER)["cards"][1]["after"], a["id"])      # 存在核心
        self.assertNotIn("after", self.core.plan_set(USER, b["id"], after=""))
        self.assertNotIn("after", self.core._plan_card(b["id"]))

    def test_one_front_only_self_cycle_done_unknown_refused(self):
        p1, p2, p3 = self.card("一"), self.card("二"), self.card("三")
        self.core.plan_set(USER, p2["id"], after=p1["id"])
        self.core.plan_set(USER, p3["id"], after=p2["id"])
        with self.assertRaises(RoomError) as hit:
            self.core.plan_set(USER, p1["id"], after=p3["id"])          # 間接成環
        self.assertIn("一圈", str(hit.exception))
        with self.assertRaises(RoomError):
            self.core.plan_set(USER, p1["id"], after=p2["id"])          # 直接成環
        with self.assertRaises(RoomError):
            self.core.plan_set(USER, p1["id"], after=p1["id"])          # 自己
        with self.assertRaises(RoomError):
            self.core.plan_set(USER, p1["id"], after="P99")
        self.assertNotIn("after", self.core._plan_card(p1["id"]))
        self.core.plan_set(USER, p3["id"], after=p1["id"])              # 一張卡只接一張：換一張就是改接
        self.assertEqual(self.core._plan_card(p3["id"])["after"], p1["id"])
        p4 = self.card("結案的")
        self.core.plan_set(USER, p4["id"], status="done")
        with self.assertRaises(RoomError):
            self.core.plan_set(USER, p3["id"], after=p4["id"])          # 不用等已結案的卡

    def test_front_done_frees_followers_and_status_change_clears(self):
        p1, p2, p3 = self.card("第二版"), self.card("看板"), self.card("更後面")
        self.core.plan_set(USER, p2["id"], after=p1["id"])
        self.core.plan_set(USER, p3["id"], after=p2["id"])
        self.core.plan_set(USER, p1["id"], status="done")
        c2, c3 = self.core._plan_card(p2["id"]), self.core._plan_card(p3["id"])
        self.assertNotIn("after", c2)
        self.assertEqual(c2["freed"]["after"], p1["id"])
        self.assertEqual(c3["after"], p2["id"])                          # 只放開直接接在後面的
        keeper = cli.keeper_plan_text(self.core.plan("maint"))
        self.assertIn(f"前面那張已結案、可以動了：{p2['id']}", keeper.splitlines()[1])
        self.assertIn(f"{p2['id']} 看板｜還沒開始｜全域 第 1 優先｜還沒有房間｜0 列｜{p1['id']} 已結案，可以動了", keeper)
        self.assertIn(f"{p3['id']} 更後面｜還沒開始｜全域 第 2 優先｜還沒有房間｜0 列｜接在 {p2['id']}「看板」後面（等 {p2['id']}）", keeper)
        self.core.plan_set(USER, p2["id"], status="doing")
        self.assertNotIn("freed", self.core._plan_card(p2["id"]))
        self.assertNotIn("可以動了", cli.keeper_plan_text(self.core.plan("maint")))
        self.core.plan_set(USER, p3["id"], status="done")               # 沒人接在後面也不會出錯
        p4 = self.card("再一張")
        self.core.plan_set(USER, p4["id"], after=p2["id"])
        self.core.plan_set(USER, p2["id"], status="done")
        self.core.plan_set(USER, p4["id"], after="")                    # 拆開（知道了）也清掉提醒
        self.assertNotIn("freed", self.core._plan_card(p4["id"]))

    def test_removing_front_reattaches_to_its_front(self):
        p1, p2, p3, p4 = self.card("一"), self.card("二"), self.card("三"), self.card("四")
        self.core.plan_set(USER, p2["id"], after=p1["id"])
        self.core.plan_set(USER, p3["id"], after=p2["id"])
        self.core.plan_set(USER, p4["id"], after=p3["id"])
        self.core.plan_remove(USER, p2["id"])                           # 中間那張刪掉：鏈不斷
        self.assertEqual(self.core._plan_card(p3["id"])["after"], p1["id"])
        self.core.plan_remove(USER, p1["id"])                           # 底那張刪掉：拆下來，不標「可以動了」
        c3 = self.core._plan_card(p3["id"])
        self.assertNotIn("after", c3)
        self.assertNotIn("freed", c3)
        self.assertEqual(self.core._plan_card(p4["id"])["after"], p3["id"])

    def test_rights_same_as_editing_card(self):
        p1, p2 = self.card("甲", [self.r1]), self.card("甲二", [self.r1])
        with self.assertRaises(RoomError) as hit:
            self.core.plan_set("m1", p2["id"], after=p1["id"])
        self.assertEqual(hit.exception.status, 403)
        self.assertEqual(self.core.plan_set("resi", p2["id"], after=p1["id"])["after"], p1["id"])

    def test_member_view_and_start_text_say_waiting(self):
        front, back = self.card("第二版", [self.r2]), self.card("看板", [self.r1])
        self.core.plan_set(USER, back["id"], after=front["id"])
        member = self.core.plan("m1")["cards"]
        self.assertNotIn("after_title", member[0])                       # 成員看不到乙房的卡：只寫卡號
        self.assertIn(f"P2 看板（還沒開始・{self.r1} 第 1 優先・接在 P1 後面（等 P1））", cli.room_plan_text(self.core.plan("m1"), self.r1))
        self.assertEqual(self.core.plan(USER)["cards"][1]["after_title"], "第二版")
        self.core.set_owner(USER, self.r1, "m1")
        self.assertIn("這張卡接在 P1 後面（等 P1）", self.core.plan_start(USER, back["id"], dry=True)["text"])


class OpenCount(Base):
    def test_overview_counts_open_cards_visible_to_actor(self):
        self.card("甲", [self.r1])
        self.card("乙", [self.r2])
        done = self.card("結案的", [self.r1])
        self.core.plan_set(USER, done["id"], status="done")
        self.assertEqual(self.core.overview(USER)["plan_open"], 2)
        self.assertEqual(self.core.overview("m1")["plan_open"], 1)        # 成員只算看得到的


class StartFromBoard(Base):
    """開始做：使用者從看板把卡或某一列送進它連的房間。"""

    def setUp(self):
        super().setUp()
        self.core.set_owner(USER, self.r1, "m1")
        self.core.set_owner(USER, self.r2, "m2")

    def posts(self, rid):
        return [e for e in self.core.events.get(rid, []) if e["type"] == "post"]

    def desk_of(self, sid):
        return next((r for r, room in self.core.state["rooms"].items() if room.get("desk") == sid), None)

    def test_only_user_can_start(self):
        card = self.card("甲", [self.r1])
        for sid in ("maint", "resi", "m1", "loose", ""):
            with self.assertRaises(RoomError) as hit:
                self.core.plan_start(sid, card["id"])
            self.assertEqual(hit.exception.status, 403)
        self.assertEqual(self.posts(self.r1), [])

    def test_card_start_mentions_owner_and_lists_open_rows(self):
        card = self.card("網站改版", [self.r1], [{"text": "畫草圖", "status": "done", "room": self.r1},
                                                  {"text": "寫文案 @m2 幫看", "room": self.r2, "note": "等素材", "status": "blocked"},
                                                  {"text": "等法務"}])
        got = self.core.plan_start(USER, card["id"])
        post = self.posts(self.r1)[-1]
        self.assertEqual(post["from"], USER)
        self.assertTrue(post["text"].startswith("@m1 "))
        self.assertEqual(post["mentions"], ["m1"])
        self.assertEqual(post["wake"], ["m1"])                     # 列裡寫的 @m2 不會被叫醒
        self.assertIn("網站改版", post["text"])
        self.assertIn("整張卡", post["text"])
        self.assertNotIn("畫草圖", post["text"])                   # 已結案的列不列
        self.assertIn("寫文案", post["text"])
        self.assertIn("等素材", post["text"])
        self.assertIn("等法務", post["text"])
        self.assertEqual(post["text"].splitlines()[-1], f"看板 {card['id']}")
        self.assertEqual(post["via"], "看板")
        self.assertEqual(got["card"]["status"], "doing")
        self.assertEqual(got["card"]["sent"][-1]["room"], self.r1)
        self.assertTrue(got["card"]["sent"][-1]["at"])
        self.assertEqual(Core(pathlib.Path(self.tmp.name)).plan(USER)["cards"][0]["sent"][-1]["room"], self.r1)

    def test_status_only_moves_from_todo(self):
        card = self.card("卡", [self.r1])
        self.core.plan_set(USER, card["id"], status="blocked")
        self.assertEqual(self.core.plan_start(USER, card["id"])["card"]["status"], "blocked")

    def test_row_start_goes_to_row_room_and_moves_that_row(self):
        card = self.card("卡", [self.r1], [{"text": "甲的", "room": self.r1}, {"text": "乙的", "room": self.r2, "note": "附檔"}])
        got = self.core.plan_start(USER, card["id"], row=2)
        self.assertEqual(self.posts(self.r1), [])
        post = self.posts(self.r2)[-1]
        self.assertTrue(post["text"].startswith("@m2 "))
        self.assertIn("第 2 列", post["text"])
        self.assertIn("乙的", post["text"])
        self.assertIn("附檔", post["text"])
        self.assertNotIn("甲的", post["text"])
        self.assertEqual(post["text"].splitlines()[-1], f"看板 {card['id']} 第 2 列")
        self.assertEqual(got["card"]["rows"][1]["status"], "doing")
        self.assertEqual(got["card"]["rows"][0]["status"], "todo")
        self.assertEqual(got["card"]["status"], "doing")             # 開始做其中一列，卡也跟著開始
        self.assertEqual(got["card"]["sent"][-1], {"room": self.r2, "at": post["at"], "row": 2})
        # 列沒標房：照卡連的房送
        self.core.plan_row_add(USER, card["id"], {"text": "沒標房的"})
        self.core.plan_start(USER, card["id"], row=3)
        self.assertIn("沒標房的", self.posts(self.r1)[-1]["text"])

    def test_many_rooms_ask_which_one(self):
        card = self.card("兩房", [self.r1, self.r2])
        dry = self.core.plan_start(USER, card["id"], dry=True)
        self.assertTrue(dry["choose"])
        self.assertEqual([t["room"] for t in dry["targets"]], [self.r1, self.r2])
        self.assertEqual([t["to_name"] for t in dry["targets"]], ["m1", "m2"])
        self.assertEqual(self.posts(self.r1) + self.posts(self.r2), [])          # 預覽不送
        with self.assertRaises(RoomError) as hit:
            self.core.plan_start(USER, card["id"])
        self.assertEqual(hit.exception.status, 409)
        with self.assertRaises(RoomError):
            self.core.plan_start(USER, card["id"], room="R99")
        self.core.plan_start(USER, card["id"], room=self.r2)
        self.assertEqual((len(self.posts(self.r1)), len(self.posts(self.r2))), (0, 1))
        got = self.core.plan_start(USER, card["id"], room="all")
        self.assertEqual((len(self.posts(self.r1)), len(self.posts(self.r2))), (1, 2))
        self.assertEqual([s["room"] for s in got["sent"]], [self.r1, self.r2])

    def test_no_room_goes_to_keeper_desk(self):
        self.core.set_plan_keeper(USER, "resident")
        card = self.card("還沒有房間的事", [], [{"text": "想一想"}])
        dry = self.core.plan_start(USER, card["id"], dry=True)
        self.assertEqual([(t["to"], t["desk"]) for t in dry["targets"]], [("resi", True)])
        got = self.core.plan_start(USER, card["id"])
        desk = self.desk_of("resi")
        self.assertTrue(desk)
        post = self.posts(desk)[-1]
        self.assertIn("resi", post["wake"])
        self.assertIn("還沒有房間的事", post["text"])
        self.assertIsNone(self.desk_of("maint"))                     # 不是管理者的全域角色不收
        self.assertEqual(got["card"]["sent"][-1]["room"], desk)
        self.assertEqual(got["card"]["status"], "doing")
        self.core.set_global(USER, "resi", "")                       # 沒人當管理者：講清楚，不默默丟掉
        with self.assertRaises(RoomError) as hit:
            self.core.plan_start(USER, card["id"])
        self.assertEqual(hit.exception.status, 409)

    def test_room_owned_by_user_mentions_nobody(self):
        r3 = self.core.create_room(USER, "丙房")["room_id"]
        self.core.move(USER, "loose", r3)
        card = self.card("丙", [r3])
        self.core.plan_start(USER, card["id"])
        post = self.posts(r3)[-1]
        self.assertFalse(post["text"].startswith("@"))
        self.assertEqual(post["mentions"], [])
        self.assertEqual(post["wake"], ["loose"])                   # 房裡沒人負責：照一般規則叫醒房裡的人


class Notebook(Base):
    def setUp(self):
        super().setUp()
        self.core.set_plan_keeper(USER, "maintainer")    # 這組測試從維修當管理者開始；預設是常駐

    def test_only_user_writes_and_only_globals_read(self):
        self.core.set_notebook(USER, "買牛奶")
        for sid in ("maint", "resi"):
            self.assertEqual(self.core.notebook(sid)["text"], "買牛奶")
        for sid in ("m1", "loose", ""):
            with self.assertRaises(RoomError) as hit:
                self.core.notebook(sid)
            self.assertEqual(hit.exception.status, 403)
        for sid in ("maint", "resi", "m1"):
            with self.assertRaises(RoomError):
                self.core.set_notebook(sid, "改掉")
        self.assertTrue(self.core.notebook(USER)["at"])

    def test_keeper_setting(self):
        with tempfile.TemporaryDirectory() as fresh:
            self.assertEqual(Core(pathlib.Path(fresh)).plan(USER)["keeper"], "resident")   # 預設是常駐
        with self.assertRaises(RoomError):
            self.core.set_plan_keeper("maint", "maintainer")
        with self.assertRaises(RoomError):
            self.core.set_plan_keeper(USER, "someone")
        self.core.set_plan_keeper(USER, "maintainer")
        self.assertEqual(Core(pathlib.Path(self.tmp.name)).plan(USER)["keeper"], "maintainer")

    def desk_posts(self, sid):
        rid = next((r for r, room in self.core.state["rooms"].items() if room.get("desk") == sid), None)
        return [e for e in self.core.events.get(rid, []) if e["type"] == "post"] if rid else []

    def test_wakes_keeper_once_after_settling(self):
        with mock.patch.object(core_mod, "NOTEBOOK_SETTLE", 3600):
            self.core.set_notebook(USER, "第一版")
            self.core.set_notebook(USER, "第一版，再補一句")
            self.core._notebook_wait.cancel()
            now = time.time()
            self.assertEqual(self.core._notebook_settle(now + 10), [])       # 還沒停夠久
            self.core._notebook_wait.cancel()
            self.assertEqual(self.desk_posts("maint"), [])
            self.assertEqual(self.core._notebook_settle(now + 3601), ["maint"])
            self.assertEqual(self.core._notebook_settle(now + 9999), [])     # 同一次只叫一次
        posts = self.desk_posts("maint")
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["wake"], ["maint"])
        self.assertIn("第一版，再補一句", posts[0]["text"])
        self.assertTrue(posts[0]["notebook"])
        self.assertEqual(self.desk_posts("resi"), [])                          # 另一個全域角色不叫
        got = self.core.listen("maint", wait=0)
        self.assertTrue(any(e.get("notebook") for e in got["events"]))

    def test_same_text_does_not_wake(self):
        with mock.patch.object(core_mod, "NOTEBOOK_SETTLE", 3600):
            self.core.set_notebook(USER, "x")
            self.core._notebook_wait.cancel()
            self.core._notebook_settle(time.time() + 3601)
            self.assertFalse(self.core.set_notebook(USER, "x")["changed"])
            self.assertEqual(self.core._notebook_settle(time.time() + 9999), [])

    def test_real_timer_fires_after_quiet_period(self):
        with mock.patch.object(core_mod, "NOTEBOOK_SETTLE", 0.3):
            self.core.set_plan_keeper(USER, "resident")
            self.core.set_notebook(USER, "一")
            time.sleep(0.15)
            self.core.set_notebook(USER, "一二")          # 還在停頓期內又改：從這次重新算
            time.sleep(0.2)
            self.assertEqual(self.desk_posts("resi"), [])
            deadline = time.monotonic() + 3               # 系統校時會往前跳幾秒，不能用 time.time() 算期限
            while not self.desk_posts("resi") and time.monotonic() < deadline:
                time.sleep(0.05)
        posts = self.desk_posts("resi")
        self.assertEqual(len(posts), 1)
        self.assertIn("一二", posts[0]["text"])
        self.assertEqual(self.desk_posts("maint"), [])

    def test_long_notebook_sends_the_first_3000_chars(self):
        with mock.patch.object(core_mod, "NOTEBOOK_SETTLE", 3600):
            self.core.set_notebook(USER, "字" * 5000)
            self.core._notebook_wait.cancel()
            self.core._notebook_settle(time.time() + 3601)
        text = self.desk_posts("maint")[0]["text"]
        self.assertIn("字" * 3000, text)
        self.assertNotIn("字" * 3001, text)
        self.assertIn("room plan notebook", text)

    def test_notebook_post_is_not_a_quote(self):
        with mock.patch.object(core_mod, "NOTEBOOK_SETTLE", 3600):
            self.core.set_notebook(USER, "你去當甲房的負責人")
            self.core._notebook_wait.cancel()
            self.core._notebook_settle(time.time() + 3601)
        self.assertIsNone(self.core._recent_user_words("m1", "你去當甲房的負責人"))

    def test_pending_notebook_survives_a_restart(self):
        with mock.patch.object(core_mod, "NOTEBOOK_SETTLE", 0.2):
            self.core.set_notebook(USER, "重啟前")
            self.core._notebook_wait.cancel()
            again = Core(pathlib.Path(self.tmp.name))
            self.addCleanup(self.stop_notebook_timer, again)      # pending 一開始就改成 False，那則和存檔還在後面
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and (again.state.get("notebook") or {}).get("pending"):
                time.sleep(0.05)
        self.assertFalse(again.state["notebook"]["pending"])


class CalendarRooms(Base):
    def test_rooms_are_stored_and_checked(self):
        event = self.core.calendar_add(USER, "2030-01-01", "甲房開會", rooms=[self.r1, self.r1])
        self.assertEqual(event["rooms"], [self.r1])
        self.assertNotIn("rooms", self.core.calendar_add(USER, "2030-01-01", "大家的"))
        with self.assertRaises(RoomError):
            self.core.calendar_add(USER, "2030-01-01", "x", rooms=["R99"])

    def test_member_text_shows_only_own_room_events(self):
        day = datetime.date.today().isoformat()
        ov = {"calendar": [{"id": "C1", "date": day, "time": "", "title": "甲房的", "note": "", "rooms": ["R1"]},
                           {"id": "C2", "date": day, "time": "", "title": "沒寫房", "note": ""},
                           {"id": "C3", "date": day, "time": "", "title": "乙房的", "note": "", "rooms": ["R2"]}]}
        member = cli.calendar_text(ov, "R1")
        self.assertIn("甲房的", member)
        self.assertNotIn("沒寫房", member)
        self.assertNotIn("乙房的", member)
        self.assertEqual(cli.calendar_text(ov, "R5"), "")
        everyone = cli.calendar_text(ov)
        for title in ("甲房的", "沒寫房", "乙房的"):
            self.assertIn(title, everyone)


class HookText(Base):
    def setUp(self):
        super().setUp()
        self.core.set_plan_keeper(USER, "maintainer")    # 這組測試從維修當管理者開始；預設是常駐

    """hook 從核心拿總覽和看板；這裡把 _quick 接到同一個核心。"""

    def quick(self, method, path, params, body=None):
        actor = params.get("as", "")
        if path == "/api/overview":
            return self.core.overview()
        if path == "/api/plan":
            return self.core.plan(actor)
        if path == "/api/rooms":
            return self.core.list_rooms(actor)
        if path == "/api/listen":
            return self.core.listen(params["session"], wait=0, consume=False)
        return None

    def run_hook(self, session):
        out = io.StringIO()
        payload = json.dumps({"session_id": session, "hook_event_name": "UserPromptSubmit", "prompt": "嗨"})
        with mock.patch.object(cli, "_quick", self.quick), mock.patch.object(cli, "_ack_shown"), \
                mock.patch.object(cli, "_in_background", lambda *jobs: [job() for job in jobs]), \
                mock.patch.object(sys, "stdin", io.StringIO(payload)), contextlib.redirect_stdout(out), \
                mock.patch.dict(os.environ, {"ROOMS_DISPATCHED": ""}):
            cli.hook()
        text = out.getvalue()
        return json.loads(text)["hookSpecificOutput"]["additionalContext"] if text else ""

    def test_member_gets_projects_of_this_room_only(self):
        self.card("甲的專案", [self.r1, self.r2], [{"text": "甲要做的", "room": self.r1, "status": "blocked", "note": "等人"},
                                                    {"text": "乙要做的", "room": self.r2}])
        self.card("乙的專案", [self.r2])
        text = self.run_hook("m1")
        self.assertIn("這間房相關的專案", text)
        self.assertIn("甲的專案", text)
        self.assertIn("甲要做的", text)
        self.assertIn("卡住", text)
        self.assertNotIn("乙要做的", text)
        self.assertNotIn("乙的專案", text)

    def test_member_without_projects_gets_none(self):
        self.card("乙的專案", [self.r2])
        self.assertNotIn("這間房相關的專案", self.run_hook("m1"))

    def test_member_calendar_is_filtered(self):
        day = datetime.date.today().isoformat()
        self.core.calendar_add(USER, day, "甲房的行程", rooms=[self.r1])
        self.core.calendar_add(USER, day, "大家的行程")
        text = self.run_hook("m1")
        self.assertIn("甲房的行程", text)
        self.assertNotIn("大家的行程", text)
        glob = self.run_hook("maint")
        self.assertIn("甲房的行程", glob)
        self.assertIn("大家的行程", glob)

    def test_only_keeper_gets_board_summary_in_order(self):
        self.card("看得到的卡", [self.r1], [{"text": "一"}, {"text": "二"}])
        text = self.run_hook("maint")
        self.assertIn("看板摘要", text)
        self.assertIn("P1 看得到的卡｜還沒開始｜" + self.r1 + " 第 1 優先｜" + self.r1 + "｜2 列", text)
        self.assertLess(text.index("看板摘要"), text.index("各房間現況"))
        self.assertNotIn("看板摘要", self.run_hook("resi"))
        self.core.set_plan_keeper(USER, "resident")
        self.assertIn("看板摘要", self.run_hook("resi"))
        self.assertNotIn("看板摘要", self.run_hook("maint"))

    def test_summary_comes_after_calls(self):
        self.card("卡")
        self.core.post("m1", self.r1, "@maint 幫忙")
        text = self.run_hook("maint")
        self.assertLess(text.index("找你的訊息"), text.index("看板摘要"))

    def test_keeper_context_stays_within_budget(self):
        for i in range(300):
            self.core.plan_add(USER, f"很長的專案標題{i}" + "字" * 150, rooms=[self.r1])
        for i in range(30):
            self.core.post("m1", self.r1, "@maint " + "話" * 500)
        text = self.run_hook("maint")
        self.assertLessEqual(len(text), cli.CONTEXT_BUDGET)
        self.assertIn("看板摘要", text)
        self.assertIn("room plan", text)

    def test_member_projects_are_capped(self):
        for i in range(100):
            self.card(f"專案{i}" + "字" * 100, [self.r1], [{"text": "列" * 200, "room": self.r1}])
        text = cli.room_plan_text(self.core.plan("m1"), self.r1)
        self.assertLessEqual(len(text), cli.PLAN_BUDGET)
        self.assertIn("沒放進來", text)

    def test_dispatch_prompts_carry_room_projects(self):
        from rooms import dispatch
        self.card("甲的專案", [self.r1], [{"text": "甲要做的", "room": self.r1}])
        room = next(r for r in self.core.list_rooms(USER) if r["room_id"] == self.r1)

        def call(method, path, **params):
            return self.quick(method, path, params)
        with mock.patch.object(dispatch, "call", call):
            for render in (dispatch.render, dispatch.render_claude):
                text = render(room, "m1", [])
                self.assertIn("甲的專案", text)
                self.assertIn("甲要做的", text)
            self.assertIn("room_plan_row_set", dispatch.render(room, "m1", []))


class HttpAndCli(Base):
    def setUp(self):
        super().setUp()
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.core))
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(self.http.shutdown)
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}"

    def req(self, method, path, **body):
        data = json.dumps(body, ensure_ascii=False).encode() if method == "POST" else None
        if method == "GET":
            path += "?" + "&".join(f"{k}={v}" for k, v in body.items())
        request = urllib.request.Request(self.url + path, data=data, method=method, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=5) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as error:
            return error.code, json.load(error)

    def room(self, *args, stdin=None):
        env = {**os.environ, "ROOMS_URL": self.url, "PYTHONDONTWRITEBYTECODE": "1"}
        env.pop("ROOMS_USER_ID", None)
        got = subprocess.run([sys.executable, "-m", "rooms.cli", *args], cwd=REPO, env=env, input=stdin,
                             capture_output=True, text=True, timeout=20)
        return got.returncode, got.stdout + got.stderr

    def test_http_routes(self):
        status, got = self.req("POST", "/api/plan", **{"as": USER, "title": "卡", "rooms": [self.r1]})
        self.assertEqual(status, 200)
        cid = got["result"]["id"]
        self.assertEqual(self.req("POST", f"/api/plan/{cid}/rows", **{"as": USER, "text": "列", "room": self.r1})[0], 200)
        self.assertEqual(self.req("POST", f"/api/plan/{cid}/rows/1", **{"as": "m1", "status": "done"})[0], 200)
        self.assertEqual(self.req("POST", f"/api/plan/{cid}/rows/1", **{"as": "m2", "status": "todo"})[0], 403)
        self.assertEqual(self.req("POST", f"/api/plan/{cid}", **{"as": USER, "pos": {"x": 5, "y": 6}})[1]["result"]["pos"], {"x": 5.0, "y": 6.0})
        self.assertEqual(self.req("GET", "/api/plan", **{"as": "m2"})[1]["result"]["cards"], [])
        self.assertEqual(self.req("POST", "/api/plan/notebook", **{"as": "maint", "text": "x"})[0], 403)
        with mock.patch.object(core_mod, "NOTEBOOK_SETTLE", 3600):
            self.assertEqual(self.req("POST", "/api/plan/notebook", **{"as": USER, "text": "筆記"})[0], 200)
            self.core._notebook_wait.cancel()
        self.assertEqual(self.req("GET", "/api/plan/notebook", **{"as": "m1"})[0], 403)
        self.assertEqual(self.req("GET", "/api/plan/notebook", **{"as": "resi"})[1]["result"]["text"], "筆記")
        self.assertEqual(self.req("POST", "/api/plan/keeper", **{"as": "m1", "kind": "resident"})[0], 403)
        self.assertEqual(self.req("POST", f"/api/plan/{cid}/rows/1/delete", **{"as": USER})[0], 200)
        self.assertEqual(self.req("POST", f"/api/plan/{cid}/delete", **{"as": USER})[0], 200)
        self.assertEqual(self.req("GET", "/api/plan")[0], 403)                 # 沒帶身分
        cid = self.req("POST", "/api/plan", **{"as": USER, "title": "送出去", "rooms": [self.r1]})[1]["result"]["id"]
        other = self.req("POST", "/api/plan", **{"as": USER, "title": "也在甲", "rooms": [self.r1]})[1]["result"]["id"]
        self.assertEqual(self.req("POST", f"/api/plan/{other}", **{"as": USER, "rank": 1, "rank_room": self.r1})[1]["result"]["rank"], {self.r1: 1})
        self.assertEqual(self.req("POST", f"/api/plan/{other}", **{"as": "m1", "rank": 2})[0], 403)
        self.assertEqual(self.req("POST", f"/api/plan/{other}", **{"as": USER, "after": cid})[1]["result"]["after"], cid)
        self.assertEqual(self.req("POST", f"/api/plan/{cid}", **{"as": USER, "after": other})[0], 400)      # 成環
        self.assertNotIn("after", self.req("POST", f"/api/plan/{other}", **{"as": USER, "after": ""})[1]["result"])
        status, got = self.req("POST", f"/api/plan/{cid}", **{"as": USER, "priority": "low"})          # 舊參數：講清楚改成什麼
        self.assertEqual(status, 400)
        self.assertIn("rank", got["error"])
        self.assertEqual(self.req("POST", "/api/plan/start", **{"as": "maint", "id": cid})[0], 403)
        status, got = self.req("POST", "/api/plan/start", **{"as": USER, "id": cid, "dry": True})
        self.assertEqual((status, got["result"]["targets"][0]["room"]), (200, self.r1))
        self.assertFalse([e for e in self.core.events[self.r1] if e["type"] == "post"])
        status, got = self.req("POST", "/api/plan/start", **{"as": USER, "id": cid})
        self.assertEqual((status, got["result"]["card"]["status"]), (200, "doing"))

    def test_deadline_cli(self):
        self.core.set_owner(USER, self.r1, "m1")
        self.card("專案", [self.r1], [{"text": "送件"}])
        host = ["--session", "m1"]
        card, row = ["plan", "set", "P1"], ["plan", "row", "P1", "set", "1"]
        for cmd, due in ((card, "2027-01-15T21:00"), (row, "2027-01-10")):
            code, out = self.room(*cmd, "--deadline", due, *host)
            self.assertEqual(code, 0, out)
            self.assertIn(due, out)
            self.assertNotEqual(self.room(*cmd, "--deadline", "2027-02-29", *host)[0], 0)
            self.assertNotEqual(self.room(*cmd, "--deadline", due, "--no-deadline", *host)[0], 0)
        self.assertNotEqual(self.room(*card, "--title", "改名", "--no-deadline", *host)[0], 0)
        out = self.room("plan", *host)[1]
        self.assertIn("2027-01-15T21:00", out)
        self.assertIn("2027-01-10", out)
        for cmd in (row, card):
            self.assertEqual(self.room(*cmd, "--no-deadline", *host)[0], 0)
        self.assertNotIn("截止", self.room("plan", *host)[1])

    def test_cli_commands(self):
        code, out = self.room("plan", "add", "網站改版", "--room", self.r1, "--room", self.r2, "--status", "doing", "--user")
        self.assertEqual(code, 0, out)
        self.assertIn(f"P1 網站改版［進行中・{self.r1} 第 1 優先、{self.r2} 第 1 優先］", out)
        code, out = self.room("plan", "row", "P1", "add", "-", "--room", self.r1, "--note", "要 $13.10", "--user",
                              stdin="寫 `README` 的 $HOME 段落\n")
        self.assertEqual(code, 0, out)
        self.assertIn("寫 `README` 的 $HOME 段落", out)
        code, out = self.room("plan", "row", "P1", "set", "1", "--status", "blocked", "--note", "等審稿", "--session", "m1")
        self.assertEqual(code, 0, out)
        self.assertIn("[卡住]", out)
        code, out = self.room("plan", "row", "P1", "set", "1", "--room", self.r2, "--session", "m1")
        self.assertNotEqual(code, 0)                           # 列的房間由使用者或全域角色改
        code, out = self.room("plan", "--session", "m2")
        self.assertIn("P1 網站改版", out)
        self.assertIn("寫 `README`", out)                      # 乙房成員看得到卡上全部的列（卡含乙房）
        code, out = self.room("plan", "set", "P1", "--no-room", "--user")
        self.assertIn("房間：還沒有", out)
        code, out = self.room("plan", "--session", "m2")
        self.assertIn("沒有跟你房間有關的卡", out)
        self.assertEqual(self.room("plan", "add", "乙的事", "--room", self.r2, "--user")[0], 0)     # P2：乙房第 1
        code, out = self.room("plan", "set", "P1", "--title", "新標題", "--room", self.r2, "--user")
        self.assertIn(f"P1 新標題［進行中・{self.r2} 第 2 優先］", out)                  # 進乙房排最後
        code, out = self.room("plan", "set", "P1", "--rank", self.r2, "1", "--user")
        self.assertEqual(code, 0, out)
        self.assertIn(f"{self.r2} 第 1 優先", out)
        code, out = self.room("plan", "set", "P1", "--rank", "2", "--user")             # 只連一間房：只寫數字
        self.assertIn(f"{self.r2} 第 2 優先", out)
        self.assertNotEqual(self.room("plan", "set", "P1", "--rank", "1", "--session", "m2")[0], 0)   # 成員不能排
        self.assertNotEqual(self.room("plan", "set", "P1", "--priority", "high", "--user")[0], 0)     # 舊參數沒了
        self.assertNotEqual(self.room("plan", "row", "P1", "add", "x", "--priority", "low", "--user")[0], 0)
        code, out = self.room("plan", "row", "P1", "add", "第二列", "--user")
        self.assertEqual(code, 0, out)
        code, out = self.room("plan", "set", "P2", "--after", "p1", "--user")       # 疊卡：P2 接在 P1 後面
        self.assertEqual(code, 0, out)
        self.assertIn("接在 P1「新標題」後面（等 P1）", out)
        self.assertNotEqual(self.room("plan", "set", "P1", "--after", "P2", "--user")[0], 0)     # 成環
        self.assertNotEqual(self.room("plan", "set", "P2", "--after", "P1", "--no-after", "--user")[0], 0)
        self.assertNotEqual(self.room("plan", "set", "P2", "--no-after", "--session", "m2")[0], 0)   # 成員不能拆
        code, out = self.room("plan", "set", "P2", "--no-after", "--user")
        self.assertEqual(code, 0, out)
        self.assertNotIn("接在", out)
        self.assertEqual(self.room("plan", "rm", "P2", "--user")[0], 0)
        self.assertEqual(self.room("plan", "row", "P1", "rm", "2", "--user")[0], 0)
        self.assertEqual(self.room("plan", "row", "P1", "rm", "1", "--user")[0], 0)
        self.assertNotEqual(self.room("plan", "keeper", "resident", "--session", "maint")[0], 0)
        self.assertEqual(self.room("plan", "keeper", "resident", "--user")[0], 0)
        with mock.patch.object(core_mod, "NOTEBOOK_SETTLE", 3600):
            self.core.set_notebook(USER, "記事本全文")
            self.core._notebook_wait.cancel()
        code, out = self.room("plan", "notebook", "--session", "resi")
        self.assertEqual((code, out.strip()), (0, "記事本全文"))
        self.assertNotEqual(self.room("plan", "notebook", "--session", "m1")[0], 0)
        self.assertEqual(self.room("plan", "rm", "P1", "--user")[0], 0)
        code, out = self.room("cal", "add", "2030-01-01", "甲房會議", "--room", self.r1, "--room", self.r2, "--user")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.core.calendar()[0]["rooms"], [self.r1, self.r2])
        code, out = self.room("cal", "--user")
        self.assertIn(f"［{self.r1}、{self.r2}］", out)


class McpTools(unittest.TestCase):
    def test_mcp_stdio_suite_including_plan_tools(self):
        """adapters/mcp/test_mcp.py：自己開一個暫存核心，逐一呼叫每個工具（含看板）。"""
        env = {k: v for k, v in os.environ.items() if k != "ROOMS_USER_ID"}
        with tempfile.TemporaryDirectory() as state:
            env["ROOMS_STATE_DIR"] = state
            got = subprocess.run([sys.executable, str(REPO / "adapters/mcp/test_mcp.py")], cwd=REPO, env=env,
                                 capture_output=True, text=True, timeout=120)
        self.assertEqual(got.returncode, 0, got.stdout[-2000:] + got.stderr[-2000:])
        self.assertIn("PASS plan tools", got.stdout)


class Approve(Base):
    """看板的「同意」：使用者本人勾；主持、全域角色代勾要附他的原話，查無就拒絕（docs/resident-wake.md 第 2 節）。"""
    WORDS = "第一列跟第三列都做，第二列先放著"

    def setUp(self):
        super().setUp()
        self.core.set_owner(USER, self.r1, "m1")
        self.p = self.card("專案", [self.r1, self.r2], [{"text": "一", "room": self.r1}, {"text": "二", "room": self.r2}, {"text": "三"}])["id"]

    def rows(self):
        return self.core.plan(USER)["cards"][0]["rows"]

    def approved(self):
        return [i for i, r in enumerate(self.rows(), 1) if "approved" in r]

    def refused(self, status, call):
        before = self.rows()
        with self.assertRaises(RoomError) as got:
            call()
        self.assertEqual(got.exception.status, status, str(got.exception))
        self.assertEqual(self.rows(), before)

    def test_user_marks_and_removes_without_a_quote(self):
        row = self.core.plan_approve(USER, self.p, [2])["rows"][1]
        self.assertEqual(set(row["approved"]), {"by", "at", "quote", "state"})
        self.assertEqual([row["approved"][k] for k in ("by", "quote", "state")], [USER, "", "ok"])
        self.assertIsNotNone(datetime.datetime.fromisoformat(row["approved"]["at"]).tzinfo)
        self.assertEqual(self.approved(), [2])
        again = Core(pathlib.Path(self.tmp.name)).plan(USER)["cards"][0]["rows"]
        self.assertIn("approved", again[1])                    # 重啟還在
        self.assertNotIn("approved", self.core.plan_approve(USER, self.p, [2], on=False)["rows"][1])
        self.assertEqual(self.approved(), [])

    def test_lead_and_global_role_mark_several_rows_with_one_quote(self):
        self.core.post(USER, self.r1, self.WORDS)
        self.core.plan_approve("m1", self.p, [3, 1, 1], "第一列跟第三列都做")
        self.assertEqual(self.approved(), [1, 3])
        for n in (0, 2):
            self.assertEqual({k: self.rows()[n]["approved"][k] for k in ("by", "quote")}, {"by": "m1", "quote": "第一列跟第三列都做"})
        self.assertEqual([[(e["from"], e["to"], e["quote"]["place"]) for e in r.get("approve_log", ())] for r in self.rows()],
                         [[("none", "ok", self.r1)], [], [("none", "ok", self.r1)]])
        self.core.plan_approve("resi", self.p, [2], "第一列跟第三列都做")      # 常駐不用在房裡
        self.assertEqual(self.approved(), [1, 2, 3])

    def test_missing_or_unknown_quote_changes_nothing(self):
        self.core.post("m1", self.r1, "使用者說全部都可以做")                   # 別人說的不算他的原話
        for quote, status in ((None, 400), ("", 400), ("使用者說全部都可以做", 403), ("他從來沒講過這句", 403)):
            for who in ("m1", "resi"):
                self.refused(status, lambda: self.core.plan_approve(who, self.p, [1, 3], quote))

    def test_only_leads_of_linked_rooms_and_not_other_rooms_rows(self):
        self.core.post(USER, self.r1, self.WORDS)
        self.core.register("m3", "claude", "m3")
        self.core.move(USER, "m3", self.r1)
        self.refused(403, lambda: self.core.plan_approve("m3", self.p, [1], self.WORDS))        # 同房的一般成員
        self.refused(403, lambda: self.core.plan_approve("m1", self.p, [1, 2], self.WORDS))     # 有一列標別房：整批不動
        self.refused(404, lambda: self.core.plan_approve(USER, self.p, [1, 9]))
        self.refused(400, lambda: self.core.plan_approve(USER, self.p, []))

    def test_removing_for_the_user_needs_a_quote_except_ones_own_mark(self):
        self.core.post(USER, self.r1, self.WORDS)
        self.core.plan_approve(USER, self.p, [1])
        self.refused(400, lambda: self.core.plan_approve("m1", self.p, [1], on=False))
        self.core.plan_approve("m1", self.p, [3], self.WORDS)
        self.core.plan_approve("m1", self.p, [3], on=False)                    # 自己勾錯的
        self.assertEqual(self.approved(), [1])
        self.core.plan_approve("m1", self.p, [1], "第二列先放著", on=False)
        self.assertEqual(self.approved(), [])

    def test_marking_again_keeps_the_first_basis(self):
        self.core.post(USER, self.r1, self.WORDS)
        self.core.plan_approve(USER, self.p, [1])
        self.core.plan_approve("m1", self.p, [1, 3], self.WORDS)
        self.assertEqual([self.rows()[n]["approved"]["by"] for n in (0, 2)], [USER, "m1"])

    def test_a_row_changed_since_it_was_seen_is_not_marked(self):
        self.core.plan_row_remove(USER, self.p, 1)                             # 畫面上的第 1 列已經不是那一列
        self.refused(409, lambda: self.core.plan_approve(USER, self.p, [1], seen=["一"]))
        self.core.plan_approve(USER, self.p, [1], seen=["二"])
        self.assertEqual(self.approved(), [1])

    def test_other_edits_keep_it_and_cannot_forge_it(self):
        fake = {"by": USER, "at": "2026-12-25T00:00:00+00:00", "quote": ""}
        self.core.plan_row_set("m1", self.p, 1, {"note": "x", "approved": fake, "approve_log": [fake]})
        self.core.plan_row_add("m1", self.p, {"text": "四", "approved": fake})
        self.core.plan_add("resi", "另一張", rows=[{"text": "五", "approved": fake}])
        self.assertFalse([r for c in self.core.plan(USER)["cards"] for r in c["rows"] if "approved" in r])
        self.core.plan_approve(USER, self.p, [1])
        self.core.plan_row_set("m1", self.p, 1, {"status": "doing"})
        self.assertEqual(self.approved(), [1])

    def test_text_changed_by_someone_else_turns_it_stale(self):
        c = self.core
        c.plan_approve(USER, self.p, [1, 3])
        c.plan_row_set("m1", self.p, 1, {"status": "doing", "note": "x", "deadline": "2027-01-15", "text": "一"})
        c.plan_row_set(USER, self.p, 1, {"text": "一（使用者改的）"})
        self.assertEqual(self.rows()[0]["approved"]["state"], "ok")
        c.plan_row_set("m1", self.p, 1, {"text": "換成別的事"})
        c.plan_row_set("resi", self.p, 1, {"text": "又換一次"})
        got = self.rows()[0]
        self.assertEqual([got["approved"][k] for k in ("by", "state", "changed_by", "old_text")], [USER, "stale", "resi", "一（使用者改的）"])
        self.assertTrue(got["approved"]["changed_at"])
        self.assertEqual([(e["by"], e["from"], e["to"], e["text"]) for e in got["approve_log"]],
                         [(USER, "none", "ok", "一"), ("m1", "ok", "stale", "換成別的事")])
        c.plan_row_set("m1", self.p, 1, {"text": "一（使用者改的）"})            # 改回同意當時的文字
        self.assertEqual(set(self.rows()[0]["approved"]), {"by", "at", "quote", "state"})
        self.assertEqual(self.rows()[2]["approved"]["state"], "ok")               # 別列不受影響

    def test_words_said_before_the_change_cannot_approve_the_new_text(self):
        c = self.core
        clock = lambda s: mock.patch.object(core_mod, "_now", lambda: f"2026-12-25T10:00:{s:02d}+08:00")
        with clock(1):
            c.post(USER, self.r1, self.WORDS)
            c.plan_approve("m1", self.p, [1], self.WORDS)
        with clock(5):
            c.plan_row_set("m1", self.p, 1, {"text": "換成別的事"})
        self.refused(403, lambda: c.plan_approve("m1", self.p, [1, 3], self.WORDS))
        c.plan_approve("m1", self.p, [1], on=False)                                # 先收回再拿舊話勾，一樣不行
        self.refused(403, lambda: c.plan_approve("m1", self.p, [1], self.WORDS))
        with clock(9):
            c.post(USER, self.r1, "好，新的內容也可以做")
            c.plan_approve("m1", self.p, [1], "新的內容也可以做")
        self.assertEqual(self.rows()[0]["approved"]["state"], "ok")

    def test_undo_goes_back_one_step_including_to_stale(self):
        c = self.core
        c.plan_approve(USER, self.p, [1])
        c.plan_approve_undo(USER, self.p, 1)
        self.assertEqual(self.approved(), [])
        self.refused(409, lambda: c.plan_approve_undo(USER, self.p, 1))            # 復原不能再復原
        c.plan_approve(USER, self.p, [1])
        c.plan_row_set("m1", self.p, 1, {"text": "換成別的事"})
        self.refused(409, lambda: c.plan_approve_undo(USER, self.p, 1))            # 最後一次變動不是他做的
        stale = self.rows()[0]["approved"]
        for on in (True, False):
            c.plan_approve(USER, self.p, [1], on=on)
            self.refused(403, lambda: c.plan_approve_undo("m1", self.p, 1))
            c.plan_approve_undo(USER, self.p, 1)
            self.assertEqual(self.rows()[0]["approved"], stale)
        c.plan_approve(USER, self.p, [1])
        c.plan_row_set(USER, self.p, 1, {"text": "使用者再改"})
        self.refused(409, lambda: c.plan_approve_undo(USER, self.p, 1))            # 文字已經不是當時那樣

    def test_http_and_command_line(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.core))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.core.post(USER, self.r1, self.WORDS)

        def room(*args, who="m1"):
            out = io.StringIO()
            with mock.patch.object(cli, "BASE", f"http://127.0.0.1:{srv.server_port}"), \
                    mock.patch.object(cli, "hs_lookup", return_value=None), contextlib.redirect_stdout(out):
                cli.main(["plan", "row", self.p, *args, *(["--user"] if who == USER else ["--session", who])])
            return out.getvalue()
        self.assertEqual(room("approve", "1", "3", "--quote", self.WORDS).count("[已同意]"), 2)
        self.assertEqual(self.approved(), [1, 3])
        for args in (("approve", "3"), ("approve", "3", "--quote", "他從來沒講過這句")):
            with self.assertRaises(SystemExit):
                room(*args)
        self.assertNotIn("[已同意]", room("unapprove", "1", "3"))
        room("approve", "2", who=USER)
        self.assertEqual(self.approved(), [2])
        out = room("set", "2", "--text", "換過的", who="resi")
        self.assertIn("[改之前同意] 換過的", out)
        self.assertIn("同意當時的文字：「二」", out)
        self.assertIn("已同意 → 改之前同意，當時文字「換過的」", out)


if __name__ == "__main__":
    unittest.main()


class OverviewBoundary(Base):
    def test_member_sees_only_own_rooms_content(self):
        self.core.post(USER, self.r2, "別房的秘密")
        self.core.post(USER, self.r1, "自己房的事")
        view = {r["room_id"]: r for r in self.core.overview("m1")["rooms"]}
        self.assertEqual(view[self.r2]["recent"], [])                       # 別房：看不到講了什麼
        self.assertEqual(view[self.r2]["whiteboard"], "")
        self.assertIn("自己房的事", json.dumps(view[self.r1]["recent"], ensure_ascii=False))
        full = {r["room_id"]: r for r in self.core.overview(USER)["rooms"]}   # 使用者照舊全部
        self.assertIn("別房的秘密", json.dumps(full[self.r2]["recent"], ensure_ascii=False))


class AutoReady(Base):
    def test_all_rows_done_marks_card_ready(self):
        card = self.card("三件事", [self.r1], [{"text": "一"}, {"text": "二"}])
        self.core.plan_row_set(USER, card["id"], 1, {"status": "done"})
        self.assertEqual(self.core.plan(USER)["cards"][0]["status"], "todo")      # 還有一列沒完
        got = self.core.plan_row_set(USER, card["id"], 2, {"status": "done"})
        self.assertEqual(got["status"], "ready")                                  # 每一列都結案：可以結案
        got = self.core.plan_row_add(USER, card["id"], {"text": "三"})
        self.assertEqual(got["status"], "ready")                                  # 之後加列不會把狀態改回去（由使用者決定）
        done = self.core.plan_set(USER, card["id"], status="done")
        self.core.plan_row_set(USER, card["id"], 3, {"status": "done"})
        self.assertEqual(self.core.plan(USER)["cards"][0]["status"], "done")      # 已結案的不動

class HostStatus(Base):
    """使用者 12-19：「除了卡住跟結案，保持我跟全域，其他狀態要開放房間主持來改」。"""
    def setUp(self):
        super().setUp()
        self.core.set_owner(USER, self.r1, "m1")
        self.p = self.card("專案", [self.r1])["id"]

    def test_deadline_permissions_and_clear(self):
        c, p = self.core, self.p
        c.plan_row_add(USER, p, {"text": "送件", "room": self.r1})
        c.plan_row_add(USER, p, {"text": "別房", "room": self.r2})
        due = "2027-01-15T21:00"
        c.plan_set("m1", p, deadline=due, status="doing")
        c.plan_row_set("m1", p, 1, {"deadline": "2027-01-14"})
        for fields in ({"title": "改名"}, {"status": "done"}, {"after": ""}, {"rank": 1}):
            with self.assertRaises(RoomError):
                c.plan_set("m1", p, deadline="", **fields)
        with self.assertRaises(RoomError):
            c.plan_set("m2", p, deadline=due)
        with self.assertRaises(RoomError):
            c.plan_row_set("m1", p, 2, {"deadline": due})
        card = Core(pathlib.Path(self.tmp.name)).plan(USER)["cards"][0]
        self.assertEqual((card["title"], card["status"], card["deadline"]), ("專案", "doing", due))
        self.assertEqual(card["rows"][0]["deadline"], "2027-01-14")
        self.assertNotIn("deadline", c.plan_set("m1", p, deadline=""))
        self.assertNotIn("deadline", c.plan_row_set("m1", p, 1, {"deadline": ""})["rows"][0])

    def test_deadline_boundaries_and_omission(self):
        c, p = self.core, self.p
        due = "2027-01-15T21:00"
        c.plan_set("m1", p, deadline=due)
        self.assertEqual(c.plan_set("m1", p, status="doing")["deadline"], due)
        c.plan_row_add("m1", p, {"text": "送件", "deadline": "2027-01-15"})
        self.assertEqual(c.plan_row_set("m1", p, 1, {"note": "已確認"})["rows"][0]["deadline"], "2027-01-15")
        for when, timed, date_only in (("2027-01-08T21:00", 7, 7), ("2027-01-08T21:01", 6, 7),
                                       ("2027-01-15T20:59", 0, 0), ("2027-01-15T21:01", -1, 0),
                                       ("2027-01-16T00:00", -1, -1)):
            now = datetime.datetime.fromisoformat(when)
            with mock.patch.object(core_mod, "datetime", wraps=datetime) as clock:
                clock.datetime.now.return_value = now
                clock.datetime.fromisoformat.side_effect = datetime.datetime.fromisoformat
                clock.date.fromisoformat.side_effect = datetime.date.fromisoformat
                card = c.plan(USER)["cards"][0]
            self.assertEqual((card["deadline_days"], card["rows"][0]["deadline_days"]), (timed, date_only))
        self.assertNotIn("deadline_days", c._plan_card(p))

    def test_deadline_validation(self):
        c, p = self.core, self.p
        c.plan_row_add(USER, p, {"text": "送件"})
        for value in ("2027-02-29", "2027-1-1", "20270115", "2027-01-15 12:00", "2027-01-15T24:00",
                      "2027-01-15T21:60", "2027-01-15T21:00Z", " ", 42, None):
            with self.assertRaises(RoomError):
                c.plan_set(USER, p, status="done", deadline=value)
            with self.assertRaises(RoomError):
                c.plan_row_set(USER, p, 1, {"deadline": value})
        self.assertEqual(c._plan_card(p)["status"], "todo")

    def test_deadline_colors(self):
        c = self.core
        defaults = c.plan(USER)["deadline_colors"]
        self.assertEqual(defaults["days"], [30, 14, 7])
        custom = {"days": [45, 20, 10], "colors": ["#abcdef", "#ffff00", "#ffaa00", "#ff0000"]}
        for actor in ("m1", "maint"):
            with self.assertRaises(RoomError):
                c.set_deadline_colors(actor, custom)
        for bad in ({"days": [7, 14, 30]}, {"days": [30, 14, 14]}, {"days": [30, 14, 0]},
                    {"days": [30, 14, True]}, {"colors": ["red"] * 4}, {"colors": []}):
            with self.assertRaises(RoomError):
                c.set_deadline_colors(USER, {**custom, **bad})
        c.set_deadline_colors(USER, custom)
        self.assertEqual(Core(pathlib.Path(self.tmp.name)).plan(USER)["deadline_colors"], custom)
        c.set_deadline_colors(USER, None)
        self.assertEqual(c.plan(USER)["deadline_colors"], defaults)

    def test_host_moves_between_todo_doing_ready_and_it_is_logged(self):
        for st in ("doing", "ready", "todo"):
            self.assertEqual(self.core.plan_set("m1", self.p, status=st)["status"], st)
        log = self.core._plan_card(self.p)["log"]
        self.assertEqual([(e["by"], e["before"]["status"], e["after"]["status"]) for e in log],
                         [("m1", "todo", "doing"), ("m1", "doing", "ready"), ("m1", "ready", "todo")])

    def test_blocked_and_done_stay_with_user_and_globals(self):
        for st in ("blocked", "done"):
            with self.assertRaises(RoomError):
                self.core.plan_set("m1", self.p, status=st)
        self.core.plan_set("maint", self.p, status="done")
        with self.assertRaises(RoomError):          # 結案的卡也不能由主持打開
            self.core.plan_set("m1", self.p, status="doing")

    def test_host_cannot_touch_other_fields_or_other_rooms_cards(self):
        with self.assertRaises(RoomError):
            self.core.plan_set("m1", self.p, status="doing", title="改名")
        with self.assertRaises(RoomError):
            self.core.plan_set("m1", self.p, rank=1)
        other = self.card("別房", [self.r2])["id"]
        with self.assertRaises(RoomError):
            self.core.plan_set("m1", other, status="doing")
        with self.assertRaises(RoomError):          # 房裡的一般成員不是主持
            self.core.plan_set("m2", other, status="doing")


class DoneCardsGiveUpTheirRank(unittest.TestCase):
    """結案的卡不占名次：後面的往前補；重開排那一組最後；結案的卡不能排名次。"""

    def test_closing_and_reopening(self):
        import tempfile
        from rooms.core import Core, RoomError
        from rooms.identity import USER
        with tempfile.TemporaryDirectory() as tmp:
            core = Core(tmp)
            a, b, c = (core.plan_add(USER, t) for t in ("甲", "乙", "丙"))
            core.plan_set(USER, b["id"], status="done")
            cards = {x["id"]: x for x in core._plan()["cards"].values()}
            self.assertEqual(cards[b["id"]]["rank"], {})
            self.assertEqual(list(cards[c["id"]]["rank"].values()), [2])          # 丙從 3 補到 2
            with self.assertRaises(RoomError):
                core.plan_set(USER, b["id"], rank=1)
            core.plan_set(USER, b["id"], status="doing")
            cards = {x["id"]: x for x in core._plan()["cards"].values()}
            self.assertEqual(list(cards[b["id"]]["rank"].values()), [3])          # 重開排最後
            self.assertEqual(list(cards[a["id"]]["rank"].values()), [1])
