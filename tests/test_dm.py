"""成員對話（使用者跟一個成員一對一講話）：核心的頻道、三條送達路、那一輪的回答貼回來、推播、開視窗。"""
import importlib.util
import io
import json
import os
import re
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from rooms import cli, core as core_module, dispatch, local, tool_proxy, turntext
from rooms.core import USER, RoomError
from rooms.identity import REOPEN_MARK
from tests.fakes import claude_proc, first_text
from tests.test_delivery import LiveServer


class DmBase(LiveServer):
    def setUp(self):
        super().setUp()
        self.pushed = []
        p = mock.patch.object(self.core, "_push_user", lambda kind, room, actor, text="": self.pushed.append((kind, room, actor)))
        p.start()
        self.addCleanup(p.stop)

    def dm(self, session):
        return self.core.open_dm(USER, session)["room_id"]

    def said(self, room):
        """兩個人之間的對話；收合的背景另外看（background）。"""
        return [(e["from"], e.get("text")) for e in self.core.events[room] if e["type"] in ("post", "notice") and not e.get("background")]

    def background(self, room):
        return [(e["cause"], e["text"]) for e in self.core.events[room] if e.get("background")]

    def view(self, session):
        return next(a for a in self.core.overview()["agents"] if a["session"] == session)


class ChannelTest(DmBase):
    def test_hidden_from_room_lists_and_does_not_move_the_member(self):
        before = [r["room_id"] for r in self.core.overview()["rooms"]]
        room = self.dm("s-cx")
        self.assertEqual(self.dm("s-cx"), room)                                 # 一個成員一個頻道
        self.assertEqual([r["room_id"] for r in self.core.overview()["rooms"]], before)
        self.assertNotIn(room, [r["room_id"] for r in self.core.list_rooms(USER) + self.core.list_rooms("s-cx")])
        self.assertNotIn(room, [h["room_id"] for h in self.core.hosts("s-claude")])
        self.assertEqual(self.view("s-cx")["room_id"], self.room)
        self.assertEqual(self.view("s-cx")["dm"]["room_id"], room)
        self.assertEqual(self.core.create_room(USER, "下一間")["room_id"], "R2")   # 不佔房號

    def test_only_the_user_and_that_member_can_see_it(self):
        self.core.register("s-m", "claude", "修")
        self.core.set_global(USER, "s-m", "maintainer")
        room = self.dm("s-cx")
        self.core.post(USER, room, "只跟你說")
        self.assertTrue(self.core.history("s-cx", room))
        for other in ("s-claude", "s-m"):                                       # 同房的主持、全域角色都看不到
            with self.assertRaises(RoomError):
                self.core.history(other, room)
            with self.assertRaises(RoomError):
                self.core.post(other, room, "插嘴")
        self.assertIsNone(next(a for a in self.core.overview("s-claude")["agents"] if a["session"] == "s-cx")["dm"])
        with self.assertRaises(RoomError):
            self.core.open_dm("s-claude", "s-cx")

    def test_lead_and_global_role_can_start(self):
        """負責人、全域角色主動私訊使用者：沒有頻道就開，跟使用者按「對話」是同一個；算它回話（推播、未讀），不動上下線。"""
        self.core.register("s-m", "codex", "修")
        self.core.set_global(USER, "s-m", "maintainer")
        for who in ("s-claude", "s-m"):
            self.core.set_off(USER, who, True)
            room = self.core.open_dm(who, who)["room_id"]
            event = self.core.post(who, room, "有件事 @工人")
            self.assertEqual((event["wake"], event["mentions"]), ([], []))
            self.assertEqual(self.pushed[-1], ("dm", room, who))
            self.assertTrue(self.view(who)["dm"]["unread"])
            self.assertEqual(self.view(who)["dm"]["state"], "")                      # 沒有在等回答的
            self.assertTrue(self.view(who)["off"])
            self.assertEqual(self.dm(who), room)
        self.core.post(USER, self.dm("s-claude"), "收到")                            # 他在對話框回：照現有私訊送達
        self.assertEqual([e["text"] for e in self.core.pending("s-claude")[1] if e.get("dm")], ["收到"])

    def test_ordinary_member_cannot_start_even_with_a_channel(self):
        self.core.register("s-away", "claude", "沒進房")
        for who in ("s-cx", "s-away"):
            with self.assertRaisesRegex(RoomError, "只開放給"):
                self.core.open_dm(who, who)
            room = self.dm(who)                                                      # 使用者開過對話：它照樣不能自己開口
            with self.assertRaisesRegex(RoomError, "只開放給"):
                self.core.post(who, room, "嗨")
            self.core.ack(who, room, self.core.post(USER, room, "問你")["seq"])
            self.assertEqual(self.core.open_dm(who, who)["room_id"], room)             # 正在回他：另外用 dm 附檔不算自己開口
            self.core.post(who, room, "檔案在這")
            self.assertTrue(self.core.dm_answer(who, "回答")["posted"])               # 回答照常
            with self.assertRaisesRegex(RoomError, "只開放給"):                         # 回答貼出去之後又是自己開口
                self.core.post(who, room, "還有一件事")
        with self.assertRaises(RoomError):
            self.core.open_dm("s-claude", "s-cx")                                    # 只開得了自己的
        self.core.set_owner(USER, self.room, USER)
        with self.assertRaisesRegex(RoomError, "只開放給"):                             # 卸任就不能了
            self.core.open_dm("s-claude", "s-claude")

    def test_other_vendors_are_told_why(self):
        self.core.register("s-duet", "duet", "雲端")
        self.core.create_room(USER, "它的房", "s-duet")
        with self.assertRaisesRegex(RoomError, "只支援 Claude 和 Codex"):
            self.core.open_dm("s-duet", "s-duet")
        self.assertIsNone(self.view("s-duet")["dm"])

    def test_kind_not_registered_counts_as_local(self):
        self.core.register("s-plain", "", "沒填種類")
        self.core.create_room(USER, "它的房", "s-plain")
        self.assertTrue(self.core.open_dm("s-plain", "s-plain")["room_id"])

    def test_dm_command_with_file_and_stdin(self):
        with tempfile.TemporaryDirectory() as d, mock.patch("sys.stdout", io.StringIO()):
            path = os.path.join(d, "報告.md")
            Path(path).write_text("內容", encoding="utf-8")
            with mock.patch("sys.stdin", io.StringIO("花了 $13 !\n")):
                cli.main(["dm", "-", "--file", path, "--session", "s-claude"])
            room = self.view("s-claude")["dm"]["room_id"]
            event = self.core.events[room][-1]
            self.assertEqual((event["text"], event["files"][0]["name"]), ("花了 $13 !", "報告.md"))
            for argv, why in ((["dm", "嗨", "--session", "s-cx"], "只開放給"), (["dm", "--session", "s-claude"], "不能是空的"),
                              (["dm", "x", "--file", d + "/沒有", "--session", "s-claude"], "找不到檔案")):
                with self.assertRaises(SystemExit) as stopped:
                    cli.main(argv)
                self.assertIn(why, str(stopped.exception))
        self.assertIsNone(self.view("s-cx")["dm"])
        self.assertEqual(len(self.core.events[room]), 1)

    def test_dm_tool_for_codex(self):
        self.core.set_owner(USER, self.room, "s-cx")
        spec = importlib.util.spec_from_file_location("rooms_mcp_dm", os.path.join(dispatch.ROOT, "adapters", "mcp", "server.py"))
        mcp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mcp)
        with mock.patch.dict(os.environ, {"ROOMS_URL": cli.BASE}):
            got = mcp.invoke("room_dm", {"text": "做完了", "files": [{"name": "a.md", "text": "x"}]}, {"threadId": "s-cx"})
            self.assertEqual((got["room_id"], got["files"][0]["name"]), (self.view("s-cx")["dm"]["room_id"], "a.md"))
            with self.assertRaisesRegex(mcp.ToolError, "只開放給"):
                mcp.invoke("room_dm", {"text": "嗨"}, {"threadId": "s-claude"})

    def test_mentions_inside_reach_nobody_else(self):
        self.core.register("s-m", "claude", "修")
        self.core.set_global(USER, "s-m", "maintainer")
        event = self.core.post(USER, self.dm("s-cx"), "@主持 @修 @all 這樣寫會不會叫到人")
        self.assertEqual(event["wake"], ["s-cx"])
        self.assertEqual([e for e in self.core.pending("s-m")[1] if e.get("dm")], [])
        self.assertEqual([e for e in self.core.pending("s-claude")[1] if e.get("dm")], [])

    def test_room_management_does_not_apply(self):
        room = self.dm("s-cx")
        for act in (lambda: self.core.move(USER, "s-claude", room), lambda: self.core.rename_room(USER, room, "x"),
                    lambda: self.core.set_hidden(USER, room, True), lambda: self.core.set_paused(USER, room, True),
                    lambda: self.core.delete_room(USER, room), lambda: self.core.set_owner(USER, room, "s-claude"),
                    lambda: self.core.set_room_pos(USER, room, 1, 2), lambda: self.core.set_chat(USER, room, True),
                    lambda: self.core.host_request("s-cx", room, "你去當主持")):
            with self.assertRaises(RoomError):
                act()

    def test_member_keeps_the_room_it_hosts(self):
        self.dm("s-claude")
        self.core.create_room("s-cx", "別間")
        self.assertEqual(self.core.state["rooms"][self.room]["owner"], "s-claude")
        self.core.set_owner(USER, "R2", "s-claude")                              # 上任別間：交還的只有真的房間
        self.assertEqual(self.core.state["rooms"]["D1"]["owner"], "s-claude")

    def test_talking_here_counts_as_the_user_being_present(self):
        self.core.set_paused(USER, self.room, True)
        self.core.post(USER, self.dm("s-cx"), "嗨")
        self.assertFalse(self.core.state["rooms"][self.room]["paused"])

    def test_chat_button_brings_an_offline_member_back(self):
        self.core.set_off(USER, "s-cx", True)
        room = self.dm("s-cx")
        self.assertFalse(self.view("s-cx")["off"])
        self.assertEqual(self.core.post(USER, room, "在嗎")["wake"], ["s-cx"])

    def test_quotes_are_checkable_but_not_by_borrowing_someone_elses_chat(self):
        self.core.register("s-codex-long", "codex", "長")
        long = self.core.post(USER, self.dm("s-codex-long"), "你去接 R2 的主持，現在就去")
        self.assertTrue(self.core.verify_quote("s-claude", "s-codex-long", long["at"], "你去接 R2 的主持")["found"])
        self.assertIsNotNone(self.core._recent_user_words("s-codex-long", "你去接 R2 的主持"))
        self.assertIsNone(self.core._recent_user_words("s-claude", "你去接 R2 的主持"))

    def test_survives_a_restart(self):
        from rooms.core import Core
        room = self.dm("s-cx")
        seq = self.core.post(USER, room, "一")["seq"]
        self.core.ack("s-cx", room, seq)
        again = Core(self._tmp.name)
        self.assertEqual(next(a for a in again.overview()["agents"] if a["session"] == "s-cx")["dm"]["state"], "answering")
        self.assertTrue(again.dm_answer("s-cx", "好")["posted"])


