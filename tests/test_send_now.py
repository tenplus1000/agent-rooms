"""「立刻送」：使用者按了，成員正在跑的那一輪當場收到，不等手上的指令跑完。"""
import itertools
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from rooms import claude_run, dispatch
from rooms.core import USER, RoomError
from tests.fakes import notified_by
from tests.test_delivery import LiveServer

# 照 Claude Code 2.1.355 實測的行為寫的假 claude：一開始就在跑長指令；收到 priority=now、origin=human、有 uuid 的才把指令移到背景、
# 當場讀那則（其他的要等指令跑完）；stdin 關了、背景工作也跑完才結束。
FAKE = '''#!{python}
import datetime, json, os, queue, sys, threading, time
def out(**k): print(json.dumps(k, ensure_ascii=False), flush=True)
def say(text): out(type="assistant", timestamp=datetime.datetime.now(datetime.timezone.utc).isoformat(), message={{"content": [{{"type": "text", "text": text}}]}})
def log(what, **k):
    with open({record!r}, "a") as fh: fh.write(json.dumps(dict(k, what=what)) + "\\n")
inbox = queue.Queue()
def read():
    for line in sys.stdin: inbox.put(json.loads(line))
    inbox.put(None)
threading.Thread(target=read, daemon=True).start()
first = inbox.get(); log("read", msg=first)
out(type="system", subtype="init", model="claude-sonnet-5-5")
if {writing}:                                         # 正在寫回答：沒有能移的，打斷
    msg = inbox.get(); log("read", msg=msg)
    out(type="result", subtype="error_during_execution", is_error=True, terminal_reason="aborted_streaming")
    out(type="result", is_error=False, result="改答：" + msg["message"]["content"][-4:])
    sys.exit(0)
out(type="assistant", message={{"content": [{{"type": "tool_use", "name": "Bash", "input": {{}}}}]}})
until, closed, moved = time.time() + 20, False, False
running = lambda: time.time() < until and not os.path.exists({done!r})      # 長指令：測試說跑完才跑完
while running():
    try: msg = inbox.get(timeout=0.05)
    except queue.Empty: continue
    if msg is None:
        log("closed"); closed = True; break
    if msg.get("priority") == "now" and msg.get("uuid") and (msg.get("origin") or {{}}).get("kind") == "human":
        out(type="system", subtype="background_tasks_changed", tasks=[{{"task_id": "b1"}}]); moved = True
        log("read", msg=msg)
        answer = "收到：" + msg["message"]["content"][-4:]
        say("先看一下"); say(answer); out(type="result", is_error=False, result=answer)
while running(): time.sleep(0.05)
if moved: out(type="system", subtype="background_tasks_changed", tasks=[]); out(type="system", subtype="init")
log("command done")
say("指令跑完了"); out(type="result", is_error=False, result="指令跑完了")
if not closed:
    while inbox.get() is not None: pass
log("closed")
'''


class Base(LiveServer):
    """房裡的 s-claude 換成背景成員；fake claude 真的開程序，核心也是真的（HTTP）。"""

    def setUp(self):
        super().setUp()
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.tmp = Path(self._dir.name)
        self.record = self.tmp / "record.jsonl"
        self.core.set_accounts({}, {"s-claude": {"model": "", "effort": ""}})

    def dm(self, sid="s-claude"):
        return self.core.open_dm(USER, sid)["room_id"]

    def view(self, sid="s-claude"):
        return next(a for a in self.core.overview()["agents"] if a["session"] == sid)

    def queued(self):
        return next(r for r in self.core.overview()["rooms"] if r["room_id"] == self.room)["queued"]

    def rows(self, what):
        try:
            return [r for r in map(json.loads, self.record.read_text().splitlines()) if r["what"] == what]
        except OSError:
            return []

    def until(self, ok, cap=8):
        end = time.time() + cap
        while time.time() < end:
            got = ok()
            if got:
                return got
            time.sleep(0.02)
        self.fail("等不到")

    def start(self, writing=False):
        """叫醒背景成員，它開始跑長指令；回「讓指令跑完、等這一輪結束」的函式。"""
        fake = self.tmp / "claude"
        fake.write_text(FAKE.format(python=sys.executable, record=str(self.record), done=str(self.tmp / "done"), writing=writing))
        fake.chmod(0o755)
        member = {"home": str(self.tmp), "cwd": str(self.tmp), "mode": "auto", "account": "a", "started": True}
        for patch in (mock.patch.object(dispatch, "CLAUDE_BIN", str(fake)), mock.patch.object(dispatch, "CLAUDE_MEMBERS", str(self.tmp / "members")),
                      mock.patch.object(dispatch, "claude_member", return_value=member), mock.patch.object(dispatch, "prepare_resume"),
                      mock.patch.object(dispatch, "claude_transcript_path", return_value=None)):
            patch.start(); self.addCleanup(patch.stop)
        self.worker = dispatch.HeadlessClaudeWorker("s-claude")
        got = self.core.listen("s-claude", wait=0, triggers_only=True, consume=False)
        thread = threading.Thread(target=self.worker.turn, args=dispatch.batch_of(got), daemon=True)
        thread.start()
        self.until(lambda: self.rows("read"))

        def finish():
            (self.tmp / "done").touch()
            thread.join(10)
            self.assertFalse(thread.is_alive())
        self.addCleanup(finish)
        return finish


