"""成員對話（使用者跟一個成員一對一講話）：核心的頻道、三條送達路、那一輪的回答貼回來、推播、開視窗。"""
import importlib.util
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from rooms import cli, dispatch, local, tool_proxy
from rooms.core import USER, RoomError
from rooms.identity import REOPEN_MARK
from tests.test_delivery import LiveServer


class DmBase(LiveServer):
    def setUp(self):
        super().setUp()
        self.pushed = []
        p = mock.patch.object(self.core, "_push_user", lambda kind, room, actor: self.pushed.append((kind, room, actor)))
        p.start()
        self.addCleanup(p.stop)

    def dm(self, session):
        return self.core.open_dm(USER, session)["room_id"]

    def said(self, room):
        return [(e["from"], e.get("text")) for e in self.core.events[room] if e["type"] in ("post", "notice")]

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
            self.assertTrue(self.core.dm_answer(who, "回答")["posted"])               # 回答照常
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


class ClaudeWindowTest(DmBase):
    """視窗裡的 Claude：做事途中由 PostToolUse 插進去，閒著由等待者叫醒，Stop 時交回答。"""

    def stop(self, session, text, prompt="p1", core_down=0):
        payload = {"session_id": session, "hook_event_name": "Stop", "last_assistant_message": text, "prompt_id": prompt}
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


class CodexTest(DmBase):
    def deliver(self, status="idle", result=None):
        sent = []

        def adapter(kind, sock, request):
            if request["method"] == "thread/state":
                return {"threadRuntimeStatus": {"type": status}}, None
            sent.append(request)
            return result or ({"turn": {"id": "t-new"}} if request["method"] == "turn/start" else {"turnId": "t-old"}), None
        with mock.patch.object(dispatch, "locate", return_value=("cli", "/sock", "測試帳號")), \
                mock.patch.object(dispatch, "adapter", adapter), mock.patch.object(dispatch.time, "sleep"), \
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
            dispatch.codex_dm_answers(self.core.overview()["agents"])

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

    def test_interrupted_turn_says_so(self):
        room = self.dm("s-cx")
        self.core.post(USER, room, "一")
        self.deliver(result={"turn": {"id": "t1"}})
        self.rollout((time.time(), {"type": "turn_aborted", "turn_id": "t1", "reason": "interrupted"}))
        self.assertIn("中斷", self.said(room)[-1][1])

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

    def finish(self, events, text):
        w = dispatch.HeadlessClaudeWorker("s-claude")
        proc = mock.Mock(returncode=0, pid=1)
        proc.communicate.return_value = (json.dumps({"type": "result", "result": text}), "")
        with tempfile.TemporaryDirectory() as d, mock.patch.object(dispatch, "CLAUDE_MEMBERS", d), \
                mock.patch.object(dispatch, "claude_member", return_value={"home": d, "cwd": d, "mode": "auto", "account": "a", "started": True}), \
                mock.patch.object(dispatch, "prepare_resume"), mock.patch.object(dispatch, "claude_transcript_path", return_value=None), \
                mock.patch.object(dispatch.subprocess, "Popen", return_value=proc):
            w.turn(*events)
        return proc.communicate.call_args.kwargs["input"]

    def next(self):
        return dispatch.batch_of(self.core.listen("s-claude", wait=0, triggers_only=True, consume=False))

    def test_private_turn_answers_in_the_channel_only(self):
        room = self.dm("s-claude")
        self.core.post(USER, room, "你好")
        self.assertIn("使用者私訊", self.finish(self.next(), "嗨"))
        self.assertEqual(self.said(room)[-1], ("s-claude", "嗨"))
        self.assertNotIn("嗨", json.dumps(self.core.events[self.room], ensure_ascii=False))

    def test_private_message_during_a_room_turn_is_not_leaked_into_the_room(self):
        room = self.dm("s-claude")
        self.core.post("s-cx", self.room, "@主持 房間的事")
        batch = self.next()
        self.core.ack("s-claude", room, self.core.post(USER, room, "私下問")["seq"])     # 做到一半由 PostToolUse 送進去
        self.finish(batch, "私下的回答")
        self.assertEqual(self.said(room)[-1], ("s-claude", "私下的回答"))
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