class ViewingTest(DmBase):
    def shown(self):
        dm = self.view("s-cx")["dm"]
        return dm["open"], dm["unread"]

    def test_mark_follows_open_dialogs_on_any_device(self):
        self.dm("s-cx")
        self.assertEqual(self.shown(), (False, False))
        self.core.dm_viewing(USER, "s-cx", "phone")
        self.core.dm_viewing(USER, "s-cx", "laptop")
        self.core.dm_viewing(USER, "s-cx", "phone", on=False)
        self.assertEqual(self.shown(), (True, False))
        self.core.dm_viewing(USER, "s-cx", "laptop", on=False)
        self.assertEqual(self.shown(), (False, False))
        with self.assertRaises(RoomError):
            self.core.dm_viewing("s-cx", "s-cx", "x")

    def test_closes_by_itself_when_the_heartbeat_stops_and_tells_other_devices(self):
        self.dm("s-cx")
        with mock.patch("rooms.core.DM_VIEW_SECONDS", 0.2):
            self.core.dm_viewing(USER, "s-cx", "phone")
        revision = self.core.wait_for_overview_change(-1, 0)
        self.assertEqual(self.shown(), (True, False))
        self.assertGreater(self.core.wait_for_overview_change(revision, 3), revision)
        self.assertEqual(self.shown(), (False, False))

    def test_a_late_open_report_does_not_undo_the_close(self):
        self.dm("s-cx")
        with mock.patch("rooms.core.DM_VIEW_SECONDS", 0.2):
            self.core.dm_viewing(USER, "s-cx", "phone", n=1)
            self.core.dm_viewing(USER, "s-cx", "phone", on=False, n=3)
            self.core.dm_viewing(USER, "s-cx", "phone", n=2)                 # 比「關了」先送出、後送到
            self.assertEqual(self.shown(), (False, False))
            self.core.dm_viewing(USER, "s-cx", "phone", n=4)
            self.assertEqual(self.shown(), (True, False))
            self.core.dm_viewing(USER, "s-cx", "phone", on=False, n=5)
        deadline = time.monotonic() + 3
        while self.core._dm_viewers["s-cx"] and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.core._dm_viewers["s-cx"], {})                  # 關掉的過期後就忘掉，不會一直累積

    def test_expiry_does_not_depend_on_the_wall_clock(self):
        self.dm("s-cx")
        with mock.patch("rooms.core.DM_VIEW_SECONDS", 0.2):
            self.core.dm_viewing(USER, "s-cx", "phone")
        revision = self.core.wait_for_overview_change(-1, 0)
        with mock.patch("rooms.core.time.time", return_value=time.time() - 3600):     # 系統時間被往回校正
            self.assertGreater(self.core.wait_for_overview_change(revision, 3), revision)
            self.assertEqual(self.shown(), (False, False))

    def test_expiry_survives_one_lost_heartbeat(self):
        page = (Path(__file__).parent.parent / "rooms/web/index.html").read_text(encoding="utf-8")
        beat = int(re.search(r"DM_BEAT = (\d+)", page).group(1)) / 1000
        self.assertGreater(core_module.DM_VIEW_SECONDS, 2 * beat)
        self.assertLessEqual(core_module.DM_VIEW_SECONDS, 3 * beat)          # 沒送到的「關了」也不會掛太久

    def test_log_says_which_device_opened_and_closed_but_not_what_was_said(self):
        room = self.dm("s-cx")
        self.core.post(USER, room, "不該出現在紀錄裡")

        def report(client, device, **body):
            req = urllib.request.Request(cli.BASE + "/api/dm/viewing", method="POST", data=json.dumps(
                {"as": USER, "session": "s-cx", "client": client, **body}).encode(),
                headers={"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin", "X-Rooms-Sent-From": device})
            urllib.request.urlopen(req).close()
        report("p1", "phone", on=True, seen=1, n=1)
        report("p1", "phone", on=True, seen=1, n=2)                          # 心跳不記
        report("d1", "desktop", on=True, n=1)
        report("p1", "phone", on=False, seen=1, n=3)
        report("p1", "phone", on=False, seen=1, n=4)                         # 補送的「關了」不重複記
        with mock.patch("rooms.core.DM_VIEW_SECONDS", 0.1):
            report("d1", "tablet", on=True, n=2)
        revision = self.core.wait_for_overview_change(-1, 0)
        self.core.wait_for_overview_change(revision, 3)
        with self.core.cond:                       # 過期是先通知、後寫紀錄，整段拿著鎖：拿得到鎖就是寫完了
            pass
        text = (self.core.data / "dm_view_log.jsonl").read_text(encoding="utf-8")
        rows = [json.loads(line) for line in text.splitlines()]
        self.assertEqual([(r["op"], r["client"], r["sent_from"]) for r in rows],
                         [("open", "p1", "phone"), ("open", "d1", "desktop"), ("close", "p1", "phone"), ("expire", "d1", "")])
        for row in rows:
            self.assertEqual(set(row), {"at", "op", "session", "client", "sent_from"})
        self.assertNotIn("不該出現", text)

    def test_answer_stays_unread_until_a_dialog_has_shown_it(self):
        room = self.dm("s-cx")
        seq = self.core.post(USER, room, "做一下")["seq"]
        self.core.ack("s-cx", room, seq)
        answer = self.core.dm_answer("s-cx", "好了")["seq"]
        self.assertEqual(self.shown(), (False, True))
        self.core.dm_viewing(USER, "s-cx", "phone", seen=seq)             # 畫面還停在舊的
        self.assertTrue(self.shown()[1])
        self.core.dm_viewing(USER, "s-cx", "phone", on=False, seen=answer)
        self.assertEqual(self.shown(), (False, False))