class BackgroundClaudeTest(Base):
    def test_private_message_gets_in_while_the_command_runs(self):
        room = self.dm()
        self.core.post(USER, room, "跑測試")
        wait = self.start()
        self.core.post(USER, room, "先停一下")
        self.assertEqual(self.core.listen("s-claude", wait=0, now_only=True, consume=False)["events"], [])
        self.assertEqual(len(self.rows("read")), 1)                      # 沒按：照舊等它跑完
        self.assertEqual(self.view()["now"], {"can": True, "why": "", "asked": False})
        self.assertEqual(self.core.send_now(USER, "s-claude"), {"asked": True})
        got = self.until(lambda: self.rows("read")[1:])[0]
        self.assertIn("先停一下", got["msg"]["message"]["content"])
        self.assertIn("使用者私訊", got["msg"]["message"]["content"])
        self.until(lambda: any("收到：" in e.get("text", "") for e in self.core.events[room]))
        self.assertEqual(self.rows("command done"), [])                  # 回答先貼，不等那個指令
        wait()
        texts = [e["text"] for e in self.core.events[room] if e["type"] == "post" and e["from"] == "s-claude"]
        self.assertEqual(texts, ["先看一下\n\n收到：先停一下", "指令跑完了"])   # 每一段都貼、不重複；指令沒被砍，結果也回得來
        self.assertEqual(self.core.listen("s-claude", wait=0, triggers_only=True, consume=False)["events"], [])   # 不會再送一次
        self.assertFalse(self.view()["now"]["asked"])

    def test_room_message_gets_in_and_shows_who_has_not_received_it(self):
        self.core.post("s-cx", self.room, "@主持 做 T1")
        wait = self.start()
        event = self.core.post("s-cx", self.room, "@主持 換做 T2")
        self.assertEqual([(q["seq"], q["to"]) for q in self.queued()], [(event["seq"], ["s-claude"])])
        self.core.send_now(USER, "s-claude")
        text = self.until(lambda: self.rows("read")[1:])[0]["msg"]["message"]["content"]
        self.assertIn("@主持 換做 T2", text)
        self.assertNotIn("@主持 做 T1", text)
        self.assertEqual(self.queued(), [])
        wait()
        relayed = [e["text"] for e in self.core.events[self.room] if e.get("stand_in")]
        self.assertEqual(len(relayed), 1)                                # 沒在房裡回話：整段代貼一次
        self.assertIn("指令跑完了", relayed[0])

    def test_interrupted_answer_is_not_a_failure(self):
        room = self.dm()
        self.core.post(USER, room, "寫一篇長的")
        wait = self.start(writing=True)
        self.core.post(USER, room, "改短一點")
        self.core.send_now(USER, "s-claude")
        wait()
        texts = [e.get("text") for e in self.core.events[room] if e["from"] != USER]
        self.assertEqual(texts, ["改答：改短一點"])
        self.assertNotIn("failed_after", [d["action"] for d in self.core.deliveries()])

    def test_run_ends_by_itself_when_nobody_presses(self):
        self.core.post("s-cx", self.room, "@主持 做 T1")
        self.start()()
        self.assertTrue(self.rows("closed"))
        self.assertEqual(len(self.rows("read")), 1)

    def test_run_started_before_the_restart_says_so(self):
        self.core.post(USER, self.dm(), "在嗎")
        self.core.send_now(USER, "s-claude")
        w = dispatch.HeadlessClaudeWorker("s-claude")
        with mock.patch.object(dispatch, "claude_running", return_value=True), \
                mock.patch.object(w, "hold", side_effect=lambda s: setattr(w, "stop", True)):
            w.run()
        self.assertFalse(self.view()["now"]["asked"])
        self.assertIn("重啟前", self.view()["now"]["why"])
        self.core.send_now(USER, "s-claude")                             # 再按就再試
        self.assertTrue(self.view()["now"]["asked"])


