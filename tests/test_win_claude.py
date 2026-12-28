"""Windows 版 Claude 收朋友的信：從 WSL 認出它的視窗、Windows 那邊的後備鎖。真的 claude.exe 用 tests/friends_windows_check.py 驗。"""
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from rooms import cli, dispatch, isolate, paths, perms, win_claude
from rooms.friends import turn
from tests.platforms import covers, simulate


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home, self.data = self.root / "John Doe" / ".claude", self.root / "data"
        (self.home / "sessions").mkdir(parents=True)
        (self.data / "friends" / "turns").mkdir(parents=True)
        self.window = win_claude.Window(str(self.home), "s1")

    def register(self, pid=7, **more):
        info = dict(dict(pid=pid, sessionId="s1", status="idle", procStart="134429264730448818", entrypoint="cli", updatedAt=pid), **more)
        (self.home / "sessions" / f"{pid}.json").write_text(json.dumps(info))


class WindowTest(Base):
    def test_only_a_transcript_on_a_windows_drive_counts(self):
        path = "/mnt/c/Users/John Doe/.claude/projects/C--w/s1.jsonl"
        self.assertEqual(win_claude.home_of({"transcript_path": path}), "/mnt/c/Users/John Doe/.claude")
        for other in ("/home/a/.claude/projects/w/s1.jsonl", "", None, "C:\\x\\projects\\w\\s.jsonl"):
            self.assertEqual(win_claude.home_of({"transcript_path": other}), "")

    def test_the_latest_file_of_this_conversation_is_used(self):
        self.assertFalse(self.window.closed())                  # 還沒寫登記檔：不算關了
        self.register(5, status="idle")                         # 強制結束留下的舊檔
        self.register(9, status="busy")
        self.register(11, sessionId="別的", status="idle")
        self.assertEqual((self.window.status(), self.window.closed()), ("busy", False))
        for path in (self.home / "sessions").glob("*.json"):
            path.unlink()
        self.assertTrue(self.window.closed())

    def test_a_half_written_file_is_not_a_closed_window(self):
        self.register()
        self.window.info()
        (self.home / "sessions" / "7.json").write_text('{"pid": 7')
        with mock.patch.object(win_claude.time, "sleep", lambda s: self.register()):
            self.assertFalse(self.window.closed())

    def test_program_calls_are_told_apart(self):
        self.register(entrypoint="sdk-cli")
        payload = {"transcript_path": "/mnt/c/U/.claude/projects/w/s1.jsonl", "session_id": "s1", "prompt": "可以"}
        with mock.patch.object(win_claude, "home_of", lambda p: str(self.home)), mock.patch.dict(os.environ, CLAUDE_CODE_ENTRYPOINT=""):
            self.assertFalse(cli.typed_in_window(payload))      # claude -p --resume 送的字不能解鎖
            self.register(entrypoint="claude-desktop")
            self.assertTrue(cli.typed_in_window(payload))

    def test_windows_is_asked_whether_the_program_is_still_there(self):
        self.register()
        def asked(out):
            done = subprocess.CompletedProcess([], 0, stdout=out)
            with mock.patch.object(win_claude.subprocess, "run", return_value=done):
                return self.window.running()
        self.assertIs(asked("134429264730448818\r\n"), True)
        self.assertIs(asked("134429264730440000\r\n"), False)       # pid 被別的程式重用
        self.assertIs(asked("gone\r\n"), False)
        self.assertIs(asked("claude\r\n"), True)                    # 系統管理員開的，讀不到啟動時間
        self.assertIsNone(asked(""))
        with mock.patch.object(win_claude.subprocess, "run", side_effect=OSError):
            self.assertIsNone(self.window.running())


