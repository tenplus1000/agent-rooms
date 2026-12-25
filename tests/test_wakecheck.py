"""常駐的叫醒檢查（rooms/wakecheck.py）：A 新動靜、B 停擺、計時重算、各種不算、設定、紀錄，以及轉送程式收集的資料。用假時鐘。"""
import contextlib
import datetime
import io
import json
import os
import pathlib
import tempfile
import threading
import time
import unittest
from unittest import mock

from rooms import cli, dispatch, doing, quota
from rooms.core import USER, Core, RoomError
from tests.test_delivery import LiveServer

MIN = 60


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).astimezone().isoformat(timespec="seconds")


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        asked = mock.patch.object(quota, "all_usage", return_value=[])       # 測試不去問真的帳號
        self.all_usage = asked.start()
        self.addCleanup(asked.stop)
        c = self.core = Core(tmp.name)
        self.now = time.time()
        c.wake_clock = lambda: self.now
        for sid in ("resi", "host", "work"):
            c.register(sid, "claude", sid)
        c.set_global(USER, "resi", "resident")
        self.room = c.create_room("host", "甲房")["room_id"]
        for sid in ("host", "work"):
            c.move(USER, sid, self.room)
        c.set_windows([], relayed={})                    # 有轉送程式
        self.assertFalse(c.wake_due()["due"])            # 第一次看到這個常駐：從現在起算
        self.catch_up()

    def catch_up(self):
        while self.core.listen("resi", wait=0)["events"]:
            pass

    def later(self, minutes):
        self.now += minutes * MIN

    def idle(self, minutes=0, **more):
        return {"running": False, "last": self.now - minutes * MIN, "quota": 0, "objective": None, **more}

    def goal(self, text="把報表改好", id="o1", ago=600):
        return {"id": id, "text": text, "since": self.now - ago * MIN}

    def check(self, **facts):
        """到時間後檢查一次；回那一筆結果。"""
        self.later(20)
        rows = self.core.wake_check(facts)
        self.assertEqual(len(rows), 1)
        return rows[0]

    def told(self):
        """常駐收到的叫醒檢查內容（收掉）。"""
        got = [e for e in self.core.listen("resi", wait=0, triggers_only=True)["events"] if e.get("wake_check")]
        return got[-1]["text"] if got else ""


class Timer(Base):
    def test_nothing_before_the_interval_and_quiet_when_nothing_happened(self):
        self.later(19)
        self.assertEqual((self.core.wake_due()["due"], self.core.wake_check({})), (False, []))
        self.later(1)
        self.assertTrue(self.core.wake_due()["due"])
        self.assertEqual(self.core.wake_check({})[0]["result"], "quiet")
        self.assertFalse(self.core.wake_due()["due"], "檢查過了，下一次再等 20 分")
        self.assertEqual(self.told(), "")

    def test_every_immediate_wake_restarts_the_timer(self):
        def dm():
            self.core.post(USER, self.core.open_dm(USER, "resi")["room_id"], "在忙什麼")
        wakes = {"被 @": lambda: self.core.post("work", self.room, "@resi 看一下"),
                 "有人 @使用者": lambda: self.core.post("host", self.room, f"@{USER} 要你決定"),
                 "使用者私訊它": dm, "房間暫停": lambda: (self.core.set_hops(USER, self.room, 1), [
                     self.core.post("host", self.room, "@work 一"), self.core.post("work", self.room, "@host 二")])}
        for name, act in wakes.items():
            with self.subTest(name):
                self.catch_up()
                self.later(19)
                act()
                self.assertTrue(any("resi" in e.get("wake", ()) for e in self.core.pending("resi")[1]), "要立刻叫醒")
                self.later(19)
                self.assertFalse(self.core.wake_due()["due"], "從叫醒那一刻重算")
                self.later(1)
                self.assertTrue(self.core.wake_due()["due"])

    def test_typing_in_its_own_window_restarts_the_timer(self):
        self.later(19)
        self.core.dm_typed("resi", "我在這")
        self.later(19)
        self.assertFalse(self.core.wake_due()["due"])

    def test_skipped_while_it_is_running_then_checked_next_time(self):
        self.core.post("work", self.room, "@host 交了")
        row = self.check(resi=self.idle(running=True))
        self.assertEqual((row["result"], row["why"]), ("skipped", "它正在跑一輪"))
        self.assertEqual(self.check()["result"], "woke", "跳過的那次沒把新動靜吃掉")

    def test_skipped_when_off_dnd_or_a_wake_is_still_undelivered(self):
        self.core.post("work", self.room, "@host 交了")
        self.core.set_dnd(USER, "resi", True)
        self.assertEqual(self.check()["result"], "skipped")
        self.core.set_dnd(USER, "resi", False)
        self.core.set_off(USER, "resi", True)
        self.assertEqual(self.check()["result"], "skipped")
        self.core.set_off(USER, "resi", False)
        self.assertEqual(self.check()["result"], "woke")
        self.core.post("work", self.room, "@host 又交了")
        self.assertEqual(self.check()["result"], "skipped", "上一則還沒送到，不再疊一則")

    def test_core_waits_for_the_dispatcher_then_checks_without_it(self):
        self.core.post("work", self.room, "@host 交了")
        self.later(21)
        self.assertEqual(self.core.wake_tick(), [], "給轉送程式時間收集")
        self.later(5)
        row = self.core.wake_tick()[0]
        self.assertEqual(row["result"], "woke")
        self.assertIn("這次不看停擺", row["why"])

    def test_core_without_a_dispatcher_checks_on_time(self):
        self.core._dm_relays = None
        self.core.post("work", self.room, "@host 交了")
        self.later(20)
        self.assertEqual(self.core.wake_tick()[0]["result"], "woke")

    def test_restart_keeps_the_timer(self):
        self.later(15)
        with self.core.cond:
            self.core._commit()
        again = Core(self.core.data)
        again.wake_clock = lambda: self.now
        self.assertFalse(again.wake_due()["due"])
        self.later(5)
        self.assertTrue(again.wake_due()["due"])


