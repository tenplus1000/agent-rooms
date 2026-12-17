import json
import time
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from rooms import dispatch


class ClaudeMemberTest(unittest.TestCase):
    """房間開的 Claude 成員：每一批跑一次 claude -p，第一次開對話、之後接著同一個對話，帶上帳號、模型、推理強度。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.work = tmp / "work"; self.work.mkdir()
        self.record = tmp / "calls.jsonl"
        fake = tmp / "claude"
        fake.write_text(f"""#!/usr/bin/env python3
import json, os, select, sys
if os.environ.get("FAKE_STDIN_WAIT") and not select.select([sys.stdin], [], [], float(os.environ["FAKE_STDIN_WAIT"]))[0]:
    print("Error: Input must be provided"); sys.exit(1)       # 真的 claude：3 秒沒收到 stdin 就放棄
with open({str(self.record)!r}, "a") as fh:
    fh.write(json.dumps({{"args": sys.argv[1:], "stdin": sys.stdin.read(), "cwd": os.getcwd(), "home": os.environ.get("CLAUDE_CONFIG_DIR"),
                         "dispatched": os.environ.get("ROOMS_DISPATCHED")}}) + "\\n")
if "--session-id" in sys.argv:                       # 真的 claude 一開始就建好對話紀錄
    sid = sys.argv[sys.argv.index("--session-id") + 1]
    d = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "-w"); os.makedirs(d, exist_ok=True)
    open(os.path.join(d, sid + ".jsonl"), "w").close()