class LockTest(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(paths, "wsl_distro", lambda: "Ubuntu-24.04"))
        self.settings = self.home / "settings.json"

    def test_letters_need_the_lock_on_the_windows_side(self):
        locks = lambda: isolate.windows_locks_tools(self.home)
        isolate.add_hooks(self.settings, isolate.windows_command())
        self.assertFalse(locks(), "平常那條 hook 逾時就放行，不算")
        self.assertIn("後備鎖", isolate.add_windows_hooks(self.settings))
        self.assertTrue(locks())
        self.assertIn("都已經在了", isolate.add_windows_hooks(self.settings))
        script = self.home / isolate.LOCK_SCRIPT
        text = script.read_bytes()
        script.write_bytes(text + b"rem\r\n")
        self.assertFalse(locks(), "舊版的 .cmd")
        isolate.add_windows_hooks(self.settings)
        self.assertEqual((script.read_bytes(), locks()), (text, True))
        good = json.loads(self.settings.read_text())
        for change in (lambda d, h: d.update(disableAllHooks=True), lambda d, h: h.update(timeout=5), lambda d, h: h.update({"async": True}),
                       lambda d, h: d["hooks"]["PreToolUse"][0].update(matcher="Bash")):
            data = json.loads(json.dumps(good))
            change(data, next(h for h in data["hooks"]["PreToolUse"][0]["hooks"] if isolate.LOCK_SCRIPT in h["command"]))
            self.settings.write_text(json.dumps(data))
            self.assertFalse(locks())
        script.unlink()
        self.settings.write_text(json.dumps(good))
        self.assertFalse(locks())

    def test_an_old_line_is_replaced_not_doubled(self):
        old = {"type": "command", "command": f'cmd.exe /V:OFF/C "C:\\old\\{isolate.LOCK_SCRIPT}"; exit $LASTEXITCODE', "timeout": 60}
        self.settings.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [old]}, {"hooks": [{"command": "別的"}]}]}}))
        isolate.add_windows_hooks(self.settings)
        lines = [h["command"] for g in json.loads(self.settings.read_text())["hooks"]["PreToolUse"] for h in g["hooks"]]
        self.assertEqual([c for c in lines if isolate.LOCK_SCRIPT in c], [isolate._lock_command(self.home)])
        self.assertIn("別的", lines)

    def test_the_script_is_plain_ascii_whatever_the_repo_is_called(self):
        """cmd 用系統的編碼讀 .cmd：路徑有中文時照寫會變亂碼，WSL 就找不到程式。"""
        with mock.patch.object(isolate, "ROOT", Path("/home/小安/100% $x/rooms")):
            text = isolate._lock_script()
        text.encode("ascii")
        self.assertIn("\\u5c0f\\u5b89/100%% \\x24x/rooms", text)
        code = text.split('python3 -c "')[1].split('"\r\n')[0].replace("%%", "%")
        seen = []
        with mock.patch.object(os, "execvp", lambda name, words: seen.append(words)):
            exec(code)
        self.assertEqual(seen, [["python3", "/home/小安/100% $x/rooms/contrib/win_bridge.py", "/home/小安/100% $x/rooms/bin/room", "hook"]])

    def test_the_mark_comes_and_goes_with_the_lock(self):
        mark = self.home / win_claude.LOCKS / "s1"
        self.assertTrue(win_claude.hold(self.data, self.home, "s1"))
        self.assertTrue(mark.exists())
        self.assertEqual(win_claude.of_letter(self.data, "s1").home, str(self.home))
        win_claude.release("/別套房間", self.home, "s1")
        self.assertTrue(mark.exists(), "別套房間放的不拿")
        payload = {"hook_event_name": "PreToolUse", "session_id": "s1", "tool_name": "Read", "tool_input": {},
                   "transcript_path": "/mnt/c/U/.claude/projects/w/s1.jsonl"}
        guard = turn.folder(self.data) / "s1.guard"
        turn.write(guard, {"id": "1", "read": True})
        def hook():
            with mock.patch.object(win_claude, "home_of", lambda p: str(self.home)), mock.patch.dict(os.environ, ROOMS_DATA_DIR=str(self.data)), \
                    mock.patch("sys.stdin", io.StringIO(json.dumps(payload))):
                cli.hook()
        hook()
        self.assertTrue(mark.exists(), "還鎖著")
        guard.unlink()
        hook()
        self.assertFalse(mark.parent.exists())
        self.assertIsNone(win_claude.of_letter(self.data, "s1"))
        self.assertFalse(win_claude.hold(self.data, self.root / "沒有這個資料夾", "s1"))