class News(Base):
    def test_posts_tasks_and_undelivered_count_and_status_notices_do_not(self):
        self.core.register("new", "claude", "新人")
        self.core.move(USER, "new", self.room)
        self.core.set_off(USER, "new", True)
        self.core.rename_room(USER, self.room, "改名")
        self.assertEqual(self.check()["result"], "quiet")
        for name, act in {"發言": lambda: self.core.post("work", self.room, "@host 做完了"),
                          "任務": lambda: self.core.create_task("host", self.room, "整理", "整理好"),
                          "送不到": lambda: self.core.record_delivery("work", "unavailable", "額度用完", notify=["host"])}.items():
            with self.subTest(name):
                act()
                self.assertEqual(self.check()["result"], "woke")
                self.told()

    def test_its_own_posts_and_what_it_already_got_do_not_count(self):
        self.core.post("work", self.room, "@resi 看一下")
        self.catch_up()
        desk = self.core.desk(USER, "resi")["room_id"]
        self.core.post("resi", desk, "看過了，沒事")
        self.assertEqual(self.check()["result"], "quiet")

    def test_the_check_itself_is_not_news(self):
        self.core.post("work", self.room, "@host 交了")
        self.assertEqual(self.check()["result"], "woke")
        self.told()
        self.assertEqual(self.check()["result"], "quiet")

    def test_summary_says_who_how_many_and_the_latest_words(self):
        for i in range(5):
            self.core.post("work", self.room, f"@host 第 {i} 段")
        self.core.post(USER, self.core.open_dm(USER, "work")["room_id"], "先做報表")
        self.assertEqual(self.check()["news"], 6)
        text = self.told()
        self.assertIn("work 5 則", text)
        self.assertIn("第 4 段", text)
        self.assertNotIn("第 1 段", text, "只附最近幾則原文")
        self.assertIn("先做報表", text)

    def test_news_missed_by_an_immediate_wake_is_in_the_next_summary(self):
        self.core.post("work", self.room, "@host 早先的事")
        self.core.post("work", self.room, "@resi 急事")            # 立刻叫醒只送這一則
        self.catch_up()
        self.assertEqual(self.check()["result"], "quiet", "叫醒之後沒有新的，不為舊的再叫一次")
        self.core.post("work", self.room, "@host 後來的事")
        self.check()
        text = self.told()
        self.assertIn("早先的事", text)
        self.assertNotIn("急事", text)

    def test_reused_room_number_starts_from_zero(self):
        old = self.core.create_room(USER, "舊房")["room_id"]
        for i in range(5):
            self.core.post(USER, old, f"舊 {i}")
        self.check(); self.told()
        self.core.delete_room(USER, old)
        self.assertEqual(self.core.create_room(USER, "新房")["room_id"], old)
        self.core.post(USER, old, "新房的事")
        self.assertEqual(self.check()["news"], 1)