class ClosingTest(unittest.TestCase):
    """什麼時候關 stdin：關了它才會結束，太早關就不能再立刻送。"""

    def run_events(self, *events, busy=False):
        """假 claude 印完這些事件就等 stdin 關。在 result 當下看入口，之後才推進時鐘。"""
        code = "import sys\nsys.stdin.readline()\nprint(sys.argv[1], flush=True)\nsys.stdin.read()"
        proc = subprocess.Popen([sys.executable, "-c", code, "\n".join(map(json.dumps, events))], text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with proc, mock.patch.object(claude_run, "time") as clock:
            clock.time.return_value = 100
            run = claude_run.ClaudeRun(proc, "做事")
            results = run.results()
            try:
                self.assertEqual(next(results), self.RESULT)
                self.assertEqual(run.open, busy)
                if busy:
                    clock.time.return_value += claude_run.IDLE_CLOSE_BUSY - 1
                    run._tick()
                    self.assertTrue(run.open)
                    clock.time.return_value += 2
                    run._tick()
                    self.assertFalse(run.open)
                self.assertEqual(list(results), [])
            finally:
                results.close()
        self.assertEqual(proc.returncode, 0)
        return run

    RESULT = {"type": "result", "result": "好"}

    def test_closes_at_once_when_nothing_is_left(self):
        run = self.run_events(self.RESULT)
        self.assertFalse(run.send_now("晚了"))                            # 送不進去要說送不進去，不能當作送到

    def test_stays_open_for_background_work_but_not_forever(self):
        tasks = {"type": "system", "subtype": "background_tasks_changed", "tasks": [{"task_id": "b1"}]}
        self.run_events(tasks, self.RESULT, busy=True)

    def test_stays_open_for_its_own_wakeup(self):
        wake = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "ScheduleWakeup", "input": {"delaySeconds": 60, "reason": "看一下", "prompt": "x"}}]}}
        stop = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "ScheduleWakeup", "input": {"stop": True}}]}}
        run = claude_run.ClaudeRun.__new__(claude_run.ClaudeRun)
        run._tasks, run._wakeup, run._idle, run.open, closed = 0, 0.0, None, True, []
        run.close = lambda: closed.append(1)
        run._note(wake); run._note(self.RESULT)
        self.assertEqual(closed, [])
        run._note(stop); run._note(self.RESULT)
        self.assertEqual(closed, [1])


class CodexTest(Base):
    def deliver(self, blocked=False):
        sent = []

        def adapter(kind, sock, request):
            if request["method"] == "thread/state":
                return {"threadRuntimeStatus": {"type": "active"}}, None
            sent.append(request["method"])
            return {"turnId": "t1"}, None
        w = dispatch.Worker("s-cx")
        got = self.core.listen("s-cx", wait=0, triggers_only=True, consume=False)
        w.now, w.wait_turn = bool(got.get("now")), bool(got.get("wait_turn"))
        with mock.patch.object(dispatch, "locate", return_value=("cli", "/s", "x")), mock.patch.object(dispatch, "adapter", adapter), \
                mock.patch.object(dispatch.time, "sleep"), mock.patch.object(w, "hold"), \
                mock.patch.object(dispatch, "user_active", return_value=100), \
                mock.patch.object(dispatch, "edit_blocked", return_value=blocked):
            w.deliver(got["room_id"], got["events"])
        return sent

    def test_steers_without_waiting_for_the_running_turn(self):
        self.core.set_wait_turn(USER, "s-cx", True)
        self.core.post("s-claude", self.room, "@工人 停")
        self.assertEqual(self.deliver(), [])                             # 使用者正在跟它講話、又設了等這一輪：平常不插
        self.core.send_now(USER, "s-cx")
        self.assertEqual(self.deliver(), ["turn/steer"])
        self.assertEqual(self.queued(), [])

    def test_read_only_role_still_waits_and_says_why(self):
        self.core.post("s-claude", self.room, "@工人 停")
        self.core.send_now(USER, "s-cx")
        self.assertEqual(self.deliver(blocked=True), [])                 # 不能拿到一輪可以寫檔的
        self.assertIn("唯讀", self.view("s-cx")["now"]["why"])

    def test_pressing_wakes_a_waiting_worker(self):
        self.core.post("s-claude", self.room, "@工人 停")
        w = dispatch.Worker("s-cx")
        # 超過單次長輪詢的 30 秒：沒認出 now 就會再問一次，或自己 sleep。
        with mock.patch.object(dispatch, "call", wraps=dispatch.call) as call, \
                mock.patch.object(dispatch, "time", wraps=time) as clock:
            clock.sleep.return_value = None
            notified_by(self, self.core, lambda: w.hold(31), lambda: self.core.send_now(USER, "s-cx"))
        call.assert_called_once()
        clock.sleep.assert_not_called()