class EverySystem(Base):
    """只有 WSL 會用到；在別的系統上被叫到也要好好回答，不能出錯。"""
    @covers("rooms.isolate._lock_command", os="wsl")
    def test_lock_command_on_wsl(self):
        with simulate("wsl"), mock.patch.object(isolate.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="C:\\Users\\John Doe\\x.cmd\n")):
            self.assertEqual(isolate._lock_command("/mnt/c/Users/John Doe"), 'cmd.exe /V:OFF/C "C:\\Users\\John Doe\\x.cmd"; exit $LASTEXITCODE')

    @covers("rooms.isolate._lock_command", os=("linux", "darwin"))
    def test_lock_command_without_wslpath(self):
        for system in ("linux", "darwin"):
            with simulate(system), mock.patch.object(isolate.subprocess, "run", side_effect=FileNotFoundError):
                self.assertIn(isolate.LOCK_SCRIPT, isolate._lock_command("/x"))

    @covers("rooms.win_claude.Window.running", os="wsl")
    def test_running_on_wsl(self):
        self.register()
        with simulate("wsl"), mock.patch.object(win_claude.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="gone")) as run:
            self.assertIs(self.window.running(), False)
        self.assertIn("Get-Process -Id 7 ", run.call_args[0][0][-1])

    @covers("rooms.win_claude.Window.running", os=("linux", "darwin"))
    def test_running_without_powershell(self):
        self.register()
        for system in ("linux", "darwin"):
            with simulate(system), mock.patch.object(win_claude.subprocess, "run", side_effect=FileNotFoundError):
                self.assertIsNone(self.window.running())


class ReadTest(unittest.TestCase):
    def test_reading_stays_on_this_computer(self):
        read = lambda tool, **given: perms.tool_verdict(tool, given, {"tools": "read"})
        for path in (r"\\evil\share\x", "//evil/share/x", r"/\evil\x", r"\\?\UNC\evil\x", r"\??\UNC\evil\x", r" \\evil\x", r"\\wsl.localhost@80\x"):
            self.assertIn("網路位置", read("Read", file_path=path) or "", path)
            self.assertIn("網路位置", read("Grep", path=path, pattern="x") or "", path)
            self.assertIn("網路位置", read("Glob", pattern=path) or "", path)
        for path in (r"C:\Users\a\x", "/home/a/x", r"\\wsl.localhost\Ubuntu\home", r"\\wsl$\Ubuntu\x", "x//y"):
            self.assertIsNone(read("Read", file_path=path), path)
        self.assertIsNone(read("Grep", pattern="// 註解", path="src"))


