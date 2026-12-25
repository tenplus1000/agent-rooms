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
    fh.write(json.dumps({{"args": sys.argv[1:], "stdin": json.loads(sys.stdin.readline())["message"]["content"], "cwd": os.getcwd(), "home": os.environ.get("CLAUDE_CONFIG_DIR"),
                         "dispatched": os.environ.get("ROOMS_DISPATCHED")}}) + "\\n")
if "--session-id" in sys.argv:                       # 真的 claude 一開始就建好對話紀錄
    sid = sys.argv[sys.argv.index("--session-id") + 1]
    d = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "-w"); os.makedirs(d, exist_ok=True)
    open(os.path.join(d, sid + ".jsonl"), "w").close()
if os.environ.get("FAKE_SAMPLE"):                     # 真的 claude 存下來的輸出（tests/data/claude-output）
    sys.stdout.write(open(os.environ["FAKE_SAMPLE"], encoding="utf-8").read())
    sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
fail = os.environ.get("FAKE_FAIL")
stream = sys.argv[sys.argv.index("--output-format") + 1] == "stream-json"
print("一行警告", file=sys.stderr)
if stream:                                            # stream-json：一開始一行 init（帶這一輪的模型），被擋換模型有事件
    model = os.environ.get("FAKE_MODEL") or (sys.argv[sys.argv.index("--model") + 1] if "--model" in sys.argv else "claude-sonnet-5-5")
    print(json.dumps({{"type": "system", "subtype": "init", "model": model, "session_id": "s"}}))
    for event in json.loads(os.environ.get("FAKE_REFUSALS") or "[]"):
        print(json.dumps(dict(event, type="system")))
    print(json.dumps({{"type": "assistant", "message": {{"content": []}}}}))
msg = ("You've hit your session limit · resets 4:50am (Europe/Berlin)" if fail == "limit"
       else "API Error: Safeguards flagged this message as potentially violating our Usage Policy." if fail == "safeguard"
       else "壞了" if fail else "好")
out = {{"type": "result", "is_error": bool(fail), "result": msg, "duration_ms": 10}}
if os.environ.get("FAKE_EARLIER"):                    # 2.1.353 起：背景工作又跑一輪時，前面的答案在 earlier_results
    out["earlier_results"] = json.loads(os.environ["FAKE_EARLIER"])