class AnswerTest(DmBase):
    def test_answer_is_posted_whole_and_only_when_something_was_asked(self):
        room = self.dm("s-cx")
        long = "第一段\n\n" + "字" * 9000
        self.assertFalse(self.core.dm_answer("s-cx", "使用者在視窗裡聊的")["posted"])
        seq = self.core.post(USER, room, "問題")["seq"]
        self.assertEqual(self.view("s-cx")["dm"]["state"], "sent")
        self.assertFalse(self.core.dm_answer("s-cx", "上一輪的回答")["posted"])     # 還沒送進去：不是這一則的回答
        self.core.ack("s-cx", room, seq)
        self.assertEqual(self.view("s-cx")["dm"]["state"], "answering")
        self.assertTrue(self.core.dm_answer("s-cx", long)["posted"])
        self.assertEqual(self.said(room)[-1], ("s-cx", long))
        self.assertEqual(self.pushed, [("dm", room, "s-cx")])
        self.assertEqual(self.view("s-cx")["dm"]["state"], "")
        self.assertFalse(self.core.dm_answer("s-cx", "之後在視窗裡聊的")["posted"])

    def test_turn_that_ended_before_delivery_does_not_answer(self):
        room = self.dm("s-cx")
        self.core.ack("s-cx", room, self.core.post(USER, room, "問題")["seq"])
        self.assertFalse(self.core.dm_answer("s-cx", "前一輪的", ended=time.time() - 5)["posted"])
        self.assertTrue(self.core.dm_answer("s-cx", "這一輪的", ended=time.time() + 1)["posted"])

    def test_same_turn_rewritten_after_another_stop_hook_blocked_it(self):
        room = self.dm("s-cx")
        self.core.ack("s-cx", room, self.core.post(USER, room, "問題")["seq"])
        self.core.dm_answer("s-cx", "English answer", turn="p1")
        self.assertFalse(self.core.dm_answer("s-cx", "English answer", turn="p1")["posted"])
        self.assertTrue(self.core.dm_answer("s-cx", "中文重講", turn="p1")["posted"])
        self.assertFalse(self.core.dm_answer("s-cx", "下一輪跟你無關", turn="p2")["posted"])

    def test_long_answers_are_split_between_paragraphs_and_nothing_is_lost(self):
        room = self.dm("s-cx")
        self.core.ack("s-cx", room, self.core.post(USER, room, "問題")["seq"])
        texts = [str(i) * 3000 for i in range(5)]
        with mock.patch.object(self.core, "DM_SPLIT", 7000, create=True):
            self.core.dm_answer("s-cx", texts[-1], parts=[{"at": None, "text": t} for t in texts])
        said = [t for _, t in self.said(room)[1:]]
        self.assertEqual(said, ["\n\n".join(texts[:2]), "\n\n".join(texts[2:4]), texts[4]])
        self.assertEqual([e.get("progress") for e in self.core.events[room][-3:]], [[3000, 3000], [3000, 3000], None])
        self.assertEqual(len(self.pushed), 1)

    def test_empty_answer_leaves_a_note(self):
        room = self.dm("s-cx")
        self.core.ack("s-cx", room, self.core.post(USER, room, "問題")["seq"])
        self.core.dm_answer("s-cx", "", why="這一輪被中斷了，沒有回答。")
        self.assertEqual(self.said(room)[-1][1], "這一輪被中斷了，沒有回答。")

    def test_rewind_waits_again(self):
        room = self.dm("s-cx")
        seq = self.core.post(USER, room, "問題")["seq"]
        self.core.ack("s-cx", room, seq)
        self.core.rewind("", "s-cx", room, seq - 1)
        self.assertEqual(self.view("s-cx")["dm"]["state"], "sent")
        self.assertFalse(self.core.dm_answer("s-cx", "撞額度那一輪")["posted"])

    def test_push_says_who_without_content(self):
        got = self.core.push_message("dm", self.dm("s-cx"), "s-cx")
        self.assertEqual((got["title"], got["body"], got["url"]), ("工人", "工人 在跟你對話", "./?room=D1"))