class Stalled(Base):
    def keys(self, row):
        return [s["key"].split(":")[0] for s in row.get("stalled", [])]

    def row(self, status="doing", approved=True, ago=600, **more):
        card = self.core.plan_add(USER, "專案", rooms=[self.room])
        self.core._plan_card(card["id"])["at"] = iso(self.now + 10**9)      # 這裡測列：卡當成剛改過，不列
        self.core.plan_row_add(USER, card["id"], {"text": "做頁面", "status": status, **more})
        self.core._plan_card(card["id"])["at"] = iso(self.now + 10**9)
        row = self.core._plan_card(card["id"])["rows"][0]
        row["at"] = iso(self.now - ago * MIN)
        if approved:
            row["approved"] = {"by": USER, "at": iso(self.now - ago * MIN), "quote": ""}
        return self.core._plan_card(card["id"]), row

    def quiet(self):
        """房裡的人都停很久了。"""
        return {"host": self.idle(100), "work": self.idle(100)}

    def test_active_objective_of_a_stopped_conversation(self):
        row = self.check(host=self.idle(45, objective=self.goal()))
        self.assertEqual(self.keys(row), ["objective"])
        text = self.told()
        self.assertIn("把報表改好", text)
        self.assertIn("停了", text)

    def test_not_stalled_while_working_recent_or_waiting_for_quota(self):
        cases = {"正在跑、有輸出": dict(running=True), "剛停": dict(minutes=0), "等額度重置": dict(minutes=300, quota=self.now + 9999)}
        for name, more in cases.items():
            with self.subTest(name):
                minutes = more.pop("minutes", 5)
                self.later(20)
                got = self.core.wake_check({"host": self.idle(minutes, objective=self.goal(), **more)})
                self.assertEqual(got[0]["result"], "quiet")

    def test_running_without_output_for_long_is_stalled(self):
        self.later(20)
        fact = lambda m: {"host": self.idle(m, running=True, objective=self.goal())}
        self.assertEqual(self.core.wake_check(fact(59))[0]["result"], "quiet")
        self.later(20)
        row = self.core.wake_check(fact(61))[0]
        self.assertIn("沒有任何輸出", row["stalled"][0]["why"])

    def test_finished_members_do_not_count_but_a_closed_window_does(self):
        self.core.set_off(USER, "work", True)                       # 別人標的：做完了
        self.assertEqual(self.check(work=self.idle(300, objective=self.goal()))["result"], "quiet")
        self.assertNotIn("work", self.core.wake_due()["sessions"])
        self.core.set_off("host", "host", True, "視窗關了")
        self.assertEqual(self.keys(self.check(host=self.idle(300, objective=self.goal()))), ["objective"])

    def test_same_thing_waits_two_hours_unless_it_changed(self):
        last = self.now - 100 * MIN
        def look(at=last):
            self.later(20)
            row = self.core.wake_check({"host": {"running": False, "last": at, "quota": 0, "objective": self.goal(ago=9999)}})[0]
            self.told()
            return row["result"]
        self.assertEqual(look(), "woke")
        self.assertEqual([look() for _ in range(5)], ["quiet"] * 5)
        self.assertEqual(look(), "woke", "滿 2 小時")
        self.assertEqual([look() for _ in range(11)], ["quiet"] * 11, "第二次之後要隔 4 小時")
        self.assertEqual(look(), "woke")
        rec = self.core.state["wake_check"]["resi"]["pushed"]
        next(iter(rec.values()))["n"] = 9
        self.later(47 * 60)
        self.assertEqual(look(), "quiet")
        self.later(40)
        self.assertEqual(look(), "woke", "最多 48 小時")
        self.assertEqual(look(self.now - 20 * MIN), "woke", "它動過又停了：算新的停擺")

    def test_only_approved_unfinished_rows_count(self):
        for status, approved, want in (("doing", True, ["plan"]), ("todo", True, ["plan"]), ("doing", False, []),
                                       ("done", True, []), ("ready", True, [])):
            with self.subTest(status=status, approved=approved):
                card, _ = self.row(status, approved)
                self.assertEqual(self.keys(self.check(**self.quiet())), want)
                self.told()
                self.core.plan_remove(USER, card["id"])

    def test_row_with_someone_on_it_or_waiting_for_another_card(self):
        card, row = self.row()
        self.assertEqual(self.check(host=self.idle(100), work=self.idle(running=True))["result"], "quiet", "房裡有人在做")
        self.later(20)
        self.assertEqual(self.core.wake_due()["look"], ["host", "resi", "work"], "這一列的人一定要看，不管有沒有 Objective")
        card["after"] = "P99"
        self.assertEqual(self.check(**self.quiet())["result"], "quiet", "還在等前一張卡")
        card.pop("after")
        row["approved"]["at"] = iso(self.now)
        self.assertEqual(self.check(**self.quiet())["result"], "quiet", "剛同意，還沒滿 30 分")
        self.assertEqual(self.keys(self.check(**self.quiet())), ["plan"])

    def test_only_the_task_holder_matters_when_the_row_names_a_task(self):
        task = self.core.create_task("host", self.room, "整理", "整理好")["id"]
        self.core.claim("work", task)
        self.row(task=task)
        self.later(60)
        got = self.core.wake_check({"host": self.idle(running=True), "work": self.idle(100)})[0]
        self.assertEqual(self.keys(got), ["plan"])

    def test_blocked_row_asks_once_until_the_user_speaks(self):
        self.row("blocked")
        real = time.time()
        self.assertIn("等", self.check(**self.quiet())["stalled"][0]["why"])
        self.told()
        self.later(24 * 60)
        self.assertEqual(self.check(**self.quiet())["result"], "quiet", "問過了，過多久都不再為它叫")
        other = self.core.create_room(USER, "無關的房")["room_id"]
        with mock.patch("rooms.core._now", lambda: iso(self.now)):
            self.core.post(USER, other, "別的事")
        self.assertEqual(self.keys(self.check(**self.quiet())), [], "使用者在無關的房講話不算")
        self.told()
        with mock.patch("rooms.core._now", lambda: iso(self.now)):
            self.core.post(USER, self.room, "@host 我看過了")
        self.later(60)
        self.assertEqual(self.keys(self.check(**self.quiet())), ["plan"])
        self.assertLess(real, self.now)

    def test_work_that_lives_on_a_closed_computer(self):
        self.core.register("far", "", "別台的")
        self.core.issue_key(USER, "far")
        room = self.core.create_room("far", "別台的房")["room_id"]
        self.core.move(USER, "far", room)
        self.row(room=room)
        self.core.state["agents"]["far"]["listening_at"] = 0
        self.assertEqual(self.check()["result"], "quiet")
        self.core.state["agents"]["far"]["listening_at"] = time.time()
        self.assertEqual(self.keys(self.check()), ["plan"], "開著卻沒動靜就算")

    def test_changed_after_approval_waits_until_no_valid_approval_is_stalled(self):
        _, yellow = self.row()
        yellow["approved"].update(state="stale", changed_by="work", changed_at=iso(self.now - 500 * MIN), old_text="做首頁就好")
        green_card, green = self.row()
        green["text"], green["approved"]["state"] = "綠色的事", "ok"
        got = self.check(**self.quiet())
        self.assertEqual([s.get("stale") for s in got["stalled"]], [None])
        text = self.told()
        self.assertIn("綠色的事", text)
        self.assertNotIn("黃色", text)
        same = {s: {"running": False, "last": self.now - 200 * MIN, "quota": 0, "objective": None} for s in ("host", "work")}
        self.check(**same); self.told()
        self.assertEqual(self.check(**same)["result"], "quiet", "綠色的還停著、只是先不提：不輪到黃色")
        self.core.plan_row_set(USER, green_card["id"], 1, {"status": "done"})
        got = self.check(host=self.idle(300, objective=self.goal()), work=self.idle(300))
        self.assertEqual([s["key"].split(":")[0] for s in got["stalled"]], ["objective", "plan"], "Objective 排前面，但不擋黃色")
        self.assertTrue(got["stalled"][1]["stale"])
        text = self.told()
        for word in ("黃色", "做頁面", "被 work 改過", "做首頁就好"):
            self.assertIn(word, text)

    def test_waiting_for_the_users_answer_is_not_stalled(self):
        def look(**more):
            self.later(40)                       # 發言本身也是動靜：等它過了 30 分
            row = self.check(host=self.idle(300, objective=self.goal(), **more))
            self.told()
            return self.keys(row)
        def at(act):
            """這則發生在假時鐘的現在（同一秒的先後分不出來，往後一分鐘）。"""
            self.later(1)
            with mock.patch("rooms.core._now", lambda: iso(self.now)):
                act()
            self.catch_up()
        dm = self.core.open_dm(USER, "host")["room_id"]
        for name, ask in {"私訊他": lambda: self.core.post("host", dm, "要用哪一版？"),
                          "發言標他": lambda: self.core.post("host", self.room, f"@{USER} 要用哪一版？")}.items():
            with self.subTest(name):
                at(ask)
                self.assertEqual(look(), [])
                at(lambda: self.core.post("work", self.room, "@host 我好了"))
                self.assertEqual(look(), [], "別人講話不算他回了")
                self.assertEqual(look(typed=self.now), ["objective"], "他直接在視窗裡回了")
                at(ask)
                at(lambda: self.core.post(USER, dm, "第二版"))
                self.assertEqual(look(), ["objective"], "他在私訊回了")
        at(lambda: self.core.post("host", self.room, f"@{USER} 再問一次"))
        at(lambda: self.core.post("host", self.room, "@work 先做別的"))
        self.assertEqual(look(), ["objective"], "最後一則不是對他說的")

    def test_no_answer_for_four_hours_is_worth_a_look(self):
        self.core.post("host", self.room, f"@{USER} 做到一半，接著做")
        self.catch_up()
        fact = lambda: {"host": self.idle(300, objective=self.goal())}
        self.later(200)
        self.assertEqual(self.check(**fact())["result"], "quiet")
        self.later(20)
        self.assertIn("沒有回音", self.check(**fact())["stalled"][0]["why"])

    def test_board_cards_without_anyone_on_them(self):
        c = self.core
        def card(title, rooms=(), **more):
            got = c._plan_card(c.plan_add(USER, title, rooms=rooms)["id"])
            got.update(at=iso(self.now - 600 * MIN), **more)
            return got
        busy = c.create_room("work", "忙的房")["room_id"]
        c.move(USER, "work", busy)
        card("沒人接的"); card("停著的", [self.room], status="doing"); card("有人在做", [busy])
        card("等前一張", after="P1"); card("卡住的", status="blocked"); card("好了", status="ready"); card("結案", status="done")
        c.plan_row_add(USER, "P2", {"text": "第一列"}); c.plan_row_add(USER, "P2", {"text": "做完的", "status": "done"})
        for i in range(6):
            c.plan_row_add(USER, "P2", {"text": f"多的 {i}"})
        c._plan_card("P2")["at"] = iso(self.now - 600 * MIN)
        facts = lambda: {"host": self.idle(100), "work": self.idle(running=True)}
        self.assertEqual({s["key"] for s in self.check(**facts())["stalled"]}, {"card:P1", "card:P2"})
        text = self.told()
        for word in ("沒人接的", "還沒有人接", "停著的", "進行中", "1. 第一列", "還有 2 列", "第 1 優先"):
            self.assertIn(word, text)
        for word in ("做完的", "有人在做", "等前一張", "卡住的"):
            self.assertNotIn(word, text)
        c.post("host", self.room, "講了別的事")
        self.catch_up()
        self.later(40)
        self.assertEqual(self.keys(self.check(**facts())), [], "房裡做了別的又停下來，卡沒變就不重提")
        c.plan_row_set(USER, "P2", 1, {"status": "doing"})
        self.told()
        self.later(30)
        c._plan_card("P2")["at"] = iso(self.now - 40 * MIN)
        self.assertEqual([s["key"] for s in self.check(**facts())["stalled"]], ["card:P2"], "卡變了就重提")

    def test_parked_objectives_and_the_order_of_everything(self):
        parked = [{"id": "p1", "label": "P1", "text": "以後再寫的報告", "since": self.now - 9000 * MIN, "reason": "先不用 有機會再做"}]
        self.row()
        self.core._plan_card("P1")["at"] = iso(self.now - 600 * MIN)
        facts = lambda: {"host": self.idle(100, objective=self.goal(), parked=parked), "work": self.idle(100)}
        self.assertEqual([s["key"].split(":")[0] for s in self.check(**facts())["stalled"]], ["plan", "objective", "card", "parked"])
        text = self.told()
        self.assertIn("以後再寫的報告", text)
        self.assertIn("先不用 有機會再做", text)
        self.assertIn("〔綠：已同意〕", text)
        self.core.set_off("host", "host", True, "視窗關了")
        self.later(3000)
        self.assertNotIn("parked", self.keys(self.check(**facts())), "標了下線就不算")

    def test_being_told_in_passing_is_not_work(self):
        def tell(fyi):
            extra = {"fyi": ["work"]} if fyi else {}
            seq = self.core._emit(self.room, "post", "host", text="@resi 說一聲", mentions=[], wake=["work"], held=False, **extra)["seq"]
            self.core.ack("work", self.room, seq)
        passive = lambda: self.core.state["agents"]["work"].get("passive")
        with self.core.cond:
            tell(True)
        first = passive()
        self.assertTrue(first)
        self.later(5)
        with self.core.cond:
            tell(True)
        self.assertEqual(passive(), first, "連著好幾次，從第一次算起")
        self.later(20)
        self.assertEqual(self.core.wake_due()["passive"], {"work": first})
        goal = dict(objective=self.goal())
        self.assertEqual(self.keys(self.check(work=self.idle(5, active=self.now - 90 * MIN, **goal))), ["objective"])
        self.told()
        self.assertEqual(self.keys(self.check(work=self.idle(5, active=self.now - 90 * MIN, running=True, **goal))), [], "正在跑的照跑的算")
        self.core.post("work", self.room, "我來做")
        self.assertIsNone(passive(), "他說話了")
        with self.core.cond:
            tell(True)
            tell(False)
        self.assertIsNone(passive(), "真的有人找他")

    def test_a_lead_waiting_for_working_members_is_not_stalled(self):
        self.assertEqual(self.core._team("host"), ["work"])
        lead = lambda: self.idle(300, objective=self.goal())
        self.assertEqual(self.check(host=lead(), work=self.idle(5, running=True))["result"], "quiet")
        self.assertEqual(self.keys(self.check(host=lead(), work=self.idle(300))), ["objective"], "成員也停了")
        self.told()
        self.later(180)
        self.assertEqual(self.keys(self.check(host=self.idle(5, running=True), work=self.idle(300, objective=self.goal()))), ["objective"],
                         "反過來不算：成員停了，負責人在忙別的")

    def test_a_row_waits_when_its_lead_asked_the_user(self):
        self.row()
        self.core.post("work", self.room, f"@{USER} 我做完了")
        self.catch_up()
        self.later(40)
        self.assertEqual(self.keys(self.check(**self.quiet())), ["plan"], "成員在等，負責人沒在等")
        self.told()
        self.later(180)
        with mock.patch("rooms.core._now", lambda: iso(self.now)):
            self.core.post("host", self.room, f"@{USER} 要用哪一版？")
        self.catch_up()
        self.later(60)
        self.assertEqual(self.keys(self.check(**self.quiet())), [])
        self.assertEqual(self.keys(self.check(host=self.idle(100, running=True), work=self.idle(100))), [], "程序還掛著也一樣是在等他")

    def test_can_be_turned_off(self):
        self.core.set_wake_settings(USER, {"stalled": False})
        self.assertEqual(self.core.wake_due()["sessions"], [])
        self.assertEqual(self.check(host=self.idle(300, objective=self.goal()))["result"], "quiet")
        self.later(20)
        self.assertEqual(self.core.wake_due()["sessions"], ["resi"], "關掉就不用收集別人的狀態")