print(json.dumps(out))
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
        for key in ("FAKE_FAIL", "FAKE_MODEL", "FAKE_REFUSALS", "FAKE_SAMPLE", "FAKE_EXIT"):
            os.environ.pop(key, None)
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

    def test_silent_failure_names_the_used_up_quota(self):
        from unittest import mock
        dispatch.quota_until("c2", time.time() + 600)
        self.assertIn("額度用完", dispatch.quota_gone_why("c2"))
        dispatch.quota_until("c2", 0)
        dispatch.CLAUDE_NAMES["c2"] = str(self.work)
        row = {"name": "c2", "kind": "claude", "home": str(self.work)}
        with mock.patch("rooms.quota.accounts", return_value=[row]), \
                mock.patch("rooms.quota.usage", return_value={"five_hours": {"used": 100.0}, "week": {"used": 3.0}}):
            self.assertIn("額度用完", dispatch.quota_gone_why("c2"))
        with mock.patch("rooms.quota.accounts", return_value=[row]), \
                mock.patch("rooms.quota.usage", return_value={"five_hours": {"used": 40.0}, "week": {"used": 3.0}}):
            self.assertEqual(dispatch.quota_gone_why("c2"), "")

    def test_early_reset_is_noticed_from_a_fresh_usage_check(self):
        """使用者手動重置：記著的時間還沒到，但之後查到的用量有剩 → 不再等。記下之前查的那份不算。"""
        from unittest import mock
        dispatch.CLAUDE_NAMES["c2"] = self.work.as_posix() if hasattr(self.work, "as_posix") else str(self.work)
        dispatch.quota_until("c2", time.time() + 3600)
        row = {"name": "c2", "kind": "claude", "home": dispatch.CLAUDE_NAMES["c2"]}
        fresh = {"five_hours": {"used": 3.0}, "week": {"used": 10.0}, "checked": time.time() + 120}
        with mock.patch("rooms.quota.accounts", return_value=[row]), mock.patch("rooms.quota.usage", return_value=fresh):
            self.assertTrue(dispatch.quota_back("c2"))
        old = dict(fresh, checked=time.time() - 300)
        with mock.patch("rooms.quota.accounts", return_value=[row]), mock.patch("rooms.quota.usage", return_value=old):
            self.assertFalse(dispatch.quota_back("c2"))
        full = dict(fresh, five_hours={"used": 100.0})
        with mock.patch("rooms.quota.accounts", return_value=[row]), mock.patch("rooms.quota.usage", return_value=full):
            self.assertFalse(dispatch.quota_back("c2"))
        with mock.patch("rooms.quota.accounts", return_value=[row]), mock.patch("rooms.quota.usage", return_value={"error": "x"}):
            self.assertFalse(dispatch.quota_back("c2"))

    # ---- 被安全過濾擋下

    FALLBACK = json.dumps([{"subtype": "model_refusal_fallback", "original_model": "claude-sonnet-5-5",
                            "fallback_model": "claude-sonnet-5"}])

    def blocked_setup(self, model=None):
        session, _ = dispatch.spawn_claude(str(self.work), "c2", model=model)
        def call(method, path, **kw):
            self.posts.append((path, kw))
            return {"owner": "host-r5"} if path == "/api/rooms/R5" else {}
        dispatch.call = call
        return session, dispatch.HeadlessClaudeWorker(session)

    def told_host(self):
        return [kw for p, kw in self.posts if p == "/api/delivery" and kw["action"] == "safeguard" and kw["notify"] == ["host-r5"]]

    def batch(self, session, seq):
        return [{"seq": seq, "from": "sender", "room_id": "R5", "wake": [session]}]

    def test_only_56_members_turn_off_the_model_switch(self):
        """不是 5.6：照 Claude Code 預設，被擋自動換模型重跑；5.6：帶 switchModelsOnFlag=false 不換。"""
        session, _ = dispatch.spawn_claude(str(self.work), "c2", model="claude-sonnet-5-5")
        dispatch.HeadlessClaudeWorker(session).turn("R1", [{"seq": 1}])
        self.assertNotIn("--settings", self.calls()[-1]["args"])
        for model in ("claude-opus-5-6", "claude-sonnet-5-6[1m]"):
            session, _ = dispatch.spawn_claude(str(self.work), "c2", model=model)
            dispatch.HeadlessClaudeWorker(session).turn("R1", [{"seq": 1}])
            a = self.calls()[-1]["args"]
            self.assertEqual(json.loads(a[a.index("--settings") + 1]), {"switchModelsOnFlag": False})

    def test_alias_member_that_runs_on_56_is_treated_as_56(self):
        """用別名（opus）開的：看這一輪實際跑的模型，跑到 5.6 之後就當 5.6，下一輪起帶 switchModelsOnFlag=false。"""
        session, _ = dispatch.spawn_claude(str(self.work), "c2", model="opus")
        worker = dispatch.HeadlessClaudeWorker(session)
        os.environ["FAKE_MODEL"] = "claude-opus-5-6"
        worker.turn("R1", [{"seq": 1}])
        self.assertNotIn("--settings", self.calls()[-1]["args"])            # 第一輪還不知道
        self.assertTrue(dispatch.claude_member(session)["is_56"])
        # 被擋、自動換模型重跑：實際跑的是換過的模型，但原本那個（original_model）是 5.6，還是 5.6 的成員
        os.environ["FAKE_MODEL"] = "claude-sonnet-5"
        os.environ["FAKE_REFUSALS"] = json.dumps([{"subtype": "model_refusal_fallback", "original_model": "claude-opus-5-6",
                                                   "fallback_model": "claude-sonnet-5"}])
        worker.turn("R1", [{"seq": 2}])
        os.environ.pop("FAKE_REFUSALS")
        os.environ["FAKE_MODEL"] = "claude-opus-5-6"
        worker.turn("R1", [{"seq": 3}])
        self.assertIn("--settings", self.calls()[-1]["args"])

    # 12-22 發現 7：is_56 一旦記上就不會消。改成每一輪照實際跑的模型判斷
    def test_56_back_to_another_model_per_turn(self):
        session, _ = dispatch.spawn_claude(str(self.work), "c2", model="opus")
        worker = dispatch.HeadlessClaudeWorker(session)
        os.environ["FAKE_MODEL"] = "claude-opus-5-6"
        worker.turn("R1", [{"seq": 1}])
        worker.turn("R1", [{"seq": 2}])
        self.assertIn("--settings", self.calls()[-1]["args"])          # 跑到 5.6 之後當 5.6
        os.environ["FAKE_MODEL"] = "claude-haiku-5-5"                   # 別名改指到別的模型、實際跑的不是 5.6
        worker.turn("R1", [{"seq": 3}])
        worker.turn("R1", [{"seq": 4}])
        self.assertNotIn("--settings", self.calls()[-1]["args"])
        self.assertFalse(dispatch.claude_member(session)["is_56"])

    def test_56_model_setting_change_per_turn(self):
        session, _ = dispatch.spawn_claude(str(self.work), "c2", model="sonnet")
        worker = dispatch.HeadlessClaudeWorker(session)
        os.environ["FAKE_MODEL"] = "claude-sonnet-5-6"
        worker.turn("R1", [{"seq": 1}])
        self.assertTrue(dispatch.claude_is_56(dispatch.claude_member(session)))
        member = dispatch.claude_member(session)                         # room model 改成 haiku
        member["model"] = "haiku"
        with open(os.path.join(dispatch.CLAUDE_MEMBERS, session + ".json"), "w", encoding="utf-8") as fh:
            json.dump(member, fh)
        os.environ.pop("FAKE_MODEL")
        worker.turn("R1", [{"seq": 2}])
        self.assertNotIn("--settings", self.calls()[-1]["args"])          # 換模型後第一輪就不帶 5.6 的設定

    def test_56_blocked_rule_follows_actual_model_per_turn(self):
        session, _ = dispatch.spawn_claude(str(self.work), "c2", model="opus")
        member = dispatch.claude_member(session)
        member.update(is_56=True, is_56_model="opus")                    # 上一輪是 5.6
        with open(os.path.join(dispatch.CLAUDE_MEMBERS, session + ".json"), "w", encoding="utf-8") as fh:
            json.dump(member, fh)
        dispatch.call = lambda method, path, **kw: self.posts.append((path, kw)) or (
            {"owner": "host"} if path.startswith("/api/rooms/") else {})
        os.environ["FAKE_MODEL"] = "claude-opus-5-5"                       # 這一輪實際跑 5.5、被擋後自動換模型重跑成功
        os.environ["FAKE_REFUSALS"] = json.dumps([{"subtype": "model_refusal_fallback", "original_model": "claude-opus-5-5",
                                                   "fallback_model": "claude-sonnet-5"}])
        dispatch.HeadlessClaudeWorker(session).turn("R1", [{"seq": 5, "from": "u", "room_id": "R1", "wake": [session]}])
        self.assertFalse([kw for p, kw in self.posts if p == "/api/delivery" and kw["action"] == "safeguard"])   # 不照 5.6 找主持
        self.assertTrue(any(p == "/api/delivery" and kw["action"] == "model_fallback" for p, kw in self.posts))

    def test_56_member_blocked_once_tells_the_host_of_that_room(self):
        """5.6 被擋一次就叫醒那間房的主持（主持去問 使用者 怎麼辦），亮燈、先標下線；不叫醒派工的人。"""
        session, worker = self.blocked_setup("claude-opus-5-6")
        os.environ["FAKE_FAIL"] = "safeguard"
        os.environ["FAKE_REFUSALS"] = json.dumps([{"subtype": "model_refusal_no_fallback", "original_model": "claude-opus-5-6"}])
        worker.turn("R5", self.batch(session, 4))
        worker.turn("R5", self.batch(session, 4))                               # 同一批再擋一次：不再通知
        notes = self.told_host()
        self.assertEqual(len(notes), 1)
        self.assertEqual((notes[0]["rooms"], notes[0]["light"]), (["R5"], True))
        self.assertIn(dispatch.USER_NAME, notes[0]["detail"])
        self.assertTrue(any(p == "/api/off" and kw.get("on") == 1 for p, kw in self.posts))
        self.assertFalse(any(p == "/api/delivery" and kw["action"] in ("failed_after", "safeguard") and kw["notify"] == ["sender"]
                             for p, kw in self.posts))

    def test_alias_member_switched_away_from_56_tells_the_host_at_once(self):
        """用別名開、第一輪就在 5.6 被擋又自動換了模型：也是 5.6，擋一次就找主持；換過的那一輪照常代貼。"""
        session, worker = self.blocked_setup("opus")
        os.environ["FAKE_REFUSALS"] = json.dumps([{"subtype": "model_refusal_fallback", "original_model": "claude-opus-5-6",
                                                   "fallback_model": "claude-opus-5-5"}])
        with mock.patch.object(worker, "relay_if_silent") as relay:
            worker.turn("R5", self.batch(session, 1))
        self.assertEqual(len(self.told_host()), 1)
        self.assertIn("claude-opus-5-5", self.told_host()[0]["detail"])
        self.assertEqual(relay.call_args.args[2], "好")
        self.assertFalse(any(p == "/api/off" for p, kw in self.posts))      # 這一輪有跑完，不標下線

    def test_non_56_member_blocked_once_switches_and_carries_on(self):
        """不是 5.6：被擋、換模型重跑成功，只記一筆，不找主持、不標下線，答案照常代貼。"""
        session, worker = self.blocked_setup()
        os.environ["FAKE_REFUSALS"] = self.FALLBACK
        with mock.patch.object(worker, "relay_if_silent") as relay:
            worker.turn("R5", self.batch(session, 1))
        self.assertEqual(self.told_host(), [])
        self.assertTrue(any(p == "/api/delivery" and kw["action"] == "model_fallback" for p, kw in self.posts))
        self.assertFalse(any(p == "/api/off" for p, kw in self.posts))
        self.assertEqual(relay.call_args.args[2], "好")
        self.assertEqual(dispatch.claude_member(session)["blocked_streak"], 1)

    def test_non_56_member_blocked_two_turns_in_a_row_tells_the_host(self):
        """同一個成員連續兩輪被擋（換了模型重跑也算）才找主持；中間有一輪沒擋就重算。"""
        session, worker = self.blocked_setup()
        os.environ["FAKE_REFUSALS"] = self.FALLBACK
        worker.turn("R5", self.batch(session, 1))
        os.environ.pop("FAKE_REFUSALS")
        worker.turn("R5", self.batch(session, 2))                               # 沒擋：重算
        self.assertEqual(dispatch.claude_member(session)["blocked_streak"], 0)
        os.environ["FAKE_REFUSALS"] = self.FALLBACK
        worker.turn("R5", self.batch(session, 3))
        self.assertEqual(self.told_host(), [])
        dispatch.HeadlessClaudeWorker(session).turn("R5", self.batch(session, 4))   # 轉送程式重啟過也記得
        notes = self.told_host()
        self.assertEqual(len(notes), 1)
        self.assertIn("連續 2 輪", notes[0]["detail"])
        worker.turn("R5", self.batch(session, 5))                               # 第三輪：已經講過了，不再洗版
        self.assertEqual(len(self.told_host()), 1)

    def test_non_56_member_blocked_with_nothing_to_switch_to_keeps_the_old_way(self):
        """不是 5.6、換了還是被擋（或沒有能換的）：照原本的，標下線、告訴找他的人；第一次不找主持。"""
        session, worker = self.blocked_setup()
        os.environ["FAKE_FAIL"] = "safeguard"
        worker.turn("R5", self.batch(session, 1))
        self.assertEqual(self.told_host(), [])
        self.assertTrue(any(p == "/api/off" and kw.get("on") == 1 for p, kw in self.posts))
        self.assertTrue(any(p == "/api/delivery" and kw["action"] == "safeguard" and kw["notify"] == ["sender"]
                            for p, kw in self.posts))
        self.assertFalse(any(p == "/api/delivery" and kw["action"] == "failed_after" for p, kw in self.posts))
        worker.turn("R5", self.batch(session, 2))                               # 主持叫回來又被擋：連續第二輪，找主持
        self.assertEqual(len(self.told_host()), 1)

    def test_real_outputs_of_both_versions(self):
        """現用的 2.1.340 和要換的 2.1.355 真的輸出（json 與 stream-json）：成功的代貼答案，出錯的亮燈不重送。"""
        data = Path(__file__).parent / "data" / "claude-output"
        for version in ("340", "355"):
            for kind in ("stream-json", "json"):
                session, _ = dispatch.spawn_claude(str(self.work), "c2")
                worker = dispatch.HeadlessClaudeWorker(session)
                os.environ["FAKE_SAMPLE"] = str(data / f"{version}-{kind}.out")
                with mock.patch.object(worker, "relay_if_silent") as relay:
                    worker.turn("R1", [{"seq": 1}])
                self.assertEqual(relay.call_args.args[2], "好", (version, kind))
            result, model, refusals = dispatch.read_claude_output((data / f"{version}-stream-json.out").read_text())
            self.assertEqual((model, refusals, result["is_error"]), ("claude-haiku-5-5", [], False))
            self.posts.clear()
            session, _ = dispatch.spawn_claude(str(self.work), "c2")
            os.environ.update(FAKE_SAMPLE=str(data / f"{version}-stream-json-error.out"), FAKE_EXIT="1")
            dispatch.HeadlessClaudeWorker(session).turn("R1", [{"seq": 2, "from": "u", "wake": [session]}])
            os.environ.pop("FAKE_EXIT")
            failed = [kw for p, kw in self.posts if p == "/api/delivery" and kw["action"] == "failed_after"]
            self.assertEqual(len(failed), 1, version)
            self.assertIn("claude-nonexistent-9", failed[0]["detail"])
            self.assertEqual([kw["seq"] for p, kw in self.posts if p == "/api/ack"], [2])

    def test_resume_refused_for_another_account_says_why(self):
        """2.1.355 跨帳號 -p 續接會被拒（沒有 result，原因在 errors）：亮燈要寫出原因，不能說「沒有留下原因」。"""
        data = Path(__file__).parent / "data" / "claude-output"
        session, _ = dispatch.spawn_claude(str(self.work), "c2")
        os.environ.update(FAKE_SAMPLE=str(data / "355-resume-other-account.out"), FAKE_EXIT="1")
        dispatch.HeadlessClaudeWorker(session).turn("R1", [{"seq": 3, "from": "u", "wake": [session]}])
        failed = [kw for p, kw in self.posts if p == "/api/delivery" and kw["action"] == "failed_after"]
        self.assertEqual(len(failed), 1)
        self.assertIn("started with another account", failed[0]["detail"])

    def test_output_that_is_not_json_is_an_error_with_its_text(self):
        result, model, refusals = dispatch.read_claude_output("Error: Input must be provided\n", "")
        self.assertEqual((result["is_error"], result["result"], model), (True, "Error: Input must be provided", None))
        result, _, _ = dispatch.read_claude_output("", "被砍掉了")
        self.assertEqual(result["result"], "被砍掉了")

    def test_relay_keeps_answers_from_earlier_turns(self):
        """背景工作又開了一輪時，result 只有最後一句；前面的正式答案在 earlier_results，代貼要從最早的貼起。"""
        session, _ = dispatch.spawn_claude(str(self.work), "c2")
        worker = dispatch.HeadlessClaudeWorker(session)
        with mock.patch.dict(os.environ, {"FAKE_EARLIER": json.dumps(["第一段：交件內容", "  "])}), \
                mock.patch.object(worker, "relay_if_silent") as relay:
            worker.turn("R1", [{"seq": 1}])
        self.assertEqual(relay.call_args.args[2], "第一段：交件內容\n\n好")
        with mock.patch.object(worker, "relay_if_silent") as relay:             # 舊版沒有這個欄位：照舊只有 result
            worker.turn("R1", [{"seq": 2}])
        self.assertEqual(relay.call_args.args[2], "好")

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