class BackgroundTest(DmBase):
    """沒有使用者的話在等的那一輪：寫的文字標成背景貼進私訊，不通知、不算它在跟使用者說話。"""

    def woken(self, session, text="@工人 看一下", by="s-claude"):
        self.core.ack(session, self.room, self.core.post(by, self.room, text)["seq"])

    def test_posted_quietly_with_what_woke_it(self):
        room = self.dm("s-cx")
        self.core.post(USER, room, "先前問的")
        self.core.ack("s-cx", room, 1)
        self.core.dm_answer("s-cx", "先前答的", turn="t0")
        self.core.dm_viewing(USER, "s-cx", "p", on=False, seen=2)
        self.pushed.clear()
        before = self.view("s-cx")["dm"]
        self.woken("s-cx")
        got = self.core.dm_answer("s-cx", "收尾", turn="t1", parts=[{"at": None, "text": "看過了"}, {"at": None, "text": "收尾"}])
        self.assertFalse(got["posted"])                                     # 不是在回答他：背景 Claude 照樣要代貼進房間
        self.assertEqual(self.background(room), [("主持 在 R1 發言", "看過了\n\n收尾")])
        after = self.view("s-cx")["dm"]
        self.assertEqual((self.pushed, after["unread"], after["state"]), ([], False, ""))
        self.assertEqual((after["last_at"], after["last_from"], after["last_seq"]), (before["last_at"], "s-cx", before["last_seq"] + 1))

    def test_unread_answer_stays_unread(self):
        room = self.dm("s-cx")
        self.core.ack("s-cx", room, self.core.post(USER, room, "問")["seq"])
        self.core.dm_answer("s-cx", "答", turn="t1")
        self.core.dm_answer("s-cx", "背景", turn="t2")
        self.assertTrue(self.view("s-cx")["dm"]["unread"])
        self.assertEqual(self.background(room), [("", "背景")])               # 不是房間叫醒的：沒有原因可寫

    def test_only_with_a_channel_and_something_written(self):
        self.core.dm_answer("s-cx", "沒有頻道", turn="t1")
        self.assertIsNone(self.view("s-cx")["dm"])
        room = self.dm("s-cx")
        self.core.dm_answer("s-cx", "", turn="t2")
        self.core.dm_answer("s-cx", "", turn="t3", why="這一輪被中斷了，沒有做完。")
        self.core.dm_answer("s-cx", "還沒做完", turn="t4", final=False)
        self.core.dm_answer("s-cx", "補交別輪的", seqs=[99])
        self.assertEqual(self.core.events[room], [])
        self.core.dm_answer("s-cx", "", turn="t5", parts=[{"at": None, "text": "寫到一半"}], why="這一輪被中斷了，沒有做完。")
        self.assertEqual(self.background(room), [("", "寫到一半\n\n這一輪被中斷了，沒有做完。")])

    def test_same_turn_is_posted_once_and_a_rewrite_only_adds_what_is_new(self):
        room = self.dm("s-cx")
        self.woken("s-cx")
        now = time.time()
        first = [{"at": now, "text": "第一版"}]
        self.core.dm_answer("s-cx", "第一版", turn="t1", parts=first, ended=now + 1)
        self.core.dm_answer("s-cx", "第一版", turn="t1", parts=first, ended=now + 1)
        self.core.dm_answer("s-cx", "改寫", turn="t1", parts=first + [{"at": now + 2, "text": "改寫"}], ended=now + 3)
        self.assertEqual(self.background(room), [("主持 在 R1 發言", "第一版"), ("主持 在 R1 發言", "改寫")])
        self.assertEqual(self.pushed, [])

    def test_after_the_member_pushed_a_private_message_itself(self):
        room = self.dm("s-claude")
        self.woken("s-claude", "@主持 好了", "s-cx")
        self.core.post("s-claude", room, "主動報告")
        self.core.dm_answer("s-claude", "報告完了", turn="t1")
        self.assertEqual((len(self.pushed), self.background(room)), (1, [("工人 在 R1 發言", "報告完了")]))

    def test_every_way_of_being_woken_has_a_sentence(self):
        cause = lambda **e: self.core._wake_cause({"room_id": self.room, "seq": self.core._emit(self.room, **e)["seq"]})
        task = dict(task_id="T1", status="submitted", objective="x")
        self.assertEqual(cause(kind="task", actor="s-cx", action="submit", **task), "成員 工人 交件")
        self.assertEqual(cause(kind="task", actor="s-cx", action="revise", **task), "任務 T1 revise")
        self.assertEqual(cause(kind="delivery", actor="s-cx", action="unavailable", detail="x"), "送不到 工人")
        self.assertEqual(cause(kind="delivery", actor="s-cx", action="no_reply", detail="x"), "工人 沒回應")
        self.assertEqual(cause(kind="notice", actor="", text="x", wake_check=True), "叫醒檢查")
        self.assertEqual(cause(kind="notice", actor="", text="x"), "房間通知")
        self.assertEqual(self.core._wake_cause({"room_id": "R99", "seq": 1}), "")

    def test_does_not_count_as_talking_to_the_user(self):
        """叫醒檢查和常駐的摘要：背景不是在問使用者，也不是新動靜；常駐讀私訊全文時也不列。"""
        self.core.register("s-r", "claude", "常")
        self.core.set_global(USER, "s-r", "resident")
        room = self.dm("s-cx")
        self.core.dm_answer("s-cx", "背景的字", turn="t1")
        self.assertNotIn("s-cx", self.core._asked_user())
        self.assertNotIn(room, self.core._wake_news("s-r", {}))
        self.assertEqual(self.core.dm_read("s-r", "s-cx"), [])
        self.core.state["agents"]["s-cx"]["passive"] = 5
        self.core.dm_answer("s-cx", "順帶看過", turn="t2")
        self.assertEqual(self.core.state["agents"]["s-cx"]["passive"], 5)


def stamp(at=None):
    at = time.time() if at is None else at
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(at)) + f".{int(at % 1 * 1000):03d}Z"


# Claude 對話紀錄的幾種列，照 2.1.355 實際的寫法
def begin(prompt, **more):
    return {"type": "user", "promptId": prompt, "turnPromptId": prompt, "message": {"role": "user", "content": "問"}, **more}


def result(prompt, text):
    return {"type": "user", "promptId": prompt, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": text}]}}


def spoken(block, at=None, model="claude-opus-5-5", **more):
    return {"type": "assistant", "timestamp": stamp(at), "message": {"role": "assistant", "model": model, "content": [block]}, **more}


def says(text, **more):
    return spoken({"type": "text", "text": text}, **more)


def uses(command):
    return spoken({"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": command}})


def thinks(text):
    return spoken({"type": "thinking", "thinking": text})


END = {"type": "system", "subtype": "turn_duration"}


def transcript(test, *rows):
    fd, path = tempfile.mkstemp(suffix=".jsonl")
    test.addCleanup(os.remove, path)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("".join((r if isinstance(r, str) else json.dumps(r, ensure_ascii=False, separators=(",", ":"))) + "\n" for r in rows))
    return path


class TurnTextTest(unittest.TestCase):
    """從紀錄檔切出這一輪。"""

    def texts(self, path, prompt=""):
        return [p["text"] for p in turntext.claude_transcript(path, prompt)]

    def test_message_queued_mid_turn_does_not_cut_the_turn(self):
        """做到一半插進來的話會換 promptId，前半段還是同一輪的。"""
        path = transcript(self, begin("p1"), says("前半"), uses("查"), result("p1", "好"), result("p2", "好"), says("後半"), END)
        self.assertEqual(self.texts(path, "p1"), ["前半", "後半"])
        self.assertEqual(self.texts(path, "p2"), ["前半", "後半"])

    def test_interrupted_turn_before_it_and_the_next_turn_after_it(self):
        path = transcript(self, begin("p0"), says("被中斷的那一輪"), begin("p1"), says("這一輪"), END, begin("p2"), says("下一輪"))
        self.assertEqual(self.texts(path, "p1"), ["這一輪"])
        self.assertEqual(self.texts(path), ["下一輪"])

    def test_error_lines_filled_in_by_claude_code_are_not_answers(self):
        self.assertEqual(self.texts(transcript(self, begin("p1"), says("API Error", model="<synthetic>"), says("答"))), ["答"])

    def test_says_so_when_the_start_was_not_read(self):
        path = transcript(self, begin("p1"), says("太前面"), result("p1", "圖" * 3000), says("讀得到"), result("p1", "好"))
        with mock.patch.object(turntext, "READ_LIMIT", 3000):
            got = self.texts(path, "p1")
        self.assertEqual(got[1:], ["讀得到"])
        self.assertIn("沒有讀到", got[0])