class Private(Base):
    def ask(self, text="第一行很長" * 20 + "\n第二行的細節"):
        self.dm = self.core.open_dm(USER, "work")["room_id"]
        self.core.post(USER, self.dm, text)
        self.assertEqual(self.check()["result"], "woke")
        return self.told()

    def test_the_users_own_resident_sees_only_the_start(self):
        text = self.ask()
        self.assertIn(("第一行很長" * 20)[:60] + "…", text)
        self.assertNotIn(("第一行很長" * 20)[:61], text)
        self.assertNotIn("第二行", text)
        self.assertIn("dm-read work", text)

    def test_a_vendor_resident_sees_only_who_and_how_many(self):
        self.core.set_windows([], relayed={"resi": "slack"})
        self.core.set_wake_settings(USER, {"every": 20})
        text = self.ask("要保密的事")
        self.assertIn("1 則", text)
        self.assertNotIn("要保密", text)
        self.assertNotIn("dm-read", text)
        with self.assertRaises(RoomError):
            self.core.dm_read("resi", "work")

    def test_a_resident_that_comes_with_a_key_is_the_users_own(self):
        self.core.issue_key(USER, "resi")
        self.assertEqual(self.core._dm_reach("resi"), "self")
        text = self.ask("要看得到的事")
        self.assertIn("要看得到的事", text)
        self.assertIn("/api/dm/read?session=work", text)
        self.assertEqual(self.core.dm_read("resi", "work")[-1]["text"], "要看得到的事")

    def test_the_user_can_override_whose_it_is(self):
        self.core.set_resident_vendor(USER, "resi", True)
        self.assertEqual(self.core.wake_settings()["defaults"]["every"], 60)
        with self.assertRaises(RoomError):
            self.core.dm_read("resi", "work")
        self.core.set_windows([], relayed={"resi": "fire"})
        got = self.core.set_resident_vendor(USER, "resi", False)
        self.assertEqual([(r["session"], r["vendor"], r["set"]) for r in got["residents"]], [("resi", False, False)])
        self.core.dm_read("resi", "work")
        self.assertTrue(self.core.set_resident_vendor(USER, "resi", None)["residents"][0]["vendor"])
        for who, sid, value in (("resi", "resi", False), (USER, "work", True), (USER, "resi", "x")):
            with self.assertRaises(RoomError):
                self.core.set_resident_vendor(who, sid, value)

    def test_a_vendor_stays_a_vendor_right_after_a_restart(self):
        self.core.set_windows([], relayed={"resi": "slack"})
        again = Core(self.core.data)
        self.assertIsNone(again._dm_relays)
        with self.assertRaises(RoomError):
            again.dm_read("resi", "work")

    def test_only_the_users_own_resident_reads_the_whole_text(self):
        self.ask()
        self.assertIn("第二行的細節", self.core.dm_read("resi", "work")[-1]["text"])
        self.assertEqual(self.core.dm_read("resi", "host"), [])
        self.core.register("fixer", "claude", "修房的")
        self.core.set_global(USER, "fixer", "maintainer")
        for who in ("fixer", "host", "work", USER):
            with self.assertRaises(RoomError, msg=who):
                self.core.dm_read(who, "work")


