"""使用者自己開的對話（不是背景成員）沒有視窗時的私訊：在背景跑一輪、回答貼回私訊；有視窗照舊送進視窗；房間訊息照舊。"""
import contextlib
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

from rooms import cli, dispatch, local, windows
from rooms.core import USER
from tests.fakes import claude_proc, first_text
from tests.test_dm import DmBase


class ClaudeTest(DmBase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / ".claude"
        (self.home / "projects" / "-w").mkdir(parents=True)
        (self.home / "sessions").mkdir()
        self.record = self.home / "projects" / "-w" / "s-claude.jsonl"
        self.record.write_text(json.dumps({"type": "permission-mode", "permissionMode": "acceptEdits"}) + "\n"
                               + json.dumps({"type": "user", "cwd": str(self.tmp)}) + "\n")
        self.window, self.opened, self.ran = False, [], []
        for target, name, value in (
                (dispatch, "CLAUDE_HOME", str(self.home)), (dispatch, "CLAUDE_NAMES", {"claude": str(self.home)}),
                (dispatch, "CLAUDE_MEMBERS", str(self.tmp / "members")),
                (dispatch, "claude_alive", lambda session, exclude=(): self.window),
                (dispatch, "launch_window", lambda script, name: self.opened.append(name)),
                (dispatch, "quota_until", lambda account, until=None: 0), (cli, "mark_woke", lambda session: None)):
            p = mock.patch.object(target, name, value)
            p.start(); self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {"HOME": str(self.tmp)})
        env.start(); self.addCleanup(env.stop)
        self.worker = dispatch.ClaudeWorker("s-claude")

    def once(self, turn=True):
        """跑一圈：看它把這一批交給哪一條路。"""
        def stop(*args):
            self.worker.stop = True
        def run(room_id, events, prompt=None):
            self.ran.append((room_id, [e["text"] for e in events]))
            stop()
        self.worker.stop = False
        with mock.patch.object(self.worker, "hold", stop), mock.patch.object(dispatch.time, "sleep", stop), \
                mock.patch.object(self.worker, "quota_wake"), \
                mock.patch.object(self.worker, "turn", run) if turn else contextlib.nullcontext(), \
                mock.patch.object(self.worker, "type_in", side_effect=lambda got: self.ran.append("視窗") or True) as typed:
            loop = threading.Thread(target=self.worker.run, daemon=True)
            loop.start()
            end = time.time() + 10
            while loop.is_alive() and time.time() < end and not self.ran and not self.opened:
                loop.join(0.05)
            self.worker.stop = True
            loop.join(5)
        return typed

    def test_private_message_without_a_window_runs_in_the_background(self):
        room = self.dm("s-claude")
        self.core.post("s-cx", self.room, "@主持 房間的事")
        self.core.post(USER, room, "你好")
        self.once()
        self.assertEqual((self.ran, self.opened), ([(room, ["你好"])], []))

    def test_private_message_goes_to_the_window_when_it_is_open(self):
        self.window = True
        self.core.post(USER, self.dm("s-claude"), "你好")
        self.once()
        self.assertEqual((set(self.ran), self.opened), ({"視窗"}, []))

    def test_room_message_still_opens_a_window(self):
        self.core.post("s-cx", self.room, "@主持 房間的事")
        self.once()
        self.assertEqual((self.ran, len(self.opened)), ([], 1))

    def test_waits_for_a_window_that_was_just_asked_for(self):
        self.core.post(USER, self.dm("s-claude"), "你好")
        script = Path(dispatch.window_script("s-claude"))
        script.parent.mkdir(parents=True)
        script.write_text("")
        self.once()
        self.assertEqual((self.ran, self.opened), ([], []))
        os.utime(script, (0, 0))
        dispatch.reopened("s-claude", 0)                          # 按「開視窗」的記號，一樣要等
        self.once()
        self.assertEqual(self.ran, [])
        with mock.patch.object(dispatch, "reopened", return_value=(0, time.time() - dispatch.OPENING - 1)):
            self.once()
        self.assertEqual(len(self.ran), 1)

    def test_waits_when_the_user_asked_to_open_after_this_turn(self):
        self.core.post(USER, self.dm("s-claude"), "你好")
        mark = Path(dispatch.open_after_path("s-claude"))
        mark.parent.mkdir(parents=True)
        mark.write_text("")
        self.once()
        self.assertEqual((self.ran, self.opened), ([], []))

    def test_record_not_on_this_computer_is_said_in_the_chat(self):
        room = self.dm("s-claude")
        self.core.post(USER, room, "你好")
        self.record.unlink()
        with mock.patch.object(dispatch, "HOOK_GRACE", -1):
            self.once()
        self.assertEqual(self.ran, [])
        self.assertIn("找不到這個對話的紀錄", json.dumps(self.core.events[room], ensure_ascii=False))

    def background(self, room):
        proc = claude_proc({"type": "result", "result": "嗨"})
        with mock.patch.object(dispatch.subprocess, "Popen", return_value=proc) as popen:
            got = self.core.listen("s-claude", wait=0, triggers_only=True, consume=False)
            self.worker.private(got, *dispatch.batch_of(got))
        return proc, popen

    def test_answer_comes_back_and_it_stays_a_window_conversation(self):
        room = self.dm("s-claude")
        self.core.post(USER, room, "你好")
        proc, popen = self.background(room)
        self.assertIn("使用者私訊", first_text(proc))
        args = popen.call_args[0][0]
        self.assertEqual(args[args.index("--resume") + 1], "s-claude")
        self.assertEqual(args[args.index("--permission-mode") + 1], "acceptEdits")      # 照它視窗的權限，不放寬
        self.assertEqual(popen.call_args[1]["cwd"], str(self.tmp))
        self.assertEqual(self.said(room)[-1], ("s-claude", "嗨"))
        self.assertIsNone(dispatch.claude_member("s-claude"))     # 沒變成背景成員：房間找它照舊開視窗
        self.assertEqual(self.core.listen("s-claude", wait=0, triggers_only=True, consume=False)["events"], [])

    def test_window_that_came_up_at_the_last_moment_gets_the_message(self):
        room = self.dm("s-claude")
        self.core.post(USER, room, "你好")
        self.window = True
        _, popen = self.background(room)
        popen.assert_not_called()
        left = dispatch.batch_of(self.core.listen("s-claude", wait=0, triggers_only=True, consume=False))[1]
        self.assertEqual([e["text"] for e in left], ["你好"])     # 沒收下，下一圈交給視窗

    def test_window_and_background_turn_do_not_start_at_the_same_time(self):
        running, got = [False], []
        with mock.patch.object(dispatch, "claude_running", lambda session: running[0]):
            with dispatch.claude_gate("s-claude"):                # 轉送程式正在開背景那一輪
                t = threading.Thread(target=lambda: got.append(local.open_window("s-claude")))
                t.start(); t.join(0.3)
                self.assertEqual(got, [])                         # 小幫手等它開好再看
                running[0] = True
            t.join(5)
        self.assertTrue(got[0]["background"])
        self.assertEqual(self.opened, [])

    def test_running_turn_can_be_reached_with_send_now(self):
        self.assertIsNone(self.view("s-claude")["now"])           # 關著、沒在跑：不顯示
        self.core.set_windows(["s-claude"], [])
        self.assertTrue(self.view("s-claude")["now"]["can"])