fail = os.environ.get("FAKE_FAIL")
print("一行警告", file=sys.stderr)
msg = "You've hit your session limit · resets 4:50am (Europe/Berlin)" if fail == "limit" else "壞了" if fail else "好"
print(json.dumps({{"is_error": bool(fail), "result": msg, "duration_ms": 10}}))
sys.exit(1 if fail else 0)
""")
        fake.chmod(0o755)
        self.saved = (dispatch.CLAUDE_BIN, dispatch.CLAUDE_MEMBERS, dispatch.CLAUDE_NAMES, dispatch.call, dispatch.render_claude)
        dispatch.CLAUDE_BIN, dispatch.CLAUDE_MEMBERS = str(fake), str(tmp / "members")
        dispatch.CLAUDE_NAMES = {"c2": str(tmp / "acct2")}
        self.posts = []
        dispatch.call = lambda method, path, **kw: self.posts.append((path, kw)) or {}
        dispatch.render_claude = lambda room, session, events: "房間的新訊息"

    def tearDown(self):
        (dispatch.CLAUDE_BIN, dispatch.CLAUDE_MEMBERS, dispatch.CLAUDE_NAMES, dispatch.call, dispatch.render_claude) = self.saved
        os.environ.pop("FAKE_FAIL", None)
        self._tmp.cleanup()

    def calls(self):
        return [json.loads(l) for l in self.record.read_text().splitlines()]

    def test_slow_core_does_not_starve_the_member_of_its_stdin(self):
        """啟動後要呼叫核心幾次；機器忙的時候不能讓 claude 等不到訊息就放棄。"""
        session, _ = dispatch.spawn_claude(str(self.work), "c2")
        dispatch.render_claude = lambda room, session, events: "別餓著"
        real = dispatch.call

        def slow(*args, **kwargs):
            if args[:2] == ("POST", "/api/ack"):
                time.sleep(1.5)
            return real(*args, **kwargs)

        with mock.patch.object(dispatch, "call", slow), mock.patch.dict(os.environ, {"FAKE_STDIN_WAIT": "0.8"}):
            dispatch.HeadlessClaudeWorker(session).turn("R1", [{"seq": 3}])
        self.assertTrue(self.record.exists())
        self.assertIn("別餓著", json.loads(self.record.read_text().splitlines()[-1])["stdin"])

    def test_first_turn_opens_then_resumes_with_account_model_effort(self):
        session, home = dispatch.spawn_claude(str(self.work), "c2", "sonnet", "high")
        self.assertEqual(home, dispatch.CLAUDE_NAMES["c2"])
        worker = dispatch.HeadlessClaudeWorker(session)
        worker.turn("R1", [{"seq": 3}])
        worker.turn("R1", [{"seq": 5}])
        first, second = self.calls()
        self.assertIn("--session-id", first["args"]); self.assertNotIn("--resume", first["args"])
        self.assertIn("--resume", second["args"]); self.assertNotIn("--session-id", second["args"])
        for c in (first, second):
            a = c["args"]
            self.assertEqual(a[a.index("--model") + 1], "sonnet")
            self.assertEqual(a[a.index("--effort") + 1], "high")
            self.assertEqual(a[a.index("--permission-mode") + 1], "auto")
            self.assertTrue(a[a.index("--allowedTools") + 1].endswith("bin/room:*)"))
            self.assertEqual((c["cwd"], c["home"], c["dispatched"]), (str(self.work), home, "1"))
            self.assertEqual(c["stdin"], "房間的新訊息")                         # 訊息走 stdin，不放在參數裡
            self.assertNotIn("房間的新訊息", a)
        acks = [kw["seq"] for path, kw in self.posts if path == "/api/ack"]
        self.assertEqual(acks, [3, 5])                                        # 跑完才推進

    def test_first_wake_with_a_huge_room_history_still_starts(self):
        # 第一次叫醒帶整段房間歷史：放在參數裡會 Argument list too long，成員根本起不來
        session, _ = dispatch.spawn_claude(str(self.work), "c2")
        dispatch.render_claude = lambda room, session, events: "很長的歷史\n" * 400_000      # 約 6MB
        dispatch.HeadlessClaudeWorker(session).turn("R1", [{"seq": 200}])
        self.assertEqual(len(self.calls()[0]["stdin"]), len("很長的歷史\n") * 400_000)
        self.assertEqual([kw["seq"] for p, kw in self.posts if p == "/api/ack"], [200])

    def test_waiting_to_open_a_window_holds_the_next_turn(self):
        session, _ = dispatch.spawn_claude(str(self.work), "c2")
        os.makedirs(os.path.dirname(dispatch.open_after_path(session)), exist_ok=True)
        open(dispatch.open_after_path(session), "w").close()
        worker = dispatch.HeadlessClaudeWorker(session)
        got = {"events": [{"seq": 7, "wake": [session]}], "room_id": "R1"}
        dispatch.call = lambda method, path, **kw: got
        def sleep(_):
            worker.stop = True                       # 只跑一圈
        with mock.patch.object(dispatch, "claude_running", return_value=False), \
                mock.patch.object(dispatch, "quota_until", return_value=0), \
                mock.patch.object(dispatch.time, "sleep", side_effect=sleep), \
                mock.patch.object(worker, "turn", side_effect=lambda *a: setattr(worker, "stop", True)) as turn:
            worker.run()
        turn.assert_not_called()                     # 使用者要接手：不在背景另開一輪

    def _relay_call(self, said_in_room):
        def call(method, path, **kw):
            self.posts.append((path, kw))
            if path.endswith("/history"):
                return [{"seq": 9, "type": "post", "from": "me"}] if said_in_room else []
            if path == "/api/overview":
                return {"agents": [{"session": "boss", "name": "升級"}]}
            return {}
        return call

    def test_silent_turn_gets_its_last_output_posted(self):
        dispatch.call = self._relay_call(False)
        worker = dispatch.HeadlessClaudeWorker("me")
        worker.relay_if_silent("R1", [{"seq": 7, "from": "boss", "wake": ["me"]}], "兩處都改完了，測試還在跑")
        posted = [kw for p, kw in self.posts if p == "/api/rooms/R1/post"]
        self.assertEqual(len(posted), 1)
        self.assertTrue(posted[0]["text"].startswith("@升級 "))         # 叫醒找它的人
        self.assertIn("由房間代貼", posted[0]["text"])
        self.assertIn("兩處都改完了", posted[0]["text"])
        self.assertEqual(posted[0]["as"], "me")                        # 以它的身分貼

    def test_refused_relay_goes_back_to_the_member_once(self):
        """代貼被房間拒收（例如判官擋下）：補一輪把原因交給它自己改寫；補的那輪又被拒就只亮燈，不再補。"""
        base = self._relay_call(False)
        def call(method, path, **kw):
            if path == "/api/rooms/R1/post":
                self.posts.append((path, kw))
                raise dispatch.Refused("判官擋下的理由")
            return base(method, path, **kw)
        dispatch.call = call
        worker = dispatch.HeadlessClaudeWorker("me")
        events = [{"seq": 7, "from": "boss", "wake": ["me"]}]
        with mock.patch.object(worker, "turn") as turn, mock.patch.object(worker, "note") as note:
            worker.relay_if_silent("R1", events, "有一句權利提醒的輸出")
            turn.assert_called_once()
            prompt = turn.call_args.kwargs["prompt"]
            self.assertIn("判官擋下的理由", prompt)
            self.assertIn("升級", prompt)                                  # 告訴它要回給誰
            worker.relay_if_silent("R1", events, "還是一樣", retry=False)   # 補的那一輪
            turn.assert_called_once()                                      # 不再補
            self.assertTrue(any(c.kwargs.get("light") for c in note.call_args_list))

    def test_unreachable_room_is_only_logged(self):
        base = self._relay_call(False)
        def call(method, path, **kw):
            if path == "/api/rooms/R1/post":
                raise RuntimeError("連不上")
            return base(method, path, **kw)
        dispatch.call = call
        worker = dispatch.HeadlessClaudeWorker("me")
        with mock.patch.object(worker, "turn") as turn:
            worker.relay_if_silent("R1", [{"seq": 7, "from": "boss", "wake": ["me"]}], "做完了")
        turn.assert_not_called()

    def test_turn_that_spoke_in_the_room_is_left_alone(self):
        dispatch.call = self._relay_call(True)
        dispatch.HeadlessClaudeWorker("me").relay_if_silent("R1", [{"seq": 7, "from": "boss", "wake": ["me"]}], "做完了")
        self.assertNotIn("/api/rooms/R1/post", [p for p, kw in self.posts])

    def test_member_that_cannot_start_keeps_the_batch(self):
        session, _ = dispatch.spawn_claude(str(self.work), "c2")
        dispatch.CLAUDE_BIN = "/nonexistent/claude"
        with self.assertRaises(OSError):
            dispatch.HeadlessClaudeWorker(session).turn("R1", [{"seq": 7}])
        self.assertNotIn("/api/ack", [p for p, kw in self.posts])               # 起不來：游標不動，下一圈重送

    def test_failed_turn_lights_up_and_next_turn_resumes(self):
        session, _ = dispatch.spawn_claude(str(self.work), "c2")
        os.environ["FAKE_FAIL"] = "1"
        dispatch.HeadlessClaudeWorker(session).turn("R1", [{"seq": 2, "from": "u", "wake": [session]}])
        self.assertTrue(any(p == "/api/delivery" and kw["action"] == "failed_after" for p, kw in self.posts))
        self.assertTrue(dispatch.claude_member(session)["started"])     # 失敗了對話也已經建好：下一輪用 --resume
        self.assertEqual([kw["seq"] for p, kw in self.posts if p == "/api/ack"], [2])   # 不是額度問題：照樣推進、不重送

    def test_quota_holds_the_batch_and_later_resumes_same_session(self):
        session, home = dispatch.spawn_claude(str(self.work), "c2")
        os.environ["FAKE_FAIL"] = "limit"
        dispatch.HeadlessClaudeWorker(session).turn("R1", [{"seq": 4, "from": "u", "wake": [session]}])
        self.assertEqual([kw["seq"] for p, kw in self.posts if p == "/api/rewind"], [3])   # 倒回這一批之前，重置後補送
        self.assertTrue(any(p == "/api/delivery" and kw["action"] == "quota_wait" for p, kw in self.posts))
        self.assertGreater(dispatch.quota_until("c2"), 0)
        os.environ.pop("FAKE_FAIL")
        dispatch.HeadlessClaudeWorker(session).turn("R1", [{"seq": 4}])
        self.assertIn("--resume", self.calls()[-1]["args"])                      # 不會再用 --session-id 開新的

    def test_reset_time_is_parsed_in_its_zone(self):
        import datetime
        from zoneinfo import ZoneInfo
        now = datetime.datetime(2026, 10, 26, 0, 20, tzinfo=ZoneInfo("Europe/Berlin")).timestamp()
        got = dispatch.quota_reset("You've hit your session limit · resets 4:50am (Europe/Berlin)", now)
        self.assertEqual(datetime.datetime.fromtimestamp(got, ZoneInfo("Europe/Berlin")).strftime("%d %H:%M"), "26 04:51")
        got = dispatch.quota_reset("resets 4:50am (Europe/Berlin)", now + 6 * 3600)                 # 已經過了：明天
        self.assertEqual(datetime.datetime.fromtimestamp(got, ZoneInfo("Europe/Berlin")).strftime("%d %H:%M"), "27 04:51")

    def test_unknown_account_is_refused(self):
        with self.assertRaises(RuntimeError):
            dispatch.spawn_claude(str(self.work), "nope")