class WakeAt(Base):
    """常駐自己排的叫醒：排、列、取消、時間怎麼讀、什麼時候叫。"""

    def soon(self, minutes, note="看結果"):
        return self.core.wake_at("resi", iso(self.now + minutes * MIN), note)

    def test_wakes_on_time_with_the_note_and_only_once(self):
        self.soon(5, "菜放涼了\n記得收")
        self.later(4)
        self.assertEqual((self.core.wake_due()["due"], self.core.wake_check({})), (False, []))
        self.later(2)
        self.assertTrue(self.core.wake_due()["due"], "不等 20 分鐘")
        row = self.core.wake_check({"resi": self.idle()})[0]
        self.assertEqual((row["result"], row["wake_at"], row["why"]), ("woke", ["W1"], "1 個自己排的時間到了"))
        self.assertIn("菜放涼了\n記得收", self.told())
        self.assertEqual(self.core.wake_at_list("resi"), [])
        self.assertFalse(self.core.wake_due()["due"])

    def test_news_and_stalled_things_come_along(self):
        self.core.post("work", self.room, "@host 交了")
        self.soon(40)
        self.later(40)
        row = self.core.wake_check({"host": self.idle(100, objective=self.goal())})[0]
        self.assertEqual((row["news"], len(row["stalled"])), (1, 1))
        text = self.told()
        self.assertTrue("看結果" in text and "交了" in text and "把報表改好" in text)

    def test_running_waits_for_the_next_look_and_is_logged_once(self):
        self.soon(1)
        self.later(1)
        self.assertEqual(self.core.wake_check({"resi": self.idle(running=True)})[0]["result"], "skipped")
        self.assertFalse(self.core.wake_due()["due"], "隔 2 分鐘再看")
        self.later(2)
        self.assertTrue(self.core.wake_due()["due"])
        self.assertEqual(self.core.wake_check({"resi": self.idle(running=True)}), [])
        self.assertEqual(self.core.wake_tick(), [], "轉送程式還在回報，核心不自己叫")
        self.later(2)
        self.assertEqual(self.core.wake_check({"resi": self.idle()})[0]["result"], "woke")
        self.assertIn("看結果", self.told())

    def test_regular_check_during_the_retry_gap_brings_the_note(self):
        self.soon(19)
        self.later(19)
        self.core.wake_check({"resi": self.idle(running=True)})
        self.core.post("work", self.room, "@host 交了")
        self.later(1)
        self.assertEqual(self.core.wake_check({"resi": self.idle()})[0]["wake_at"], ["W1"])

    def test_kept_while_it_cannot_be_woken(self):
        self.soon(1)
        self.core.set_off(USER, "resi", True)
        self.later(10)
        self.assertEqual((self.core.wake_due()["due"], self.core.wake_check({})), (False, []))
        self.core.set_off(USER, "resi", False)
        self.assertEqual(self.core.wake_tick(), [], "先等轉送程式說它有沒有在跑")
        self.assertEqual(self.core.wake_check({})[0]["result"], "woke")

    def test_works_when_the_periodic_check_is_off_and_without_a_dispatcher(self):
        self.core.set_wake_settings(USER, {"every": 0})
        self.core._dm_relays = None
        self.core.post("work", self.room, "@host 交了")
        self.soon(1)
        self.later(1)
        self.assertEqual(self.core.wake_tick()[0]["result"], "woke")
        text = self.told()
        self.assertIn("看結果", text)
        self.assertNotIn("交了", text)

    def test_survives_a_restart(self):
        self.soon(1)
        again = Core(self.core.data)
        self.assertEqual([r["note"] for r in again.wake_at_list("resi")], ["看結果"])

    def test_long_notes_are_split_over_two_wakes_not_cut(self):
        for n in range(6):
            self.soon(1, f"第{n}件" + "長" * 990)
        self.later(1)
        self.core.wake_check({})
        first = self.told()
        self.later(1)
        self.core.wake_check({})
        second = self.told()
        self.assertTrue(all((f"第{n}件" in first) != (f"第{n}件" in second) for n in range(6)))

    def test_only_a_resident_and_only_its_own(self):
        self.soon(5)
        self.core.register("other", "claude", "other")
        self.core.set_global(USER, "other", "maintainer")
        for who in (USER, "host", "other"):
            for act in (lambda: self.core.wake_at(who, "09:00", "x"), lambda: self.core.wake_at_list(who), lambda: self.core.wake_at_cancel(who, "W1")):
                with self.assertRaises(RoomError) as got:
                    act()
                self.assertEqual(got.exception.status, 403)
        self.assertEqual(self.core.wake_at_cancel("resi", "w1")["id"], "W1")
        with self.assertRaises(RoomError):
            self.core.wake_at_cancel("resi", "W1")
        self.later(5)
        self.assertFalse(self.core.wake_due()["due"])

    def test_times_follow_the_users_zone(self):
        self.now = datetime.datetime(2026, 12, 25, 4, 0, tzinfo=datetime.timezone.utc).timestamp()      # 台北 12:00
        with mock.patch.dict(os.environ, {"ROOMS_TZ": "Asia/Taipei"}):
            at = lambda text: self.core.wake_at("resi", text, "x")["at"]
            self.assertEqual([at("14:00"), at("9:30"), at("12:00")],
                             ["2026-12-25T14:00+08:00", "2026-12-26T09:30+08:00", "2026-12-26T12:00+08:00"])
            self.assertEqual([at("2026-12-26T09:00"), at("2026-12-26 09:00"), at("2026-12-26T01:00Z"), at("2026-12-26T02:00:00+01:00")],
                             ["2026-12-26T09:00+08:00"] * 4)
            for bad in ("", None, "明天", "25:00", "2026-12-26", "2026-02-30T10:00", "2026-12-25T11:59"):
                with self.assertRaises(RoomError, msg=str(bad)):
                    at(bad)
        for note in ("", "  ", "長" * 1001):
            with self.assertRaises(RoomError):
                self.core.wake_at("resi", "14:00", note)