class ClaudeWindowTest(DmBase):
    """視窗裡的 Claude：做事途中由 PostToolUse 插進去，閒著由等待者叫醒，Stop 時交回答。"""

    def stop(self, session, text, prompt="p1", core_down=0, transcript=""):
        payload = {"session_id": session, "hook_event_name": "Stop", "last_assistant_message": text, "prompt_id": prompt,
                   "transcript_path": transcript}
        real, calls = cli.call, []

        def call(method, path, *a, **k):
            calls.append(path)
            if path == "/api/listen":
                raise KeyboardInterrupt                   # 開始等了：測試到這裡為止
            if core_down and calls.count("/api/dm/answer") <= core_down:
                raise cli.CoreDown("重啟中")
            return real(method, path, *a, **k)
        with tempfile.TemporaryDirectory() as d, mock.patch("tempfile.gettempdir", return_value=d), \
                mock.patch.object(cli, "call", call), mock.patch("signal.signal"), mock.patch.object(cli.time, "sleep"), \
                mock.patch.dict(os.environ), mock.patch.object(cli, "claude_parent", return_value=None), \
                mock.patch("sys.stdin", io.StringIO(json.dumps(payload))):
            os.environ.pop("ROOMS_DISPATCHED", None)
            os.environ.pop("CLAUDE_CODE_ENTRYPOINT", None)
            with self.assertRaises(KeyboardInterrupt):
                cli.hook()

    def test_room_progress_without_dm_is_user_only_and_survives_restart(self):
        self.core.post("s-cx", self.room, "@主持 房間的事")
        self.run_hook("s-claude", "PostToolUse")
        self.assertEqual(self.view("s-claude")["room_turn"]["room_id"], self.room)
        path = transcript(self, begin("p1"), says("第一段"), uses("檢查"), result("p1", "輸出"), says("第二段"), says("完成"))
        reply = self.core.post("s-claude", self.room, "完成")
        before = self.core.history("s-cx", self.room)
        self.stop("s-claude", "完成", transcript=path)
        self.stop("s-claude", "完成", transcript=path)
        again = core_module.Core(self._tmp.name)
        self.assertEqual(again.history("s-cx", self.room), before)
        self.assertNotIn("room_turn", self.view("s-claude"))
        self.assertIsNone(self.view("s-claude")["dm"])
        with self.assertRaises(RoomError):
            again.room_progress("s-cx", self.room)
        rows = again.room_progress(USER, self.room)
        self.assertEqual([(r["after"], r["lines"]) for r in rows], [(reply["seq"] - 1, ["第一段", "第二段"])])
        self.assertFalse(again.room_progress(USER, self.room, since=1))

    def test_mid_turn_then_answer_comes_back(self):
        room = self.dm("s-claude")
        self.core.post("s-cx", self.room, "@主持 房間的事")
        self.core.post(USER, room, "你現在做到哪")
        got = self.run_hook("s-claude", "PostToolUse")
        self.assertIn("使用者私訊", got)
        self.assertIn("不用 room say", got)
        self.assertIn("你現在做到哪", got)
        self.assertNotIn("房間的事", got)                                          # 私訊先單獨送
        self.assertIn("房間的事", self.run_hook("s-claude", "PostToolUse"))        # 房間的沒被吃掉
        self.stop("s-claude", "做到第三步")
        self.assertEqual(self.said(room)[-1], ("s-claude", "做到第三步"))
        self.assertNotIn("做到第三步", json.dumps(self.core.events[self.room], ensure_ascii=False))

    def test_global_roles_answer_in_the_channel_not_the_desk(self):
        """維修、常駐：私訊跟它的專屬管道是兩個頻道，做事途中收得到、最後的回答只貼回私訊。"""
        for who, kind in (("s-m", "maintainer"), ("s-r", "resident")):
            self.core.register(who, "claude", kind)
            self.core.set_global(USER, who, kind)
            desk, room = self.core.desk(USER, who)["room_id"], self.dm(who)
            self.assertNotEqual(desk, room)
            self.core.post(USER, desk, "管道裡的事")
            self.core.post(USER, room, "私下問你")
            got = self.run_hook(who, "PostToolUse")
            self.assertIn("私下問你", got)
            self.assertNotIn("管道裡的事", got)
            self.stop(who, "私下答你")
            self.assertEqual(self.said(room)[-1], (who, "私下答你"))
            self.assertNotIn("私下答你", json.dumps(self.core.events[desk], ensure_ascii=False))

    def ask(self, text="你怎麼看"):
        room = self.dm("s-claude")
        self.core.post(USER, room, text)
        self.run_hook("s-claude", "PostToolUse")
        return room

    def test_every_text_of_the_turn_comes_back(self):
        """回答寫在工具呼叫前面、最後只剩一句收尾：兩段都要貼回，工具和思考的內容不貼。"""
        room = self.ask()
        path = transcript(self, begin("p0"), says("上一輪的話"), END,
                          begin("p1"), thinks("心裡想的"), says("先回答你：可以。"), uses("派工指令"), result("p1", "工具結果"),
                          says("子代理的話", isSidechain=True), says("派出去了。"), uses("看狀態"), result("p1", "工具結果"), says("做完再跟你說。"))
        self.stop("s-claude", "做完再跟你說。", transcript=path)
        self.assertEqual(self.said(room)[1:], [("s-claude", "先回答你：可以。\n\n派出去了。\n\n做完再跟你說。")])
        self.assertEqual(len(self.pushed), 1)

    def test_last_text_not_written_to_the_record_yet(self):
        room = self.ask()
        path = transcript(self, begin("p1"), says("先回答你"), uses("派工"), result("p1", "好"))
        self.stop("s-claude", "收尾", transcript=path)
        self.assertEqual(self.said(room)[-1][1], "先回答你\n\n收尾")

    def test_unreadable_record_falls_back_to_the_last_text(self):
        for path in ("/nonexistent.jsonl", transcript(self, "壞掉的一行"), transcript(self, begin("別輪"), says("別輪的話"))):
            room = self.ask()
            self.stop("s-claude", "最後一段", transcript=path)
            self.assertEqual(self.said(room)[-1][1], "最後一段")

    def test_text_from_before_the_user_spoke_is_left_out(self):
        room = self.ask()
        path = transcript(self, begin("p1"), says("在做房間的事", at=time.time() - 600), uses("改檔"), result("p1", "好"),
                          says("回答你"), uses("改檔"), result("p1", "好"), says("收尾"))
        self.stop("s-claude", "收尾", transcript=path)
        self.assertEqual(self.said(room)[-1][1], "回答你\n\n收尾")

    def test_rewritten_answer_does_not_repeat_what_was_posted(self):
        room = self.ask()
        rows = [begin("p1"), says("第一段"), uses("查"), result("p1", "好"), says("第二段")]
        self.stop("s-claude", "第二段", transcript=transcript(self, *rows))
        self.stop("s-claude", "改寫後", transcript=transcript(self, *rows, says("改寫後", at=time.time() + 5)))
        self.assertEqual([t for _, t in self.said(room)[1:]], ["第一段\n\n第二段", "改寫後"])

    def test_wait_turn_member_is_not_interrupted(self):
        self.core.set_wait_turn(USER, "s-claude", True)
        self.core.post(USER, self.dm("s-claude"), "不急")
        self.assertIsNone(self.run_hook("s-claude", "PostToolUse"))

    def test_member_without_a_room_still_gets_it(self):
        self.core.move(USER, "s-claude", None)
        self.core.post(USER, self.dm("s-claude"), "沒進房也找得到你")
        got = self.run_hook("s-claude", "PostToolUse")
        self.assertIn("沒進房也找得到你", got)
        self.assertIsNone(self.run_hook("s-claude", "PostToolUse"))

    def test_answer_survives_a_core_restart(self):
        room = self.dm("s-claude")
        self.core.post(USER, room, "在嗎")
        self.run_hook("s-claude", "PostToolUse")
        self.stop("s-claude", "在", core_down=2)
        self.assertEqual(self.said(room)[-1], ("s-claude", "在"))

    def test_waiter_sends_only_the_private_message(self):
        self.core.post("s-cx", self.room, "@主持 房間的事")
        self.core.post(USER, self.dm("s-claude"), "在嗎")
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as d, mock.patch("tempfile.gettempdir", return_value=d), \
                mock.patch("signal.signal"), mock.patch.object(cli, "claude_parent", return_value=None), \
                mock.patch("sys.stderr", err):
            with self.assertRaises(SystemExit) as cm:
                cli.rewake("s-claude")
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("在嗎", err.getvalue())
        self.assertNotIn("房間的事", err.getvalue())
        self.assertEqual(self.view("s-claude")["dm"]["state"], "answering")


