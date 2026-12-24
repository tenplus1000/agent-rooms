"""公告只跟著既有喚醒走。用暫存核心跑真的 HTTP、命令列、hook 和轉送。"""
import copy
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from tests.test_delivery import LiveServer
from rooms import cli, dispatch
from rooms.core import Core, RoomError, USER


class Notices(LiveServer):
    def setUp(self):
        super().setUp()
        for kind in ("resident", "maintainer"):
            self.core.register(kind, "claude", "name-" + kind)
            self.core.set_global(USER, kind, kind)
        now = mock.patch("rooms.core._notice_now", return_value="2026-12-24T00:00:00+00:00")
        self.now = now.start()
        self.addCleanup(now.stop)

    def command(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["notice", *args])
        return out.getvalue()

    def context(self, session):
        return self.run_hook(session, "UserPromptSubmit") or ""

    def test_cli_utc_persistence_multiple_notices_and_existing_notification_history(self):
        self.core.state["notices"] = {"key-expired": 100}
        one = json.loads(self.command("add", "先用\nclaude", "--until", "2026-12-25 16:00", "--user"))
        self.assertEqual((one["id"], one["text"], one["audience"], one["creator"]), ("N1", "先用 claude", "hosts", USER))
        self.assertEqual(one["start"], "2026-12-24T00:00:00+00:00")
        self.assertEqual(one["until"], "2026-12-25T08:00:00+00:00")
        two = json.loads(self.command("add", "第二則", "--until", "2026-12-25 17:00", "--session", "resident"))
        again = Core(self._tmp.name)
        self.assertEqual(again.state["notices"], {"key-expired": 100})
        self.assertEqual(again.notices(USER), [one, two])
        self.assertEqual(self.context("s-claude").count("全域公告："), 2)
        self.assertIn("2026-12-25 16:00", self.command("list", "--user"))
        self.assertEqual(json.loads(self.command("rm", "N1", "--session", "maintainer")), one)
        self.assertEqual(Core(self._tmp.name).notices(USER), [two])
        self.assertNotIn("先用 claude", self.context("s-claude"))

    def test_half_open_interval_and_roles(self):
        self.command("add", "先用 claude", "--start", "2026-12-24 09:00", "--until", "2026-12-25 16:00", "--user")
        line = "全域公告：先用 claude（到 12-25 16:00）"
        for when, active in (("24T00:59:59", False), ("24T01:00:00", True), ("25T07:59:59", True), ("25T08:00:00", False)):
            self.now.return_value = "2026-12-" + when + "+00:00"
            for session in ("resident", "maintainer", "s-claude", "s-cx"):
                with self.subTest(when=when, session=session):
                    self.assertEqual(self.context(session).count(line), int(active and session != "s-cx"))
        self.assertEqual(self.core.notices("s-claude"), [])
        self.assertEqual(len(self.core.notices(USER)), 1)

    def test_host_in_another_room_and_dispatch(self):
        self.core.notice_add("maintainer", "這週額度", "2026-12-25 16:00")
        room = self.core.create_room(USER, "別間")["room_id"]
        self.core.move("s-claude", "s-claude", None)
        self.assertIn("這週額度", self.context("s-claude"))
        self.core.move(USER, "s-claude", room)
        self.assertIn("這週額度", self.context("s-claude"))
        for render in (dispatch.render, dispatch.render_claude):
            for sid in ("s-claude", "s-cx", "resident", "maintainer"):
                prompt = render(self.core.room(USER, room), sid, [])
                self.assertEqual(prompt.count("這週額度"), int(sid != "s-cx"))
        self.core.set_owner(USER, self.room, "s-cx")
        self.assertNotIn("這週額度", self.context("s-claude"))
        self.assertIn("這週額度", self.context("s-cx"))

    def test_private_turn_carries_only_the_hosts_announcement(self):
        self.core.notice_add(USER, "限時公告", "2026-12-25 16:00")
        for sid in ("s-claude", "s-cx"):
            dm = self.core.open_dm(USER, sid)["room_id"]
            self.core.post(USER, dm, "請回覆")
            events = self.core.listen(sid, wait=0, dm_alone=True)["events"]
            for render in (dispatch.render, dispatch.render_claude):
                prompt = render(self.core.room(USER, dm), sid, events)
                self.assertIn("請回覆", prompt)
                self.assertEqual(prompt.count("限時公告"), int(sid == "s-claude"))

    def test_never_posts_or_wakes_even_with_mentions(self):
        c = self.core
        before = copy.deepcopy(c.events)
        with mock.patch.object(c.cond, "notify_all") as wake, mock.patch.object(c, "_emit") as emit:
            n = c.notice_add(USER, "@主持 @工人", "2026-12-25 16:00")
            for sid in c.state["agents"]:
                self.assertEqual(c.listen(sid, wait=0, triggers_only=True, heartbeat=False)["events"], [])
            c.notice_remove(USER, n["id"])
            emit.assert_not_called()
            wake.assert_not_called()
        self.assertEqual(before, c.events)
        c.notice_add(USER, "限定期間", "2026-12-25 16:00")
        self.assertIsNone(self.run_hook("s-claude", "PostToolUse"))
        c.post("s-cx", self.room, "@主持 正常叫醒")
        out = io.StringIO()
        with redirect_stderr(out), self.assertRaises(SystemExit) as done:
            cli.rewake("s-claude")
        self.assertEqual(done.exception.code, 2)
        self.assertIn("正常叫醒", out.getvalue())
        self.assertEqual(out.getvalue().count("限定期間"), 1)

    def test_management_and_validation(self):
        until = "2026-12-25 16:00"
        n = self.core.notice_add(USER, "一般成員看不到", until)
        for sid in ("s-cx", "s-claude", ""):
            for method, args in ((self.core.notice_add, ("文字", until)), (self.core.notice_remove, (n["id"],))):
                with self.assertRaises(RoomError) as exc:
                    method(sid, *args)
                self.assertEqual(exc.exception.status, 403)
        self.assertEqual(self.command("list", "--session", "s-cx"), "")
        self.assertNotIn("announcements", self.core.overview("s-cx"))
        for text, end, start in ((" ", until, None), ("長" * 501, until, None), ("x", "2026-02-30 01:00", None),
                                 ("x", "2026-12-24 08:00", None), ("x", until, until), ("x", until, "明天")):
            with self.assertRaises(RoomError) as exc:
                self.core.notice_add(USER, text, end, start)
            self.assertEqual(exc.exception.status, 400)