class Settings(Base):
    def test_numbers_are_used_and_only_the_user_sets_them(self):
        self.core.set_wake_settings(USER, {"every": 5, "quiet": 10})
        self.core.post("work", self.room, "@host 交了")
        self.later(5)
        self.assertEqual(self.core.wake_check({})[0]["result"], "woke")
        self.told()
        self.later(5)
        got = self.core.wake_check({"host": self.idle(12, objective=self.goal())})[0]
        self.assertEqual(len(got["stalled"]), 1)
        with self.assertRaises(RoomError):
            self.core.set_wake_settings("resi", {"every": 5})
        for bad in ({"every": 3}, {"every": True}, {"quiet": 0}, {"again": 999}, {"stalled": 1}, {"x": 1}, []):
            with self.assertRaises(RoomError, msg=str(bad)):
                self.core.set_wake_settings(USER, bad)
        self.assertEqual(self.core.set_wake_settings(USER, None)["stored"], {})

    def test_zero_turns_it_off(self):
        self.core.set_wake_settings(USER, {"every": 0})
        self.core.post("work", self.room, "@host 交了")
        self.later(9999)
        self.assertEqual((self.core.wake_due()["due"], self.core.wake_check({})), (False, []))

    def test_resident_on_a_paid_platform_defaults_to_an_hour(self):
        self.core.set_windows([], relayed={"resi": "slack"})
        self.assertEqual(self.core.wake_settings()["defaults"]["every"], 60)
        self.later(59)
        self.assertFalse(self.core.wake_due()["due"])
        self.later(1)
        self.assertTrue(self.core.wake_due()["due"])

    def test_every_check_leaves_one_line(self):
        self.check()
        self.core.post("work", self.room, "@host 交了")
        self.check()
        rows = [json.loads(x) for x in (self.core.data / "wake_checks.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([r["result"] for r in rows], ["quiet", "woke"])
        self.assertTrue(all(r["why"] and r["session"] == "resi" for r in rows))
        self.assertEqual(self.core.wake_settings()["day"], {"checks": 2, "woke": 1})


class Extra(Base):
    """每次叫醒固定附的額度表和全域公告：只附資料，不影響叫不叫。"""

    ROW = {"name": "帳號甲", "kind": "codex", "home": "/x", "warn": 80, "usage": {
        "checked": 1_700_000_000, "five_hours": {"used": 41, "resets_at": "2030-01-02T03:00:00+00:00"},
        "week": {"used": 63, "resets_at": "2030-01-05T03:00:00+00:00"}}}

    def notice(self, text, start=-1, until=1):
        at = lambda hours: datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=hours)
        self.core.state.setdefault("announcements", []).append({
            "id": text, "text": text, "audience": "hosts", "start": at(start).isoformat(), "until": at(until).isoformat()})
        return cli.notice_time(at(until).isoformat(), "%m-%d %H:%M")

    def wake(self, rows=None):
        self.core.post("work", self.room, "@host 交了")
        self.later(60)
        self.assertEqual(self.core.wake_check({}, quota=rows)[0]["result"], "woke")
        return self.told()

    def test_the_same_quota_lines_and_only_announcements_in_force(self):
        self.all_usage.return_value = [self.ROW]
        until = self.notice("這週用帳號甲")
        self.notice("過期的", until=-0.5)
        self.notice("還沒開始的", start=0.5)
        text = self.wake(quota.wake_lines())
        self.assertIn("- " + quota.line(self.ROW), text)
        for part in ("41%", "63%", "重置", "查的"):
            self.assertIn(part, text)
        self.assertIn("這週用帳號甲（到 {0}）".format(until), text)
        self.assertNotIn("過期的", text)
        self.assertNotIn("還沒開始的", text)
        self.all_usage.assert_called_once_with()          # 用快取，不強制重查

    def test_vendor_residents_get_both_too(self):
        self.core.set_resident_vendor(USER, "resi", True)
        self.notice("這週用帳號甲")
        text = self.wake(["帳號甲 41%"])
        self.assertIn("帳號甲 41%", text)
        self.assertIn("這週用帳號甲", text)

    def test_a_long_summary_does_not_push_them_out(self):
        self.notice("這週用帳號甲")
        with mock.patch("rooms.wakecheck.TEXT_CLIP", 30):
            text = self.wake(["帳號甲 41%"])
        self.assertIn("後面省略", text)
        self.assertIn("帳號甲 41%", text)
        self.assertIn("這週用帳號甲", text)

    def test_says_so_when_there_is_nothing_and_a_failed_lookup_still_wakes(self):
        text = self.wake()
        self.assertIn("這次沒有額度資料", text)
        self.assertIn("全域公告：現在沒有", text)
        self.assertEqual(quota.wake_lines(), ["這台機器上沒有設定帳號"])
        self.all_usage.side_effect = OSError("壞了")
        self.assertIn("查不到額度：壞了", self.wake(quota.wake_lines()))

    def test_they_never_wake_anyone_by_themselves(self):
        self.notice("這週用帳號甲")
        self.later(20)
        self.assertEqual(self.core.wake_check({}, quota=["帳號甲 99%"])[0]["result"], "quiet")
        self.assertEqual(self.told(), "")

    def test_core_on_its_own_looks_up_quota_only_when_due_and_without_the_lock(self):
        self.core._dm_relays = None
        self.core.post("work", self.room, "@host 交了")
        self.assertEqual(self.core.wake_tick(), [])
        self.all_usage.assert_not_called()

        def look():
            free = []
            t = threading.Thread(target=lambda: free.append(self.core.cond.acquire(timeout=2) and (self.core.cond.release() or True)))
            t.start()
            t.join()
            self.assertEqual(free, [True], "查額度時不能拿著核心的鎖")
            return [self.ROW]
        self.all_usage.side_effect = look
        self.later(20)
        self.assertEqual(self.core.wake_tick()[0]["result"], "woke")
        self.assertIn("帳號甲", self.told())


class Dispatcher(LiveServer):
    """轉送程式這一半：收集、送給核心；叫醒的那則送得進去、不被當成有人在等回話。"""

    def setUp(self):
        super().setUp()
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.now = time.time()
        self.core.wake_clock = lambda: self.now
        self.core.register("s-resi", "claude", "管家")
        self.core.set_global(USER, "s-resi", "resident")
        self.core.wake_due()
        for p in (mock.patch.object(quota, "all_usage", return_value=[Extra.ROW]), mock.patch.object(dispatch, "ACC_SESSIONS", self.sessions()), mock.patch.object(dispatch, "running_sessions", lambda: set()),
                  mock.patch.object(dispatch, "quota_wait", lambda *a: 0), mock.patch.object(doing, "busy", lambda s: {"running": False}),
                  mock.patch.object(doing, "record_of", self.record)):
            p.start()
            self.addCleanup(p.stop)

    def sessions(self):
        path = pathlib.Path(self.home.name, "goals", "sessions")
        path.mkdir(parents=True, exist_ok=True)
        return str(path)

    def record(self, session):
        path = pathlib.Path(self.home.name) / (session + ".jsonl")
        return (str(path), "claude") if path.exists() else None

    def write(self, session, status="active", minutes=90, **more):
        at = time.time() - minutes * 60
        pathlib.Path(self.sessions(), session + ".json").write_text(json.dumps(
            {**more, "objective": "修好登入", "status": status, "oid": "x1", "started": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(at - 600))}))
        rows = [{"type": "assistant", "timestamp": datetime.datetime.fromtimestamp(at, datetime.timezone.utc).isoformat()},
                {"type": "bridge-session", "note": "清理時改寫的列"}]
        pathlib.Path(self.home.name, session + ".jsonl").write_text("\n".join(map(json.dumps, rows)) + "\n")
        return at

    def test_scan_collects_and_wakes(self):
        at = self.write("s-claude")
        self.assertEqual(dispatch.wake_scan(), [])                   # 還沒到時間
        self.now += 20 * 60
        facts = dispatch.wake_facts(["s-claude", "s-cx"], ["s-cx"], self.core.overview()["agents"])
        self.assertAlmostEqual(facts["s-claude"]["last"], at, delta=1)
        self.assertNotIn("s-cx", facts, "這台沒有紀錄的不列")
        told = dispatch.wake_facts(["s-claude"], [], self.core.overview()["agents"], None, {"s-claude": at - 1})["s-claude"]
        self.assertEqual((round(told["last"]), told["active"]), (round(at), 0), "被順帶通知之前沒有別的動靜")
        self.write("s-cx", status="achieved")
        self.assertIn("s-cx", dispatch.wake_facts(["s-claude", "s-cx"], [], [], {"s-claude": ["s-cx"]}), "負責人有 Objective，他的成員也要看")
        done = dispatch.wake_scan()
        self.assertEqual(done[0]["result"], "woke")
        events = self.core.listen("s-resi", wait=0, triggers_only=True, consume=False)["events"]
        self.assertIn("修好登入", events[-1]["text"])
        self.assertIn(quota.line(Extra.ROW), events[-1]["text"], "轉送程式把額度表一起送來")
        self.assertEqual(len(dispatch.calls_for("s-resi", events)), 1, "視窗關著時也要會開")
        self.assertFalse(dispatch.HeadlessClaudeWorker("s-resi").awaits_reply(events[-1]))
        self.assertIn("修好登入", cli.line_for(events[-1], "管道", "s-resi"))

    def test_command_line_sets_lists_cancels_and_the_dispatcher_wakes(self):
        def room(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli.main(["wake-at", *args, "--session", "s-resi"])
            return out.getvalue()
        soon = iso(self.now + 120)
        self.assertEqual(json.loads(room(soon, "看", "結果"))["id"], "W1")
        room(soon, "不要了")
        self.assertIn("W2", room("--list"))
        room("--cancel", "W2")
        self.assertNotIn("W2", room("--list"))
        for bad in (["14:00"], ["--list", "14:00"], []):
            with self.assertRaises(SystemExit):
                room(*bad)
        self.assertEqual(dispatch.wake_scan(), [])
        self.now += 120
        with mock.patch.object(dispatch, "running_sessions", lambda: {"s-resi"}):
            self.assertEqual(dispatch.wake_scan()[0]["result"], "skipped")
        self.now += 120
        self.assertEqual(dispatch.wake_scan()[0]["wake_at"], ["W1"])
        self.assertIn("看 結果", self.core.listen("s-resi", wait=0, triggers_only=True)["events"][-1]["text"])

    def test_only_what_the_user_typed_counts_as_typed(self):
        t = lambda n: datetime.datetime.fromtimestamp(1_700_000_000 + n, datetime.timezone.utc).isoformat()
        user = lambda n, content, **more: {"type": "user", "timestamp": t(n), "message": {"content": content}, **more}
        rows = [user(1, "舊的"), user(2, [{"type": "text", "text": "就用第二版"}]), user(3, [{"type": "tool_result", "content": "ok"}]),
                user(4, "你現在在 {0} 的房間工具裡：…".format(dispatch.USER_NAME)), user(5, "系統補的", isMeta=True), user(6, "<task-notification>好了")]
        path = pathlib.Path(self.home.name, "s-claude.jsonl")
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
        self.assertEqual(dispatch.last_typed("s-claude"), 1_700_000_002)
        self.assertEqual(dispatch.last_typed("s-cx"), 0)
        code = [{"type": "event_msg", "timestamp": t(7), "payload": {"type": "user_message", "message": "好"}}]
        path.write_text(json.dumps(code[0], ensure_ascii=False), encoding="utf-8")
        with mock.patch.object(doing, "record_of", lambda s: (str(path), "codex")):
            self.assertEqual(dispatch.last_typed("s-cx"), 1_700_000_007)

    def test_closed_or_missing_objective(self):
        self.write("s-claude", status="achieved")
        self.assertEqual(dispatch.acc_goals("s-claude"), (None, []))
        self.assertEqual(dispatch.acc_goals("s-cx"), (None, []))
        with mock.patch.object(dispatch, "ACC_SESSIONS", os.path.join(self.home.name, "沒裝")):
            self.assertEqual(dispatch.acc_goals("s-claude"), (None, []))

    def test_parked_objectives_come_with_the_reason_from_the_log(self):
        self.write("s-claude", status="unset", parked=str([{"oid": "k1", "objective": "寫報告", "parked_at": "2026-12-01T10:00:00"}]))
        log = pathlib.Path(self.home.name, "events.jsonl")
        line = lambda why: json.dumps({"type": "objective.parked", "session_id": "s-claude", "oid": "k1", "reason": why}, ensure_ascii=False) + "\n"
        log.write_text(line("舊的") + "壞掉的一行\n" + line("先不用"), encoding="utf-8")
        facts = lambda: dispatch.wake_facts(["s-claude"], [], [])["s-claude"]
        self.assertEqual([(p["label"], p["text"], p["reason"]) for p in facts()["parked"]], [("P1", "寫報告", "先不用")])
        self.assertNotIn("last", facts(), "只有擱置的不用翻紀錄檔")
        with log.open("a", encoding="utf-8") as fh:
            fh.write(line("改天"))
        self.assertEqual(facts()["parked"][0]["reason"], "改天", "接著上次的地方讀")

if __name__ == "__main__":
    unittest.main()