class WaitingHookTest(Base):
    """等房間的 hook 在 Windows 視窗上：什麼時候要信、什麼時候拿、什麼時候走。"""
    def wait(self, running=True, locks=True, busy_at_take=False, **letter):
        calls, posted = [], []
        self.register(**letter)
        def call(method, path, *a, **given):
            calls.append((path, given))
            if path == "/api/listen":
                if len([c for c in calls if c[0] == path]) > 3:
                    raise KeyboardInterrupt                     # 測試到此為止
                return {"events": [], "room_id": "R1", **({"letter": True} if given["letters"] else {})}
            if path == "/api/letters/take":
                return None if given["busy"] else {"text": "信", "room_id": "D1", "seq": 1}
        def asked(window):
            if busy_at_take:
                self.register(status="busy")
            return running
        stop = SystemExit("gone")
        with mock.patch.object(cli, "call", call), mock.patch.object(cli, "_quick", lambda m, p, q, b=None: posted.append(b)), \
                mock.patch.object(cli, "claude_parent", lambda: None), mock.patch.object(cli.signal, "signal"), mock.patch.object(cli, "wait_log"), \
                mock.patch.object(cli, "mark_woke"), mock.patch.object(cli.time, "sleep"), mock.patch.object(cli.os, "_exit", side_effect=stop), \
                mock.patch.object(win_claude.Window, "running", asked), mock.patch.object(isolate, "windows_locks_tools", lambda h: locks), \
                mock.patch.dict(os.environ, ROOMS_DATA_DIR=str(self.data)), mock.patch("sys.stderr", io.StringIO()) as err:
            try:
                end = cli.rewake("s1", window=self.window)
            except (SystemExit, KeyboardInterrupt) as stopped:
                end = stopped
        self.addCleanup(lambda: Path(tempfile.gettempdir(), "agent-rooms-wait-s1").unlink(missing_ok=True))
        return end, [p for p, _ in calls], [b["why"] for b in posted], err.getvalue()

    def mark(self):
        return (self.home / win_claude.LOCKS / "s1").exists()

    def test_an_idle_window_takes_the_letter_with_the_windows_lock_on(self):
        end, _, why, text = self.wait()
        self.assertEqual((end.code, why, text, self.mark()), (2, [], "信\n", True))

    def test_a_window_that_was_killed_takes_nothing(self):
        end, paths_, _, text = self.wait(running=False)
        self.assertEqual((str(end), text, self.mark()), ("gone", "", False))
        self.assertNotIn("/api/letters/take", paths_)

    def test_a_window_that_turned_busy_leaves_no_mark(self):
        end, _, why, text = self.wait(busy_at_take=True)
        self.assertEqual((type(end), why, text, self.mark()), (KeyboardInterrupt, [], "", False))

    def test_what_cannot_be_locked_or_checked_gets_no_letter_and_says_why(self):
        for given, said in ((dict(locks=False), "add-room-hooks.py"), (dict(running=None), "WSL 跑不了 Windows 程式"), (dict(status=None), "看不出它閒不閒")):
            end, _, why, text = self.wait(**given)
            self.assertEqual((type(end), text, self.mark(), len(why)), (KeyboardInterrupt, "", False, 1), given)
            self.assertIn(said, why[0])
        with mock.patch.object(win_claude, "hold", lambda *a: False):
            self.assertIn("沒辦法在 Windows 那邊鎖住", self.wait()[2][0])

    def test_program_calls_do_not_wait(self):
        end, paths_, _, _ = self.wait(entrypoint="sdk-cli")
        self.assertEqual((end, paths_), (None, []))


class DispatcherTest(Base):
    def test_a_running_windows_turn_is_not_taken_for_a_lost_one(self):
        self.enterContext(mock.patch.dict(os.environ, ROOMS_DATA_DIR=str(self.data)))
        self.addCleanup(dispatch._windows_seen.clear)
        self.assertFalse(dispatch.windows_reading("s1", 1000))
        win_claude.hold(self.data, self.home, "s1")
        self.register(status="busy")
        asked = []
        with mock.patch.object(win_claude.Window, "running", lambda w: asked.append(1) or True):
            self.assertTrue(dispatch.windows_reading("s1", 1000))
            self.assertTrue(dispatch.windows_reading("s1", 1003))
            self.assertEqual(len(asked), 1)
        with mock.patch.object(win_claude.Window, "running", lambda w: False):          # 讀到一半被強制結束，檔還寫著 busy
            self.assertFalse(dispatch.windows_reading("s1", 1000 + dispatch.WINDOWS_ASK))
        self.register(status="idle")
        self.assertFalse(dispatch.windows_reading("s1", 1000))


if __name__ == "__main__":
    unittest.main()
