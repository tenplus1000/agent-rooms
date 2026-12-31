import shlex
import json
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from rooms import dispatch


class ReopenTest(unittest.TestCase):
    """Claude 視窗關了才重開：認得出對話開著沒、從紀錄找回工作資料夾與權限模式。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.saved = dispatch.CLAUDE_HOME
        dispatch.CLAUDE_HOME = str(self.home)
        self.saved_last = dispatch.CLAUDE_MEMBERS
        dispatch.CLAUDE_MEMBERS = str(self.home / "members")
        (self.home / "sessions").mkdir()
        (self.home / "projects" / "-work").mkdir(parents=True)

    def tearDown(self):
        dispatch.CLAUDE_HOME = self.saved
        dispatch.CLAUDE_MEMBERS = self.saved_last
        self._tmp.cleanup()

    def test_alive_only_when_pid_and_start_time_match(self):
        with open(f"/proc/{os.getpid()}/stat") as fh:
            started = fh.read().rsplit(")", 1)[1].split()[19]
        row = {"pid": os.getpid(), "sessionId": "s-1", "procStart": started}
        (self.home / "sessions" / "1.json").write_text(json.dumps(row))
        self.assertTrue(dispatch.claude_alive("s-1"))
        self.assertFalse(dispatch.claude_alive("s-2"))
        row["procStart"] = "1"                                  # pid 被別的程式重用了
        (self.home / "sessions" / "1.json").write_text(json.dumps(row))
        self.assertFalse(dispatch.claude_alive("s-1"))

    def test_open_window_without_a_waiting_hook_is_noticed(self):
        # hook 等到 timeout 會被結束：視窗開著也叫不醒，要看得出來
        (self.home / "sessions" / "1.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": "s-1", "status": "idle"}))
        self.assertTrue(dispatch.claude_idle("s-1"))
        self.assertIsNone(dispatch.claude_idle("s-9"))
        with mock.patch("tempfile.gettempdir", return_value=self._tmp.name):
            mark = self.home / "agent-rooms-wait-s-1"
            self.assertFalse(dispatch.hook_waiting("s-1"))                   # 沒有等待者
            mark.write_text(str(os.getpid()))                                # 這支測試的 pid：命令列有 room（unittest 跑 tests/）？
            with open(f"/proc/{os.getpid()}/cmdline", "rb") as fh:
                self.assertEqual(dispatch.hook_waiting("s-1"), b"room" in fh.read())
            mark.write_text("999999999")                                     # 已經結束的
            self.assertFalse(dispatch.hook_waiting("s-1"))

    def test_only_fresh_calls_open_a_window(self):
        import datetime
        now = datetime.datetime(2026, 10, 26, tzinfo=datetime.timezone.utc).timestamp()
        at = lambda ago: datetime.datetime.fromtimestamp(now - ago, datetime.timezone.utc).isoformat()
        events = [{"seq": 1, "type": "join", "at": at(10), "wake": ["s-1"]},          # 進房、換主持：不算找他
                  {"seq": 2, "type": "owner", "at": at(10), "wake": ["s-1"]},
                  {"seq": 3, "type": "post", "at": at(3600), "wake": ["s-1"]},        # 一小時前的積壓
                  {"seq": 4, "type": "post", "at": at(10), "wake": ["s-2"]}]          # 找別人
        self.assertEqual(dispatch.calls_for("s-1", events, now), [])
        events.append({"seq": 5, "type": "post", "at": at(30), "wake": ["s-1"]})
        self.assertEqual([e["seq"] for e in dispatch.calls_for("s-1", events, now)], [5])

    def test_self_call_stays_fresh_while_it_is_retried(self):
        # @自己 沒叫醒會每 5 分鐘再試，總共 3 次：12 分鐘前的還算數，別人的同樣舊就不算
        import datetime
        now = datetime.datetime(2026, 10, 28, tzinfo=datetime.timezone.utc).timestamp()
        at = datetime.datetime.fromtimestamp(now - 720, datetime.timezone.utc).isoformat()
        events = [{"seq": 1, "type": "post", "at": at, "wake": ["s-1"], "from": "s-1", "self_call": True},
                  {"seq": 2, "type": "post", "at": at, "wake": ["s-1"], "from": "s-2"}]
        self.assertEqual([e["seq"] for e in dispatch.calls_for("s-1", events, now)], [1])

    def test_same_batch_goes_by_time_not_room_seq(self):
        # 編號是各房間自己數的：上次在別間房第 685 則開過，這間房第 60 則的新訊息還是要開
        import datetime
        opened = datetime.datetime(2026, 10, 29, tzinfo=datetime.timezone.utc).timestamp()
        at = lambda later: datetime.datetime.fromtimestamp(opened + later, datetime.timezone.utc).isoformat()
        self.assertFalse(dispatch.same_batch([{"seq": 60, "at": at(86400)}], opened))
        self.assertTrue(dispatch.same_batch([{"seq": 700, "at": at(-30)}], opened))   # 開視窗前就在的那批
        self.assertFalse(dispatch.same_batch([{"seq": 1, "at": at(-30)}], 0))          # 從沒開過

    def test_context_used_reads_codex_and_claude_records(self):
        import tempfile
        d = Path(tempfile.mkdtemp())
        (d / "2026" / "10" / "28").mkdir(parents=True)
        (d / "2026" / "10" / "28" / "rollout-x-th-1.jsonl").write_text(json.dumps({"type": "event_msg", "payload": {
            "type": "token_count", "info": {"last_token_usage": {"input_tokens": 180000}, "model_context_window": 240000}}}) + "\n")
        with mock.patch.object(dispatch, "WSL_SESSIONS", str(d)):
            self.assertAlmostEqual(dispatch.context_used("th-1", "codex"), 75.0)
        rows = [{"type": "assistant", "message": {"model": "m", "usage": {"input_tokens": 10, "cache_read_input_tokens": 140000}}},
                {"type": "assistant", "message": {"model": "<synthetic>", "usage": {"input_tokens": 0}}}]
        (self.home / "projects" / "-work" / "s-5.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
        self.assertAlmostEqual(dispatch.context_used("s-5", "claude"), 70.005)   # 額度用完的假回應不算

    def test_minute_checks_only_read_the_tail(self):
        """每分鐘的額度檢查、讀最後幾行：只找路徑、讀檔尾，不把整份對話讀過（對話檔可以到幾百 MB）。"""
        path = self.home / "projects" / "-work" / "s-7.jsonl"
        path.write_text(json.dumps({"type": "user", "cwd": "/w"}) + "\n" + ("x" * 1000 + "\n") * 2000)
        self.assertEqual(dispatch.claude_transcript_path("s-7")[0], str(path))
        with mock.patch.object(dispatch, "claude_transcript", side_effect=AssertionError("讀了整份")):
            dispatch.quota_stuck("s-7")
            dispatch.context_used("s-7", "claude")

    def test_transcript_gives_cwd_and_last_permission_mode(self):
        rows = [{"type": "permission-mode", "permissionMode": "default"}, {"type": "user", "cwd": "/srv/a"},
                {"type": "permission-mode", "permissionMode": "auto"}, {"type": "assistant", "cwd": "/srv/b"}]
        (self.home / "projects" / "-work" / "s-1.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
        # 開始時的資料夾（/srv/a）：重開時要用它，記憶和專案指示才會照原本的載入；中途 cd 到 /srv/b 不算
        self.assertEqual(dispatch.claude_transcript("s-1")[1:3], ("/srv/a", "auto"))
        self.assertIsNone(dispatch.claude_transcript("s-9"))

    def test_window_on_another_account_reopens_on_that_account(self):
        # 額度用完換帳號開的視窗：紀錄在第二個帳號底下，接回時也要用那個帳號
        import tempfile
        other = Path(tempfile.mkdtemp())
        (other / "projects" / "-work").mkdir(parents=True)
        (other / "projects" / "-work" / "s-2.jsonl").write_text(json.dumps({"type": "user", "cwd": "/srv/c"}))
        state = Path(tempfile.mkdtemp())
        with mock.patch.dict(dispatch.CLAUDE_NAMES, {"claude2": str(other)}), \
                mock.patch.dict(os.environ, {"HOME": str(state)}), \
                mock.patch.object(dispatch, "CLAUDE_OPEN", "true"), mock.patch("subprocess.Popen"):
            found = dispatch.claude_transcript("s-2")
            self.assertEqual(found[3], str(other))
            dispatch.open_claude("s-2", "x", found[1], found[2], found[3])
            script = (state / ".local/state/agent-rooms/reopen-s-2.sh").read_text()
        self.assertIn(f"export CLAUDE_CONFIG_DIR={shlex.quote(str(other))}", script)

    def test_shared_transcript_reopens_on_the_account_that_last_opened_it(self):
        # 兩個帳號資料夾共用同一份紀錄（修改時間一樣）：沒選帳號時照最後一次開它的帳號，不是排第一的主帳號
        import tempfile
        other = Path(tempfile.mkdtemp())
        (other / "projects" / "-work").mkdir(parents=True)
        with open(other / ".claude.json", "w") as fh:
            json.dump({"oauthAccount": {"accountUuid": "acc-two", "organizationUuid": "org-two"}}, fh)
        text = "\n".join(json.dumps(r) for r in [{"type": "session-owner", "accountUuid": "acc-one"},
                                                  {"type": "user", "cwd": "/srv/e"},
                                                  {"type": "session-owner", "accountUuid": "acc-two"}])
        mine, theirs = self.home / "projects" / "-work" / "s-8.jsonl", other / "projects" / "-work" / "s-8.jsonl"
        mine.write_text(text)
        theirs.write_text(text)
        os.utime(theirs, (os.path.getatime(mine), os.path.getmtime(mine)))
        with mock.patch.dict(dispatch.CLAUDE_NAMES, {"claude2": str(other)}):
            self.assertEqual(dispatch.claude_transcript("s-8")[3], str(other))

    def _two_accounts(self, sid, owner):
        """兩個帳號資料夾共用同一份紀錄（跟這台機器一樣），紀錄裡最後的 session-owner 是 owner。回第二個帳號的資料夾。"""
        other = self.home / "acct2"
        (other / "projects" / "-work").mkdir(parents=True, exist_ok=True)
        (other / "sessions").mkdir(exist_ok=True)
        with open(other / ".claude.json", "w") as fh:
            json.dump({"oauthAccount": {"accountUuid": "acc-two", "organizationUuid": "org-two"}}, fh)
        with open(self.home / ".claude.json", "w") as fh:
            json.dump({"oauthAccount": {"accountUuid": "acc-one", "organizationUuid": "org-one"}}, fh)
        compact = lambda r: json.dumps(r, separators=(",", ":"))      # Claude Code 寫紀錄不留空白
        text = "\n".join(map(compact, [{"type": "user", "cwd": "/srv/f"}, {"type": "session-owner", "accountUuid": owner}]))
        mine, theirs = self.home / "projects" / "-work" / f"{sid}.jsonl", other / "projects" / "-work" / f"{sid}.jsonl"
        mine.write_text(text)
        theirs.write_text(text)
        os.utime(theirs, (os.path.getatime(mine), os.path.getmtime(mine)))
        return other

    def test_shown_account_is_the_one_open_window_uses(self):
        # 2026-12-21：沒房間設定、視窗關著的對話，畫面寫「Claude」（查不到），按開視窗卻照紀錄開成 claude2。
        # 規則：畫面顯示上次用的帳號；開視窗沒選帳號就用畫面顯示的那個。兩邊問同一個地方。
        for owner, expect in (("acc-two", "claude2"), ("acc-one", "claude")):
            sid = f"s-{owner}"
            other = self._two_accounts(sid, owner)
            with mock.patch.dict(dispatch.CLAUDE_NAMES, {"claude": str(self.home), "claude2": str(other)}, clear=True):
                shown = dispatch.accounts_of([{"session": sid, "kind": "claude"}]).get(sid)
                opened = dispatch.claude_transcript(sid)[3]
                self.assertEqual(shown, expect)
                self.assertEqual({str(self.home): "claude", str(other): "claude2"}[opened], shown)

    def test_last_opened_account_wins_over_the_old_record(self):
        # 紀錄裡最後是 claude2，之後房間用大帳開過視窗（或背景跑過）：上次用的是大帳，顯示和開視窗都跟著大帳
        other = self._two_accounts("s-last", "acc-two")
        with mock.patch.dict(dispatch.CLAUDE_NAMES, {"claude": str(self.home), "claude2": str(other)}, clear=True), \
                mock.patch.dict(os.environ, {"HOME": str(self.home)}), \
                mock.patch.object(dispatch, "CLAUDE_OPEN", "true"), mock.patch("subprocess.Popen"), \
                mock.patch("rooms.claude_records.switch_enabled", return_value=False):
            dispatch.open_claude("s-last", "x", "/srv/f", None, str(self.home), prompt=None)
            self.assertEqual(dispatch.accounts_of([{"session": "s-last", "kind": "claude"}])["s-last"], "claude")
            self.assertEqual(dispatch.claude_transcript("s-last")[3], str(self.home))

    def test_open_window_on_another_account_is_shown_while_open(self):
        # 視窗開著時，畫面照它實際登入的帳號；關掉之後也記得是那個帳號
        other = self._two_accounts("s-live", "acc-one")
        (other / "sessions" / "1.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": "s-live"}))
        with mock.patch.dict(dispatch.CLAUDE_NAMES, {"claude": str(self.home), "claude2": str(other)}, clear=True):
            self.assertEqual(dispatch.accounts_of([{"session": "s-live", "kind": "claude"}])["s-live"], "claude2")
            (other / "sessions" / "1.json").unlink()
            self.assertEqual(dispatch.accounts_of([{"session": "s-live", "kind": "claude"}])["s-live"], "claude2")
            self.assertEqual(dispatch.claude_transcript("s-live")[3], str(other))

    def test_window_that_had_remote_control_reopens_with_it(self):
        # Claude Code 2.1.339 起接回不再自己接上 RC：同帳號接回時照最後的 RC 狀態，開著的要帶 --remote-control
        import tempfile
        compact = lambda r: json.dumps(r, separators=(",", ":"))      # Claude Code 寫紀錄不留空白
        (self.home / "projects" / "-work" / "s-6.jsonl").write_text("\n".join(map(compact, [
            {"type": "user", "cwd": "/srv/d"}, {"type": "bridge-session", "bridgeSessionId": "cse_x"},
            {"type": "system", "subtype": "bridge_status", "content": "/remote-control is active · x"}])))
        # 只是聊天內容提到這個字，不算開過
        (self.home / "projects" / "-work" / "s-7.jsonl").write_text("\n".join(map(compact, [
            {"type": "user", "cwd": "/srv/d", "message": {"content": '{"type":"bridge-session"}'}}])))
        state = Path(tempfile.mkdtemp())
        with mock.patch.dict(os.environ, {"HOME": str(state)}), \
                mock.patch.object(dispatch, "CLAUDE_OPEN", "true"), mock.patch("subprocess.Popen"):
            for sid in ("s-6", "s-7"):
                dispatch.open_claude(sid, "x", "/srv/d", None)
            had = (state / ".local/state/agent-rooms/reopen-s-6.sh").read_text()
            never = (state / ".local/state/agent-rooms/reopen-s-7.sh").read_text()
        self.assertIn("--remote-control", had)
        self.assertNotIn("--remote-control", never)

    def test_codex_member_window_resumes_on_its_account_without_overrides(self):
        # Codex 成員也能開視窗：用開成員時記的帳號、紀錄裡的資料夾，不帶 -c（帶了會自己獨立跑、接不上房間）
        import tempfile
        sessions, members, state = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
        day = sessions / "2026" / "12" / "09"; day.mkdir(parents=True)
        (day / "rollout-x-th-9.jsonl").write_text(json.dumps({"type": "session_meta", "payload": {"cwd": "/srv/w"}}) + "\n")
        (members / "th-9.json").write_text(json.dumps({"home": "/h/codex-b"}))
        with mock.patch.object(dispatch, "WSL_SESSIONS", str(sessions)), \
                mock.patch.object(dispatch, "CODEX_MEMBERS", str(members)), \
                mock.patch.object(dispatch, "ACCOUNTS", ["/h/codex-a", "/h/codex-b"]), \
                mock.patch.dict(os.environ, {"HOME": str(state)}), \
                mock.patch.object(dispatch, "CLAUDE_OPEN", "true"), mock.patch("subprocess.Popen"):
            home, cwd = dispatch.codex_target("th-9")
            self.assertEqual((home, cwd), ("/h/codex-b", "/srv/w"))
            dispatch.open_codex("th-9", "x", home, cwd)
            script = (state / ".local/state/agent-rooms/reopen-th-9.sh").read_text()
            self.assertIsNone(dispatch.codex_target("th-none"))
        self.assertIn("export CODEX_HOME=/h/codex-b", script)
        self.assertIn("resume th-9", script)
        self.assertNotIn(" -c ", script)

    def test_finding_a_thread_does_not_start_idle_accounts(self):
        # 只是找對話掛在哪個帳號時，沒開的背景服務不叫起來；真的要送時才開指定的那個
        import tempfile
        a, b = tempfile.mkdtemp(), tempfile.mkdtemp()
        import socket
        os.makedirs(os.path.join(a, "app-server-control"))
        live = socket.socket(socket.AF_UNIX); live.bind(os.path.join(a, "app-server-control", "app-server-control.sock")); live.listen(1)
        self.addCleanup(live.close)                                 # a 的背景服務開著（有人在聽），b 沒開
        asked = []
        with mock.patch.object(dispatch, "ACCOUNTS", [a, b]), mock.patch.object(dispatch, "_found", return_value=False), \
                mock.patch.object(dispatch, "codex_member", return_value={}), \
                mock.patch.object(dispatch, "_start_daemon") as start, \
                mock.patch.object(dispatch, "adapter", side_effect=lambda k, s, r: (asked.append(s), ({"threadRuntimeStatus": {"type": "notLoaded"}}, None))[1]):
            self.assertIsNone(dispatch.locate("th-x"))
        start.assert_not_called()
        self.assertEqual(asked, [os.path.join(a, "app-server-control", "app-server-control.sock")])

    def test_quota_reset_reads_weekly_dates(self):
        import datetime
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Taipei")
        now = datetime.datetime(2026, 11, 12, 2, 0, tzinfo=tz).timestamp()
        at = dispatch.quota_reset_at("You've hit your 5-hour limit · resets 3:30am (Asia/Taipei)", now)
        self.assertEqual(datetime.datetime.fromtimestamp(at - 60, tz).strftime("%m-%d %H:%M"), "11-12 03:30")
        at = dispatch.quota_reset_at("You've hit your weekly limit · resets Nov 18, 1am (Asia/Taipei)", now)
        self.assertEqual(datetime.datetime.fromtimestamp(at - 60, tz).strftime("%m-%d %H:%M"), "11-18 01:00")
        self.assertIsNone(dispatch.quota_reset_at("You've hit your limit", now))
        self.assertAlmostEqual(dispatch.quota_reset("看不懂", now), now + 900)

    def _transcript(self, rows):
        (self.home / "projects" / "-work" / "s-q.jsonl").write_text("\n".join(json.dumps(r) for r in rows))

    def test_quota_stuck_only_when_last_reply_is_the_limit_notice(self):
        hit = "2026-11-11T19:15:58.000Z"
        limit = {"type": "assistant", "timestamp": hit, "message": {"model": "<synthetic>", "content": [
            {"type": "text", "text": "You've hit your 5-hour limit · resets 5:50am (Asia/Taipei)"}]}}
        user = {"type": "user", "cwd": "/w", "message": {"content": "做吧"}}
        self._transcript([user, limit, {"type": "system"}])
        got = dispatch.quota_stuck("s-q")
        self.assertIsNotNone(got)
        self.assertGreater(got[1], got[0])
        self._transcript([user, limit, user])                     # 撞到之後又有人講話：那一輪在跑，不算卡著
        self.assertIsNone(dispatch.quota_stuck("s-q"))
        normal = {"type": "assistant", "timestamp": hit, "message": {"model": "claude-x", "content": [{"type": "text", "text": "好"}]}}
        self._transcript([user, limit, user, normal])
        self.assertIsNone(dispatch.quota_stuck("s-q"))

    def test_quota_wake_posts_once_after_reset(self):
        import tempfile
        state = Path(tempfile.mkdtemp())
        posts = []

        def fake_call(method, path, **kw):
            if path == "/api/overview":
                return {"agents": [{"session": "s-q", "name": "主持", "room_id": "R9", "off": None}]}
            posts.append((path, kw))
            return {}
        w = dispatch.ClaudeWorker.__new__(dispatch.ClaudeWorker)
        w.session = "s-q"
        with mock.patch.object(dispatch, "quota_stuck", return_value=(1000.0, 2000.0)), \
                mock.patch.object(dispatch, "call", side_effect=fake_call), \
                mock.patch.dict(os.environ, {"HOME": str(state)}), mock.patch.object(dispatch, "log"):
            self.assertFalse(w.quota_wake(now=1500.0))           # 還沒重置
            self.assertTrue(w.quota_wake(now=2100.0))
            self.assertFalse(w.quota_wake(now=2200.0))           # 同一次撞到只叫一次
        room_posts = [p for p in posts if p[0] == "/api/rooms/R9/post"]
        self.assertEqual(len(room_posts), 1)
        self.assertTrue(room_posts[0][1]["text"].startswith("@主持"))
        self.assertEqual(room_posts[0][1]["as"], "s-q")


if __name__ == "__main__":
    unittest.main()


class CodexTurnRunningTest(unittest.TestCase):
    def test_reads_the_last_turn_state_from_the_rollout(self):
        import tempfile
        from rooms import dispatch
        tid = "00000000-0000-0000-0000-000000000000"
        root = tempfile.mkdtemp()
        day = os.path.join(root, "2026", "12", "17")
        os.makedirs(day)
        path = os.path.join(day, f"rollout-2026-12-17T10-00-00-{tid}.jsonl")
        def write(*kinds):
            with open(path, "w") as fh:
                for k in kinds:
                    fh.write(json.dumps({"type": "event_msg", "payload": {"type": k}}) + "\n")
        with mock.patch.object(dispatch, "WSL_SESSIONS", root):
            write("task_started", "task_complete", "task_started")
            self.assertTrue(dispatch.codex_turn_running(tid))
            write("task_started", "task_complete")
            self.assertFalse(dispatch.codex_turn_running(tid))
            write("task_started", "turn_aborted")
            self.assertFalse(dispatch.codex_turn_running(tid))
            self.assertFalse(dispatch.codex_turn_running("no-such-thread"))


class RunningIsOnlineTest(unittest.TestCase):
    """背景跑著一輪的成員沒有視窗，也要回報成在線上（2026-12-22：Codex 成員跑了半小時，畫面一直沒亮綠圈）。"""

    def test_background_turns_are_reported_online(self):
        from rooms import windows
        with tempfile.TemporaryDirectory() as d:
            running = Path(d) / "running"
            running.mkdir()
            (running / "claude-bg.pid").write_text(str(os.getpid()))
            (running / "claude-dead.pid").write_text("999999999")
            loaded = {"codex-busy": "active", "codex-idle": "idle"}
            with mock.patch.object(dispatch, "CLAUDE_MEMBERS", d), mock.patch.object(dispatch, "ACCOUNTS", ["/h"]), \
                    mock.patch.object(windows, "_loaded", return_value=loaded):
                self.assertEqual(dispatch.running_sessions(), {"claude-bg", "codex-busy"})
