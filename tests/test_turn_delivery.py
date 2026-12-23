"""12-22 修的五個舊 bug：
1. 做事途中插話（G3）＋按成員的「等這一輪做完再收」
2. data/turns 的 agent 行落後一輪（G5）
3. 換帳號時設定裡的舊 RC 連線清不乾淨（發現 5、6）
4. 5.6 的標記不會消（發現 7）
5. 選另一個帳號開視窗時，權限模式照原帳號（發現 8）
"""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from rooms import claude_records as cr, cli, dispatch, local
from rooms.core import RoomError, USER
from tests.test_delivery import LiveServer


# ── 1. 插話 ──────────────────────────────────────────────

class WaiterLeavesBusyTurnToPostToolUseTest(unittest.TestCase):
    """Stop／SessionStart 的等待者在下一輪做事時還在跑：視窗正在跑一輪時不收訊息（收了 Claude Code 會排到這一輪結束才送，
    PostToolUse 也拿不到），閒下來才叫醒。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "acct"
        (self.home / "sessions").mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)

    def status(self, value, session="s1"):
        (self.home / "sessions" / "123.json").write_text(json.dumps({"pid": 123, "sessionId": session, "status": value}))

    def test_busy_window_is_left_alone_until_it_goes_idle(self):
        calls, seen_at_sleep = [], []
        self.status("busy")

        def fake_call(method, path, **kw):
            calls.append((method, path))
            return {"room_id": "R1", "events": [{"room_id": "R1", "seq": 3, "type": "post", "from": "x", "from_name": "x", "text": "hi",
                                                 "wake": ["s1"]}]}

        def sleep(_):
            seen_at_sleep.append(list(calls))
            self.status("idle")                    # 那一輪做完了

        with tempfile.TemporaryDirectory() as d, mock.patch("tempfile.gettempdir", return_value=d), \
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home)}), \
                mock.patch.object(cli, "call", side_effect=fake_call), mock.patch.object(cli, "_quick", return_value=[]), \
                mock.patch.object(cli, "claude_parent", return_value=(123, "1")), \
                mock.patch.object(cli, "proc_alive", return_value=True), \
                mock.patch.object(cli.time, "sleep", side_effect=sleep), mock.patch("signal.signal"), \
                mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                cli.rewake("s1")
        self.assertTrue(seen_at_sleep, "視窗正在跑一輪時應該先等，不是馬上收")
        self.assertNotIn(("POST", "/api/ack"), seen_at_sleep[0])            # 跑著的時候沒收：留給 PostToolUse
        self.assertEqual(cm.exception.code, 2)                              # 閒下來才叫醒
        self.assertIn(("POST", "/api/ack"), calls)

    def test_window_busy_reads_the_status_of_that_window(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home)}):
            self.status("busy")
            self.assertTrue(cli.window_busy(123, "s1"))
            self.status("idle")
            self.assertFalse(cli.window_busy(123, "s1"))
            self.status("busy", session="other")                           # 那個 pid 已經不是這段對話
            self.assertFalse(cli.window_busy(123, "s1"))
            self.assertFalse(cli.window_busy(999, "s1"))                   # 讀不到：照舊叫醒，不壓著訊息


class WaitTurnSettingTest(LiveServer):
    """按成員的「等這一輪做完再收」：存在核心的成員資料，畫面、CLI、hook、轉送程式都看這一個。"""

    def test_only_user_maintainer_or_self_can_switch_it(self):
        self.core.set_wait_turn(USER, "s-cx", True)
        self.core.set_wait_turn("s-cx", "s-cx", False)
        with self.assertRaises(RoomError):
            self.core.set_wait_turn("s-claude", "s-cx", True)

    def test_setting_shows_in_listen_overview_and_room(self):
        self.assertFalse(self.core.listen("s-cx", wait=0, consume=False)["wait_turn"])
        self.core.set_wait_turn(USER, "s-cx", True)
        self.assertTrue(self.core.listen("s-cx", wait=0, consume=False)["wait_turn"])
        self.assertTrue(next(a for a in self.core.overview()["agents"] if a["session"] == "s-cx")["wait_turn"])
        members = self.core._room_view(self.room)["members"]
        self.assertTrue(next(m for m in members if m["session"] == "s-cx")["wait_turn"])

    def test_cli_command(self):
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["wait-turn", "on", "--target", "工人", "--session", USER])
        self.assertTrue(self.core.state["agents"]["s-cx"].get("wait_turn"))
        with redirect_stdout(out):
            cli.main(["wait-turn", "off", "--session", "s-cx"])
        self.assertFalse(self.core.state["agents"]["s-cx"].get("wait_turn"))

    def test_post_tool_use_holds_back_when_set(self):
        self.core.post("s-cx", self.room, "@主持 進度？")
        self.assertIn("進度", self.run_hook("s-claude", "PostToolUse") or "")     # 預設：做事途中就送進去
        self.core.post("s-cx", self.room, "@主持 第二則")
        self.core.set_wait_turn(USER, "s-claude", True)
        self.assertIsNone(self.run_hook("s-claude", "PostToolUse"))              # 設了：途中不插
        self.assertIn("第二則", self.run_hook("s-claude", "UserPromptSubmit"))   # 沒被收走：下一輪照樣拿到


class CodexWaitTurnTest(LiveServer):
    """Codex：設了就不送 turn/steer，等那一輪跑完用 turn/start 送；兩個既有例外照舊。"""

    def deliver(self, status, user_active=0, blocked=False):
        sent = []

        def adapter(kind, sock, request):
            if request["method"] == "thread/state":
                return {"threadRuntimeStatus": {"type": status}}, None
            sent.append(request)
            return {"turn": {"id": "t1"}}, None
        got = self.core.listen("s-cx", wait=0, triggers_only=True, consume=False)
        with mock.patch.object(dispatch, "locate", return_value=("cli", "/sock", "測試帳號")), \
                mock.patch.object(dispatch, "adapter", adapter), mock.patch.object(dispatch.time, "sleep"), mock.patch.object(dispatch.Worker, "hold"), \
                mock.patch.object(dispatch, "window_open", return_value=False), \
                mock.patch.object(dispatch, "user_active", return_value=user_active), \
                mock.patch.object(dispatch, "edit_blocked", return_value=blocked), \
                mock.patch.object(dispatch, "codex_member", return_value={}):
            w = dispatch.Worker("s-cx")
            w.wait_turn = bool(got.get("wait_turn"))
            w.deliver(got["room_id"], got["events"])
        return sent

    def test_default_steers_into_a_running_turn(self):
        self.core.post("s-claude", self.room, "@工人 順便看一下")
        self.assertEqual(self.deliver("active")[0]["method"], "turn/steer")

    def test_wait_turn_holds_until_idle(self):
        self.core.set_wait_turn(USER, "s-cx", True)
        self.core.post("s-claude", self.room, "@工人 順便看一下")
        self.assertEqual(self.deliver("active"), [])
        self.assertEqual(self.core.deliveries()[-1]["action"], "delayed")
        self.assertEqual(self.deliver("idle")[0]["method"], "turn/start")

    def test_existing_exceptions_apply_with_or_without_the_setting(self):
        self.core.post("s-claude", self.room, "@工人 順便看一下")
        self.assertEqual(self.deliver("active", user_active=120), [])        # 使用者剛打過字的那一輪不插
        self.assertEqual(self.deliver("active", blocked=True), [])           # 不准改檔的職位不插
        self.core.set_wait_turn(USER, "s-cx", True)
        self.assertEqual(self.deliver("active", user_active=120), [])


class WorkerReadsSettingFromListenTest(unittest.TestCase):
    def test_run_loop_takes_wait_turn_from_listen(self):
        w = dispatch.Worker("s-x")
        got = {"room_id": "R1", "events": [{"seq": 1}], "wait_turn": True}

        def deliver(room_id, events):
            w.stop = True
        with mock.patch.object(dispatch, "call", return_value=got), mock.patch.object(w, "check_user"), \
                mock.patch.object(w, "deliver", side_effect=deliver):
            w.run()
        self.assertTrue(w.wait_turn)


class ClaudeUserTurnTest(LiveServer):
    """Claude 也跟 Codex 一樣，使用者三分鐘內在那個對話打過字，那一輪不插話，等它做完再送。"""

    def setUp(self):
        super().setUp()
        self._woke = tempfile.TemporaryDirectory()
        self.addCleanup(self._woke.cleanup)
        p = mock.patch.object(cli, "woke_path", lambda s: os.path.join(self._woke.name, s))
        p.start()
        self.addCleanup(p.stop)

    def post_tool(self, seen, env=None):
        with mock.patch.object(dispatch, "last_seen", return_value=seen), mock.patch.dict(os.environ, env or {}):
            return self.run_hook("s-claude", "PostToolUse")

    def test_user_typed_recently_holds_the_message_for_after_the_turn(self):
        import time
        self.core.post("s-cx", self.room, "@主持 進度？")
        self.assertIsNone(self.post_tool(time.time() - 60))                # 使用者一分鐘前打過字：不插
        self.assertIn("進度", self.post_tool(time.time() - 400) or "")     # 超過三分鐘：照常插話

    def test_room_woken_turn_is_not_the_user(self):
        import time
        self.core.post("s-cx", self.room, "@主持 進度？")
        cli.mark_woke("s-claude")                                         # 房間剛叫醒它：那一輪的 last_seen 是房間送的
        self.assertIn("進度", self.post_tool(time.time() - 2) or "")

    def test_background_run_is_not_affected(self):
        import time
        self.core.post("s-cx", self.room, "@主持 進度？")
        self.assertIn("進度", self.post_tool(time.time() - 10, {"ROOMS_DISPATCHED": "1"}) or "")

    def test_waiter_marks_the_wake(self):
        calls = []
        def fake_call(method, path, **kw):
            calls.append(path)
            return {"room_id": "R1", "events": [{"room_id": "R1", "seq": 3, "type": "post", "from": "x", "from_name": "x",
                                                 "text": "hi", "wake": ["s1"]}]}
        with tempfile.TemporaryDirectory() as d, mock.patch("tempfile.gettempdir", return_value=d), \
                mock.patch.object(cli, "call", side_effect=fake_call), mock.patch.object(cli, "_quick", return_value=[]), \
                mock.patch.object(cli, "claude_parent", return_value=None), mock.patch("signal.signal"), \
                mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            cli.rewake("s1")
        self.assertTrue(os.path.exists(os.path.join(self._woke.name, "s1")))


# ── 2. 原話落後一輪 ──────────────────────────────────────

class RecordTurnUsesStopPayloadTest(unittest.TestCase):
    def test_stop_payload_answer_wins_over_the_transcript_tail(self):
        d = tempfile.mkdtemp()
        tr = os.path.join(d, "t.jsonl")
        with open(tr, "w", encoding="utf-8") as fh:        # Stop 觸發時檔尾還是上一輪的回答
            fh.write(json.dumps({"type": "assistant", "message": {"role": "assistant",
                                                                  "content": [{"type": "text", "text": "上一輪"}]}}) + "\n")
        with mock.patch.dict(os.environ, {"ROOMS_DATA_DIR": d, "ROOMS_RECORD_TURNS": "1"}):
            cli.record_turn({"transcript_path": tr, "last_assistant_message": "這一輪"}, "Stop", "s-1")
            cli.record_turn({"transcript_path": tr}, "Stop", "s-1")                    # 舊版沒有這欄：照舊讀檔
            cli.record_turn({"transcript_path": tr, "last_assistant_message": ""}, "Stop", "s-1")
        folder = os.path.join(d, "turns")
        rows = [json.loads(l) for f in os.listdir(folder) for l in open(os.path.join(folder, f), encoding="utf-8")]
        self.assertEqual([r["text"] for r in rows], ["這一輪", "上一輪", "上一輪"])


# ── 3. 舊 RC 連線清不乾淨 ────────────────────────────────

class ForgetLinksTest(unittest.TestCase):
    SID = "cccccccc-0000-4000-8000-000000000001"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / ".claude"
        self.home.mkdir()

    def write(self, path, links, held=()):
        path.write_text(json.dumps({"oauthAccount": {"accountUuid": "a"}, "remoteControlChosenLinks": links,
                                    "replBridgePlaceholders": {h: {"pid": 1} for h in held}, "keep": 1}))

    def read(self, path):
        return json.loads(path.read_text())

    def test_new_format_link_with_session_id_is_removed(self):
        conf = self.home / ".claude.json"
        self.write(conf, [f"cse_1 {self.SID}", f"cse_2 {self.SID}", "cse_9 other-session", "cse_old"], held=["cse_2", "cse_9"])
        cr.forget_links(["cse_1"], str(self.home), log=lambda *a: None, name=self.SID + ".jsonl")
        data = self.read(conf)
        # cse_1 比 bridge id；cse_2 的 bridge 行換帳號時已拿掉過，靠後面的 session id 認得
        self.assertEqual(data["remoteControlChosenLinks"], ["cse_9 other-session", "cse_old"])
        self.assertEqual(list(data["replBridgePlaceholders"]), ["cse_9"])
        self.assertEqual(data["keep"], 1)

    def test_every_config_file_is_checked(self):
        first, second = self.home / ".claude.json", self.root / ".claude.json"
        self.write(first, ["cse_other"])                              # 主帳號第一個設定檔沒記著這段對話
        self.write(second, ["cse_1", f"cse_2 {self.SID}"], held=["cse_1"])
        cr.forget_links(["cse_1"], str(self.home), log=lambda *a: None, name=self.SID + ".jsonl")
        self.assertEqual(self.read(first)["remoteControlChosenLinks"], ["cse_other"])
        self.assertEqual(self.read(second)["remoteControlChosenLinks"], [])
        self.assertEqual(self.read(second)["replBridgePlaceholders"], {})


# ── 4. 5.6 標記每一輪照實際的模型：在 tests/test_claude_member.py（ClaudeMemberTest 的 test_56_*_per_turn）


# ── 5. 選另一個帳號開視窗：權限模式照那個帳號 ─────────────────

class WindowModeFollowsChosenAccountTest(unittest.TestCase):
    def test_mode_comes_from_the_account_that_opens_it(self):
        with tempfile.TemporaryDirectory() as d:
            one, two = Path(d) / "one", Path(d) / "two"
            for home, mode in ((one, "bypassPermissions"), (two, "acceptEdits")):
                home.mkdir()
                (home / "settings.json").write_text(json.dumps({"permissions": {"defaultMode": mode}}))
            rows = [{"name": "one", "home": str(one)}, {"name": "two", "home": str(two)}]
            found = ("/t.jsonl", "/work", "bypassPermissions", str(one), "auto")
            with mock.patch.object(dispatch, "window_accounts", return_value=rows), \
                    mock.patch.object(dispatch, "claude_transcript", return_value=found), \
                    mock.patch.object(dispatch, "claude_running", return_value=False), \
                    mock.patch.object(dispatch, "window_alive", return_value=False), \
                    mock.patch.object(dispatch, "open_claude", return_value=None) as opened:
                local.open_window("s1", "two")
                local.open_window("s1")
                (two / "settings.json").write_text("{}")                     # 那個帳號沒設：照紀錄裡的
                local.open_window("s1", "two")
            self.assertEqual([c.args[3] for c in opened.call_args_list], ["acceptEdits", "bypassPermissions", "auto"])

    def test_transcript_gives_the_recorded_mode_too(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d) / "h"
            (home / "projects" / "-w").mkdir(parents=True)
            (home / "settings.json").write_text(json.dumps({"permissions": {"defaultMode": "bypassPermissions"}}))
            rows = [{"type": "user", "cwd": "/w"}, {"type": "permission-mode", "permissionMode": "auto"}]
            (home / "projects" / "-w" / "s-5.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
            with mock.patch.object(dispatch, "claude_homes", return_value=[str(home)]), \
                    mock.patch.object(dispatch, "claude_home_for", return_value=None):
                got = dispatch.claude_transcript("s-5")
            self.assertEqual(got[2:], ("bypassPermissions", str(home), "auto"))


if __name__ == "__main__":
    unittest.main()