class RulesTest(Base):
    def test_window_says_why_not(self):
        self.core.set_windows(["s-claude"], ["s-claude"])
        self.core.post("s-cx", self.room, "@主持 看一下")
        now = self.view()["now"]
        self.assertFalse(now["can"])
        self.assertIn("直接打字", now["why"])
        with self.assertRaises(RoomError):
            self.core.send_now(USER, "s-claude")

    def test_window_in_the_shell_can(self):
        self.core.set_windows(["s-claude"], ["s-claude"], shells=["s-claude"])
        self.core.post(USER, self.room, "@主持 看一下")
        self.assertEqual(self.view()["now"], {"can": True, "why": "", "asked": False})
        self.assertEqual(self.core.send_now(USER, "s-claude"), {"asked": True})
        self.core.set_windows(["s-claude"], ["s-claude"])                    # 換成沒包外殼的視窗（或舊版轉送程式）
        self.assertIn("重開", self.view()["now"]["why"])

    def test_only_the_user_can_press(self):
        self.core.post(USER, self.room, "@主持 看一下")
        for who in ("s-cx", "s-claude", ""):
            with self.assertRaises(RoomError):
                self.core.send_now(who, "s-claude")

    def test_nothing_waiting_and_offline(self):
        self.assertEqual(self.core.send_now(USER, "s-claude"), {"asked": False})
        self.core.post(USER, self.room, "@主持 看一下")
        self.core.set_off(USER, "s-claude", True)
        self.assertIsNone(self.view()["now"])
        self.assertEqual(self.queued(), [])