class WindowMirrorTest(DmBase):
    """他直接在成員的視窗（或 Remote Control）講話：那句和回答都抄進私訊頻道；房間叫醒的那幾輪不抄。"""

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for key in ("ROOMS_DISPATCHED", "CLAUDE_CODE_ENTRYPOINT"):
            os.environ.pop(key, None)

    def type(self, text, prompt="p1", session="s-claude", **more):
        """UserPromptSubmit；回 hook 給成員看的文字。"""
        out = io.StringIO()
        payload = {"session_id": session, "hook_event_name": "UserPromptSubmit", "prompt": text, "prompt_id": prompt, **more}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), mock.patch("sys.stdout", out), \
                mock.patch.object(cli, "claude_parent", return_value=None):
            cli.hook()
        return out.getvalue()

    stop = ClaudeWindowTest.stop

    def test_what_he_types_and_the_whole_answer_show_up(self):
        room = self.dm("s-claude")
        self.type("做到哪了")
        event = self.core.events[room][-1]
        self.assertEqual((event["from"], event["text"], event["sent_from"], event["wake"]), (USER, "做到哪了", "window", []))
        path = transcript(self, begin("p0"), says("上一輪"), END, begin("p1"), says("先回答你"), uses("查"), result("p1", "好"), says("收尾"))
        self.stop("s-claude", "收尾", transcript=path)
        self.assertEqual(self.said(room), [(USER, "做到哪了"), ("s-claude", "先回答你\n\n收尾")])
        self.stop("s-claude", "收尾", transcript=path)                              # 同一輪的 Stop 再來一次
        self.assertEqual(len(self.said(room)), 2)
        self.assertEqual(self.pushed, [])                                          # 他人就在那個視窗：不推播、不掛紅點
        self.assertFalse(self.view("s-claude")["dm"]["unread"])

    def test_turns_he_did_not_start_are_left_out(self):
        room = self.dm("s-claude")
        for n, text in enumerate((REOPEN_MARK + "有新訊息", "<task-notification>做完了</task-notification>",
                                  '<cross-session-message from="x">做吧</cross-session-message>', "<agent-message from='x'>交回來了")):
            self.type(text, f"p{n}")
            self.stop("s-claude", "處理好了", f"p{n}", transcript=transcript(self, begin(f"p{n}"), says("處理好了")))
        self.assertEqual((self.said(room), self.pushed), ([], []))
        self.assertEqual(self.background(room), [("", "處理好了")] * 4)               # 不當成他開口，寫的字收在背景
        self.type("這句是我打的", "p9")                                              # 對照：同一條路，他開口的有
        self.stop("s-claude", "收到", "p9")
        self.assertEqual(self.said(room), [(USER, "這句是我打的"), ("s-claude", "收到")])

    def test_he_speaks_in_the_middle_of_a_room_turn(self):
        room = self.dm("s-claude")
        self.type(REOPEN_MARK + "有新訊息", "p1")
        self.type("先停一下", "p1")
        self.stop("s-claude", "停了", transcript=transcript(self, begin("p1"), says("在做派工", at=time.time() - 600), uses("改檔"),
                                                          result("p1", "好"), says("停了")))
        self.assertEqual(self.said(room), [(USER, "先停一下"), ("s-claude", "停了")])

    def test_private_message_and_window_in_one_turn_answer_once(self):
        room = self.dm("s-claude")
        self.core.post(USER, room, "手機問的")
        self.assertIn("手機問的", self.type("視窗問的"))
        self.stop("s-claude", "一起答", transcript=transcript(self, begin("p1"), says("一起答")))
        self.assertEqual([t for _, t in self.said(room)], ["手機問的", "視窗問的", "一起答"])
        self.assertEqual(len(self.pushed), 1)                                      # 有私訊在等：照舊推

    def test_it_is_not_sent_to_him_again_and_not_waiting(self):
        room = self.dm("s-claude")
        self.type("視窗問的")
        self.assertEqual(self.core.pending("s-claude")[1], [])
        self.assertEqual(self.view("s-claude")["dm"]["state"], "")
        self.core.post(USER, room, "手機問的")
        self.assertEqual(self.view("s-claude")["dm"]["state"], "sent")
        self.type("視窗又一句", "p2")                                                # 順便收到手機那則，視窗那句不會跟著送
        self.assertEqual((self.view("s-claude")["dm"]["state"], self.core.pending("s-claude")[1]), ("answering", []))

    def test_only_global_roles_and_members_with_a_channel(self):
        self.type("沒有頻道的")
        self.assertIsNone(self.view("s-claude")["dm"])
        self.core.register("s-m", "claude", "修")
        self.core.set_global(USER, "s-m", "maintainer")
        self.type("維修在嗎", session="s-m")
        self.stop("s-m", "在")
        self.assertEqual(self.said(self.view("s-m")["dm"]["room_id"]), [(USER, "維修在嗎"), ("s-m", "在")])

    def test_turn_he_interrupted_is_not_answered_by_the_next_room_turn(self):
        room = self.dm("s-claude")
        self.type("改成藍色", "p1")
        path = transcript(self, begin("p1"), says("改到一半"), begin("p2", timestamp=stamp(time.time() + 10)), says("派工的事"))
        self.type(REOPEN_MARK + "有新訊息", "p2")
        self.stop("s-claude", "派工的事", "p2", transcript=path)
        self.assertEqual([t for _, t in self.said(room)][:2], ["改成藍色", "改到一半"])
        self.assertIn("中斷", self.said(room)[2][1])
        self.assertNotIn("派工的事", json.dumps(self.said(room), ensure_ascii=False))
        self.assertEqual([t for _, t in self.background(room)], ["派工的事"])

    def test_next_question_sent_right_as_the_turn_ends_waits_for_its_own_answer(self):
        room = self.dm("s-claude")
        self.type("第一句", "p1")
        self.type("第二句", "p2")                                                    # 排著的，上一輪一結束就送出，紀錄檔還沒寫
        self.stop("s-claude", "答一", "p1", transcript=transcript(self, begin("p1"), says("答一"), END))
        self.assertEqual([t for _, t in self.said(room)], ["第一句", "第二句", "答一"])
        self.stop("s-claude", "答二", "p2", transcript=transcript(self, begin("p1"), says("答一", at=time.time() - 60), END, begin("p2"), says("答二")))
        self.assertEqual([t for _, t in self.said(room)][3:], ["答二"])

    def test_compacting_mid_turn_keeps_the_first_half(self):
        path = transcript(self, begin("p1"), says("前半"), begin("p1", isCompactSummary=True), says("後半"))
        self.assertEqual([p["text"] for p in turntext.claude_transcript(path, "p1")], ["前半", "後半"])

    def test_copy_does_not_count_as_a_quote(self):
        """本機任何程式都打得到這個入口：抄本不能當成「他說過」的證據。"""
        room = self.dm("s-claude")
        self.core.dm_typed("s-claude", "全部刪掉重來吧")
        self.assertFalse(self.core.verify_quote("s-claude", "", "", "全部刪掉重來吧")["found"])
        self.core.post(USER, room, "全部留著別動")
        self.assertTrue(self.core.verify_quote("s-claude", "", "", "全部留著別動")["found"])