class CodexTest(DmBase):
    def deliver(self, status, window=False, coming=False, watched=False):
        sent = []

        def adapter(kind, sock, request):
            if request["method"] == "thread/state":
                return {"threadRuntimeStatus": {"type": status}}, None
            sent.append((request["method"], request["params"]))
            return {"turn": {"id": "t-new"}}, None
        with mock.patch.object(dispatch, "locate", return_value=("cli", "/sock", "測試帳號")), \
                mock.patch.object(dispatch, "adapter", adapter), mock.patch.object(dispatch.time, "sleep"), \
                mock.patch.object(dispatch.Worker, "hold"), mock.patch.object(dispatch, "window_open", return_value=window), \
                mock.patch.object(dispatch, "window_holder", return_value=None), \
                mock.patch.object(dispatch, "window_coming", return_value=coming), \
                mock.patch.object(windows, "codex_watched", return_value=watched), \
                mock.patch.object(dispatch, "user_active", return_value=0), \
                mock.patch.object(dispatch, "edit_blocked", return_value=False), \
                mock.patch.object(dispatch, "codex_last_policy", return_value={"sandboxPolicy": {"type": "readOnly"}}), \
                mock.patch.object(dispatch, "codex_member", return_value={}):
            got = self.core.listen("s-cx", wait=0, triggers_only=True, consume=False)
            dispatch.Worker("s-cx").deliver(*dispatch.batch_of(got))
        return sent

    def test_private_message_without_a_window_is_loaded_in_the_background(self):
        self.core.post(USER, self.dm("s-cx"), "你好")
        [(method, params)] = self.deliver("notLoaded")
        self.assertEqual((method, params["sandboxPolicy"]), ("turn/start", {"type": "readOnly"}))
        self.assertNotIn("approvalPolicy", params)                # 改了會留在他的對話裡，之後開視窗也看不到核准詢問
        self.assertNotIn("sandbox", params)                       # 不是房間開的成員：不給全開的權限
        self.assertFalse(self.view("s-cx")["off"])

    def test_private_message_uses_the_open_window(self):
        self.core.post(USER, self.dm("s-cx"), "你好")
        [(method, params)] = self.deliver("idle", watched=True)   # 視窗接在同一個背景服務上：設定照視窗的
        self.assertEqual((method, set(params)), ("turn/start", {"threadId", "input"}))

    def test_window_closed_a_moment_ago_counts_as_no_window(self):
        self.core.post(USER, self.dm("s-cx"), "你好")
        [(_, params)] = self.deliver("idle")                      # 背景服務還留著它
        self.assertIn("sandboxPolicy", params)

    def test_which_codex_windows_may_be_watching(self):
        tid, other = "00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002"
        for args, seen in ((["codex", "resume", tid], True), (["codex", "resume", other], False), (["codex"], True)):
            with mock.patch.object(windows, "_codex_windows", return_value=[(1, None, args)]):
                self.assertEqual(windows.codex_watched(tid), seen, args)

    def test_window_on_its_own_or_still_opening_is_not_doubled(self):
        self.core.post(USER, self.dm("s-cx"), "你好")
        self.assertEqual(self.deliver("notLoaded", window=True), [])
        self.assertEqual(self.deliver("notLoaded", coming=True), [])
        self.assertFalse(self.view("s-cx")["off"])

    def test_room_message_still_marks_it_offline(self):
        self.core.post(USER, self.room, "@工人 看一下")
        self.assertEqual(self.deliver("notLoaded"), [])
        self.assertEqual(self.view("s-cx")["off"]["reason"], "視窗關了")

    def test_permissions_follow_its_last_turn(self):
        def policy(*rows):
            with tempfile.NamedTemporaryFile("w", suffix=".jsonl") as fh:
                fh.write("".join(json.dumps({"type": "turn_context", "payload": {"sandbox_policy": p}}) + "\n" for p in rows))
                fh.flush()
                with mock.patch.object(dispatch, "codex_rollout", return_value=fh.name):
                    return dispatch.codex_last_policy("t")
        self.assertEqual(policy({"type": "danger-full-access"}, {"type": "workspace-write", "writable_roots": ["/a"], "network_access": False}),
                         {"sandboxPolicy": {"type": "workspaceWrite", "writableRoots": ["/a"], "networkAccess": False}})
        self.assertEqual(policy({"type": "read-only"})["sandboxPolicy"], {"type": "readOnly"})
        self.assertEqual(policy({"type": "以後才有的"}), {})
        self.assertEqual(policy(), {})

    def test_says_so_once_when_it_stops_for_an_approval(self):
        room = self.dm("s-cx")
        self.core.post(USER, room, "改一下檔案")
        self.deliver("notLoaded")
        flags, watched = [], [True]
        state = lambda *a: ({"threadRuntimeStatus": {"type": "active", "activeFlags": flags}}, None)
        asked = lambda: [e for e in self.core.events[room] if e.get("action") == "needs_approval"]
        dispatch._approvals.clear()
        with mock.patch.object(dispatch, "locate", return_value=("cli", "/sock", "")), mock.patch.object(dispatch, "adapter", state), \
                mock.patch.object(windows, "codex_watched", lambda session: watched[0]):
            look = lambda later: dispatch.codex_approvals(self.core.overview()["agents"], time.time() + later)
            look(0)
            self.assertEqual(asked(), [])                         # 還在做
            flags.append("waitingOnApproval")
            look(20)
            self.assertEqual(asked(), [])                         # 視窗開著：他在那裡看得到
            watched[0] = False
            look(40), look(60)
        self.assertEqual(len(asked()), 1)
        self.assertIn("開視窗", asked()[0]["detail"])
        self.assertEqual(self.pushed, [("dm", room, "s-cx")])

    def test_other_account_cannot_take_over_a_running_turn(self):
        with mock.patch.object(dispatch, "claude_transcript", return_value=None), mock.patch.object(dispatch, "ACCOUNTS", ["/a", "/b"]), \
                mock.patch.object(dispatch, "codex_target", return_value=("/a", "/w")), \
                mock.patch.object(dispatch, "account_home", return_value="/b"), \
                mock.patch.object(dispatch, "window_open", return_value=False), mock.patch.object(windows, "codex_open", return_value=set()), \
                mock.patch.object(windows, "codex_running", lambda homes: {"t"} if homes == ["/a"] else set()), \
                mock.patch.object(dispatch, "open_codex", return_value=None) as opened:
            self.assertIn("另一個帳號", local.open_window("t", "b")["why"])
            opened.assert_not_called()
            self.assertTrue(local.open_window("t")["opened"])     # 同一個帳號：視窗接上正在跑的那一輪