class WindowTest(Base):
    """開著視窗的 Claude：該由房間打進去的，從輸入外殼打一句短的，內容由它的 hook 附上。"""

    def setUp(self):
        super().setUp()
        self.core.set_windows(["s-claude"], ["s-claude"], shells=["s-claude"])
        self.status, self.hook, self.why, self.reply, self.collects = "busy", False, "", {"ok": True, "sent": True}, True
        self.typed = []
        for target, name, value in (
                (dispatch, "window_status", lambda s: self.status), (dispatch, "hook_waiting", lambda s: self.hook),
                (dispatch, "shell_windows", lambda: {"s-claude": 42}), (dispatch.ptyshell, "ask", self.ask),
                (dispatch, "SHELL_GRACE", 0.2)):
            p = mock.patch.object(target, name, value)
            p.start(); self.addCleanup(p.stop)
        self.worker = dispatch.ClaudeWorker("s-claude")

    def ask(self, pid, request, timeout=0):
        self.assertEqual(pid, 42)
        if request["op"] == "state":
            return {"ok": True, "why": self.why}
        self.typed.append(request["text"])
        if self.collects:                                    # 視窗的 UserPromptSubmit hook：附上訊息，算收到
            self.core.listen("s-claude", wait=0)
        return self.reply

    def go(self):
        return self.worker.type_in(self.core.listen("s-claude", wait=0, triggers_only=True, consume=False))

    def test_send_now_types_a_short_marked_line(self):
        self.core.post(USER, self.dm(), "第一行\n第二行\n" + "很長" * 500)
        self.assertFalse(self.go())                          # 沒按：照舊等 hook
        self.core.send_now(USER, "s-claude")
        self.assertTrue(self.go())
        self.assertEqual(len(self.typed), 1)
        self.assertTrue(self.typed[0].startswith(dispatch.REOPEN_MARK))
        self.assertLess(len(self.typed[0]), dispatch.ptyshell.TEXT_MAX)
        self.assertNotIn("第一行", self.typed[0])
        self.assertFalse(self.view()["now"]["asked"])

    def test_half_typed_line_is_left_alone_and_says_why(self):
        self.core.post("s-cx", self.room, "@主持 看一下")
        self.core.send_now(USER, "s-claude")
        for self.why, text in (("draft", "打到一半"), ("no_box", "權限詢問"), ("typing", "正在那個視窗打字")):
            self.core.send_now(USER, "s-claude")
            self.assertFalse(self.go())
            self.assertIn(text, self.view()["now"]["why"])
        self.why, self.reply, self.collects = "", {"ok": False, "sent": False, "why": "draft"}, False
        self.core.send_now(USER, "s-claude")
        self.assertFalse(self.go())                          # 看完到送出之間他剛好開始打字
        self.assertIn("打到一半", self.view()["now"]["why"])
        self.assertEqual([e["text"] for e in self.core.listen("s-claude", wait=0)["events"] if e["type"] == "post"], ["@主持 看一下"])

    def test_private_message_after_escape(self):
        """他按 Esc 打斷：視窗閒著、Stop hook 沒觸發，沒有人在等。"""
        self.status = "idle"
        self.core.post(USER, self.dm(), "在嗎")
        self.assertFalse(self.go())                          # 先等一下：一輪剛做完時 hook 正要起來
        time.sleep(0.25)
        self.assertTrue(self.go())
        self.assertEqual(len(self.typed), 1)

    def test_leaves_it_to_the_hook_otherwise(self):
        self.core.post(USER, self.dm(), "在嗎")
        for self.status, self.hook in (("busy", False), ("idle", True), (None, False)):
            for _ in range(2):
                self.assertFalse(self.go())
                time.sleep(0.25)
        self.assertEqual(self.typed, [])

    def test_room_messages_do_not_restart_what_he_stopped(self):
        self.status = "idle"
        self.core.post("s-cx", self.room, "@主持 看一下")
        for _ in range(2):
            self.assertFalse(self.go())
            time.sleep(0.25)
        self.assertEqual(self.typed, [])

    def test_room_messages_wake_a_window_whose_turn_died_on_an_api_error(self):
        """一輪被網路打斷（API 出錯結束）不是他按停的：Stop hook 沒跑、沒人在等，房間照常從外殼叫醒它（2026-12-30）。"""
        self.status = "idle"
        self.core.post("s-cx", self.room, "@主持 看一下")
        with mock.patch.object(dispatch, "ended_on_api_error", return_value=True):
            self.assertFalse(self.go())                      # 先等一下：一輪剛做完時 hook 正要起來
            time.sleep(0.25)
            self.assertTrue(self.go())
        self.assertEqual(len(self.typed), 1)

    def test_ended_on_api_error_reads_the_last_turn(self):
        def rows(*items):
            path = Path(self.tmp) / "t.jsonl"
            path.write_text("\n".join(json.dumps(r) for r in items) + "\n")
            return [str(path), self.tmp]
        user = {"type": "user", "message": {"content": "繼續"}}
        tool = {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}}
        error = {"type": "assistant", "isApiErrorMessage": True, "message": {"content": [{"type": "text", "text": "API Error"}]}}
        fine = {"type": "assistant", "message": {"content": [{"type": "text", "text": "好"}]}}
        for items, want in (((user, tool, error), True), ((user, fine), False), ((error, user), False), ((), False)):
            with mock.patch.object(dispatch, "claude_transcript_path", return_value=rows(*items) if items else None):
                self.assertEqual(dispatch.ended_on_api_error("s-claude"), want, items)

    def test_types_only_once_when_the_hook_does_not_collect(self):
        self.collects = False
        self.core.post(USER, self.dm(), "在嗎")
        self.core.send_now(USER, "s-claude")
        with mock.patch.object(dispatch.time, "sleep"), mock.patch.object(dispatch.time, "time", side_effect=itertools.count(time.time())):
            self.assertFalse(self.go())
            self.assertFalse(self.go())
        self.assertEqual(len(self.typed), 1)
        self.assertIn("hook 沒有來收", self.view()["now"]["why"])


class FindWindowTest(unittest.TestCase):
    def test_follows_the_conversation_the_window_is_showing_now(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "sessions").mkdir()
            info = Path(tmp) / "sessions" / f"{os.getpid()}.json"
            (Path(tmp) / f"{info.stem}.sock").touch()
            (Path(tmp) / "999999999.sock").touch()                           # 當掉時留下的
            with mock.patch.object(dispatch.ptyshell, "folder", return_value=tmp), mock.patch.object(dispatch, "claude_homes", return_value=[tmp]):
                info.write_text(json.dumps({"pid": int(info.stem), "sessionId": "舊的"}))
                self.assertEqual(dispatch.shell_windows(), {"舊的": int(info.stem)})
                info.write_text(json.dumps({"pid": int(info.stem), "sessionId": "clear 之後"}))
                self.assertEqual(dispatch.shell_windows(), {"clear 之後": int(info.stem)})