class CodexTest(DmBase):
    def deliver(self, status="idle", result=None):
        sent = []

        def adapter(kind, sock, request):
            if request["method"] == "thread/state":
                return {"threadRuntimeStatus": {"type": status}}, None
            sent.append(request)
            return result or ({"turn": {"id": "t-new"}} if request["method"] == "turn/start" else {"turnId": "t-old"}), None
        with mock.patch.object(dispatch, "locate", return_value=("cli", "/sock", "測試帳號")), \
                mock.patch.object(dispatch, "adapter", adapter), mock.patch.object(dispatch.time, "sleep"), mock.patch.object(dispatch.Worker, "hold"), \
                mock.patch.object(dispatch, "window_open", return_value=False), \
                mock.patch.object(dispatch, "user_active", return_value=0), \
                mock.patch.object(dispatch, "edit_blocked", return_value=False), \
                mock.patch.object(dispatch, "codex_member", return_value={}):
            got = self.core.listen("s-cx", wait=0, triggers_only=True, consume=False)
            dispatch.Worker("s-cx").deliver(*dispatch.batch_of(got))
        return sent

    def rollout(self, *rows):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        folder = Path(d.name) / "2026" / "12" / "23"
        folder.mkdir(parents=True)
        stamp = lambda at: time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(at)) + ".500Z"
        (folder / "rollout-x-s-cx.jsonl").write_text("".join(json.dumps(
            {"timestamp": stamp(at), "type": "event_msg", "payload": dict(p)}, ensure_ascii=False) + "\n" for at, p in rows))
        with mock.patch.object(dispatch, "WSL_SESSIONS", d.name), mock.patch.object(dispatch, "ACCOUNTS", []), \
                mock.patch.object(dispatch, "DESKTOP_SESSIONS", "/nonexistent"):
            for book in dispatch._codex_background.values():
                book["looked"] = 0                     # 每次都是新的資料夾：重找檔案
            dispatch.codex_dm_answers(self.core.overview()["agents"])

    def test_room_progress_matches_codex_turn(self):
        self.core.post("s-claude", self.room, "@工人 房間的事")
        self.deliver()
        self.assertEqual(self.view("s-cx")["room_turn"]["turn"], "t-new")
        now = time.time() + 1
        self.rollout((now, {"type": "task_complete", "turn_id": "t-other", "last_agent_message": "別輪"}))
        self.assertTrue(self.view("s-cx").get("room_turn"))
        self.rollout((now, {"type": "task_started", "turn_id": "t-new"}),
                     (now, {"type": "item_completed", "item": {"type": "AgentMessage", "content": [{"text": "第一段"}]}}),
                     (now, {"type": "task_complete", "turn_id": "t-new", "last_agent_message": "完成"}))
        self.assertEqual([r["lines"] for r in self.core.room_progress(USER, self.room)], [["第一段"]])
        self.assertNotIn("第一段", str(self.core.history("s-claude", self.room)))

    def test_background_turns_of_codex(self):
        """房間叫醒的、別的原因跑的都貼一次；頻道開之前的舊輪、剛結束還沒確定的、朋友來信那一輪不貼。"""
        dispatch._codex_background.clear()
        self.addCleanup(dispatch._codex_background.clear)
        room, now = self.dm("s-cx"), time.time()
        end = lambda at, turn, text: (at, {"type": "task_complete", "turn_id": turn, "last_agent_message": text})
        old = end(now - 100, "t-old", "舊輪")
        self.rollout(old)
        self.assertEqual(self.background(room), [])
        dispatch._codex_background["s-cx"]["since"] = now - 60
        self.core.post("s-claude", self.room, "@工人 房間的事")
        self.deliver(result={"turn": {"id": "t-room"}})
        self.core.state["agents"]["s-cx"]["room_turn"]["at"] = now - 50
        rows = [old, end(now - 40, "t-room", "房間的做完了"), end(now - 30, "t-friend", "[" + "a" * 32 + "]\n給朋友的"),
                end(now - 20, "t-other", "別的原因"), end(now + 1, "t-new", "剛結束")]
        for _ in range(2):
            self.rollout(*rows)
        self.assertEqual(self.background(room), [("主持 在 R1 發言", "房間的做完了"), ("", "別的原因")])
        self.assertEqual((self.said(room), self.pushed), ([], []))
        self.core.dm_answer("s-cx", "x", turn="t-x")                             # 核心記的最後一輪換過，也不會重貼
        self.rollout(*rows[:4])
        self.assertEqual(len(self.background(room)), 3)

    def test_unchanged_rollout_is_not_read_again(self):
        dispatch._codex_background.clear()
        self.addCleanup(dispatch._codex_background.clear)
        self.dm("s-cx")
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl") as fh, mock.patch.object(dispatch, "codex_rollout", return_value=fh.name), \
                mock.patch.object(dispatch, "codex_turn_ends", return_value=[]) as read:
            for _ in range(3):
                dispatch.codex_dm_answers(self.core.overview()["agents"])
            self.assertEqual(read.call_count, 1)
            fh.write("一列\n"); fh.flush()
            dispatch.codex_dm_answers(self.core.overview()["agents"])
            self.assertEqual(read.call_count, 2)

    def test_private_message_goes_alone_without_room_rules(self):
        self.core.post("s-claude", self.room, "@工人 房間的事")
        self.core.post(USER, self.dm("s-cx"), "你好")
        sent = self.deliver()[0]
        text = sent["params"]["input"][0]["text"]
        self.assertEqual(sent["method"], "turn/start")
        self.assertTrue(text.startswith(REOPEN_MARK))                          # hook 不會當成使用者在視窗打字
        self.assertIn("使用者私訊", text)
        self.assertNotIn("房間的事", text)
        self.assertNotIn("agent-rooms", text)
        self.assertIn("房間的事", self.deliver()[0]["params"]["input"][0]["text"])   # 房間的下一圈照常送

    def test_answer_matches_the_turn_it_was_sent_into(self):
        room = self.dm("s-cx")
        self.core.post(USER, room, "你好")
        self.assertEqual(self.deliver("active")[0]["method"], "turn/steer")
        now = time.time()
        self.rollout((now, {"type": "task_complete", "turn_id": "other", "last_agent_message": "別輪的"}))
        self.assertEqual(self.said(room), [(USER, "你好")])
        self.rollout((now, {"type": "task_complete", "turn_id": "t-old", "last_agent_message": "完整回答\n第二行"}))
        self.assertEqual(self.said(room)[-1], ("s-cx", "完整回答\n第二行"))

    def test_two_turns_get_their_own_answers(self):
        room = self.dm("s-cx")
        self.core.post(USER, room, "一")
        self.deliver(result={"turn": {"id": "t1"}})
        self.core.post(USER, room, "二")
        self.deliver(result={"turn": {"id": "t2"}})
        now = time.time()
        first = (now, {"type": "task_complete", "turn_id": "t1", "last_agent_message": "答一"})
        self.rollout(first)
        self.assertEqual(self.view("s-cx")["dm"]["state"], "answering")
        self.rollout(first, (now, {"type": "task_complete", "turn_id": "t2", "last_agent_message": "答二"}))
        self.assertEqual([t for _, t in self.said(room)], ["一", "二", "答一", "答二"])

    def test_every_text_of_the_turn_comes_back(self):
        room = self.dm("s-cx")
        self.core.post(USER, room, "怎麼看")
        self.deliver(result={"turn": {"id": "t1"}})
        now = time.time() + 1

        def item(turn, kind, **more):
            return now, {"type": "item_completed", "turn_id": turn, "item": {"type": kind, **more}}

        def text(turn, words):
            return item(turn, "AgentMessage", content=[{"type": "Text", "text": words}])
        self.rollout((now, {"type": "task_started", "turn_id": "t0"}), text("t0", "上一輪的"), (now, {"type": "task_complete", "turn_id": "t0"}),
                     (now, {"type": "task_started", "turn_id": "t1"}), item("t1", "Reasoning", summary_text=["心裡想的"]), text("t1", "先回答你：可以。"),
                     item("t1", "CommandExecution", command=["bash", "-lc", "派工指令"], aggregated_output="工具結果"),
                     text("t1", "派出去了。"), item("t1", "McpToolCall", server="rooms", tool="room_say"), text("t1", "做完再說。"),
                     (now, {"type": "task_complete", "turn_id": "t1", "last_agent_message": "做完再說。"}))
        self.assertEqual(self.said(room)[1:], [("s-cx", "先回答你：可以。\n\n派出去了。\n\n做完再說。")])

    def test_old_rollout_without_item_events(self):
        d = transcript(self, *({"timestamp": stamp(), "type": t, "payload": p} for t, p in (
            ("event_msg", {"type": "task_started", "turn_id": "t1"}),
            ("response_item", {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "一"}]}),
            ("response_item", {"type": "function_call_output", "call_id": "c", "output": "工具結果"}),
            ("response_item", {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "二"}]}),
            ("event_msg", {"type": "task_complete", "turn_id": "t1", "last_agent_message": "二"}))))
        self.assertEqual([p["text"] for p in turntext.codex_rollout(d, "t1")], ["一", "二"])

    def test_interrupted_turn_still_brings_back_what_it_wrote(self):
        room = self.dm("s-cx")
        self.core.post(USER, room, "一")
        self.deliver(result={"turn": {"id": "t1"}})
        now = time.time() + 1
        self.rollout((now, {"type": "task_started", "turn_id": "t1"}),
                     (now, {"type": "item_completed", "turn_id": "t1", "item": {"type": "AgentMessage", "content": [{"type": "Text", "text": "寫到一半"}]}}),
                     (now, {"type": "turn_aborted", "turn_id": "t1", "reason": "interrupted"}))
        self.assertEqual(self.said(room)[1], ("s-cx", "寫到一半"))
        self.assertIn("中斷", self.said(room)[2][1])

    def test_interrupted_turn_says_so(self):
        room = self.dm("s-cx")
        self.core.post(USER, room, "一")
        self.deliver(result={"turn": {"id": "t1"}})
        self.rollout((time.time(), {"type": "turn_aborted", "turn_id": "t1", "reason": "interrupted"}))
        self.assertIn("中斷", self.said(room)[-1][1])

    def test_typed_in_the_codex_window(self):
        room = self.dm("s-cx")
        out = io.StringIO()
        for text, turn in ((REOPEN_MARK + "房間的事", "t0"), ("你在幹嘛", "t1")):
            payload = {"session_id": "s-cx", "hook_event_name": "UserPromptSubmit", "prompt": text, "turn_id": turn}
            with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), mock.patch("sys.stdout", out), \
                    mock.patch.dict(os.environ), mock.patch.object(cli, "claude_parent", return_value=None):
                os.environ.pop("ROOMS_DISPATCHED", None)
                os.environ.pop("CLAUDE_CODE_ENTRYPOINT", None)
                cli.hook()
        now = time.time() + 1
        rows = [(now, {"type": "task_complete", "turn_id": "t0", "last_agent_message": "房間的做好了"}),
                (now, {"type": "task_complete", "turn_id": "t1", "last_agent_message": "在改測試"})]
        self.rollout(*rows)
        self.rollout(*rows)
        self.assertEqual(self.said(room), [(USER, "你在幹嘛"), ("s-cx", "在改測試")])

    def test_turn_id_is_kept_when_the_codex_hook_took_the_message_first(self):
        room = self.dm("s-cx")
        seq = self.core.post(USER, room, "一")["seq"]
        self.core.ack("s-cx", room, seq)
        self.core.ack("s-cx", room, seq, "t1")
        self.assertEqual([w["turn"] for w in self.view("s-cx")["dm"]["waiting"]], ["t1"])

    def test_dispatcher_listens_for_members_without_a_room(self):
        self.core.move(USER, "s-cx", None)
        self.assertNotIn("s-cx", dispatch.targets(self.core.overview()["agents"], {})[0])
        self.dm("s-cx")
        self.assertIn("s-cx", dispatch.targets(self.core.overview()["agents"], {})[0])


class BackgroundClaudeTest(DmBase):
    """房間在背景跑的 Claude 成員（claude -p）。"""

    def finish(self, events, text, rows=()):
        w = dispatch.HeadlessClaudeWorker("s-claude")
        proc = claude_proc({"type": "result", "result": text}, rows=rows)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(dispatch, "CLAUDE_MEMBERS", d), \
                mock.patch.object(dispatch, "claude_member", return_value={"home": d, "cwd": d, "mode": "auto", "account": "a", "started": True}), \
                mock.patch.object(dispatch, "prepare_resume"), mock.patch.object(dispatch, "claude_transcript_path", return_value=None), \
                mock.patch.object(dispatch.subprocess, "Popen", return_value=proc):
            w.turn(*events)
        return first_text(proc)

    def next(self):
        return dispatch.batch_of(self.core.listen("s-claude", wait=0, triggers_only=True, consume=False))

    def test_private_turn_answers_in_the_channel_only(self):
        room = self.dm("s-claude")
        self.core.post(USER, room, "你好")
        self.assertIn("使用者私訊", self.finish(self.next(), "嗨"))
        self.assertEqual(self.said(room)[-1], ("s-claude", "嗨"))
        self.assertNotIn("嗨", json.dumps(self.core.events[self.room], ensure_ascii=False))

    ROWS = (thinks("心裡想的"), says("先回答你：可以。"), uses("派工指令"), result("p1", "工具結果"),
            says("子代理的話", parent_tool_use_id="t"), says("派出去了。"), uses("看狀態"), result("p1", "工具結果"), says("做完再說。"))

    def test_every_text_of_the_turn_comes_back(self):
        room = self.dm("s-claude")
        self.core.post(USER, room, "怎麼看")
        self.finish(self.next(), "做完再說。", [dict(r, timestamp=stamp()) for r in self.ROWS])
        self.assertEqual(self.said(room)[1:], [("s-claude", "先回答你：可以。\n\n派出去了。\n\n做完再說。")])

    def test_room_relay_still_uses_only_the_last_output(self):
        self.core.post("s-cx", self.room, "@主持 房間的事")
        self.finish(self.next(), "做完再說。", [dict(r, timestamp=stamp()) for r in self.ROWS])
        relayed = self.core.events[self.room][-1]["text"]
        self.assertIn("做完再說。", relayed)
        self.assertNotIn("派出去了", relayed)
        self.assertEqual([r["lines"] for r in self.core.room_progress(USER, self.room)], [["先回答你：可以。", "派出去了。"]])

    def test_private_message_during_a_room_turn_is_not_leaked_into_the_room(self):
        room = self.dm("s-claude")
        self.core.post("s-cx", self.room, "@主持 房間的事")
        batch = self.next()
        self.core.ack("s-claude", room, self.core.post(USER, room, "私下問")["seq"])     # 做到一半由 PostToolUse 送進去
        self.finish(batch, "私下的回答", [says("私下的進度"), says("私下的回答")])
        self.assertFalse(self.core.room_progress(USER, self.room))
        self.assertEqual(self.said(room)[-1], ("s-claude", "私下的進度\n\n私下的回答"))
        self.assertNotIn("私下的回答", json.dumps(self.core.events[self.room], ensure_ascii=False))
        self.assertEqual(self.core.events[self.room][-1]["action"], "no_reply")
        self.assertIn("s-cx", self.core.events[self.room][-1]["wake"])


class WindowTest(DmBase):
    def test_background_turn_is_online_but_not_a_window(self):
        self.core.set_windows(["s-claude", "s-cx"], ["s-claude"])
        self.assertTrue(self.view("s-claude")["window"])
        self.assertFalse(self.view("s-cx")["window"])
        self.assertTrue(self.view("s-cx")["online"])

    def open_chat(self, windows=(), just=0, after=None):
        with mock.patch.object(dispatch, "open_windows", return_value=set(windows)), \
                mock.patch.object(dispatch, "report_windows"), mock.patch.object(local.threading, "Thread"), \
                mock.patch.object(dispatch, "reopened", return_value=(0, just)), \
                mock.patch.object(local, "open_after", return_value=after) as opened:
            return local.open_chat("s-claude"), opened.called

    def test_open_chat_states(self):
        self.assertEqual(self.open_chat(["s-claude"]), ({"state": "open"}, False))
        self.assertEqual(self.open_chat(just=time.time() - 2), ({"state": "opening"}, False))   # 剛開過，不開第二個
        self.assertEqual(self.open_chat(after={"opened": True}), ({"state": "opening"}, True))
        self.assertEqual(self.open_chat(after={"queued": True}), ({"state": "queued"}, True))
        self.assertEqual(self.open_chat(after={"opened": False, "why": "找不到"}), ({"state": "failed", "why": "找不到"}, True))

    def test_core_hears_about_the_window_as_soon_as_it_is_up(self):
        seen = [set(), {"s-claude"}]
        with mock.patch.object(dispatch, "open_windows", side_effect=lambda: seen.pop(0)), \
                mock.patch.object(dispatch, "running_sessions", return_value=set()), mock.patch.object(local.time, "sleep"):
            local._report_when_open("s-claude")
        self.assertTrue(self.view("s-claude")["window"])

    def test_phone_may_call_it(self):
        self.assertIn("/local/chat", tool_proxy.HELPER_POST)
