"""Windows 版 Claude 的接線：contrib/win_bridge.py 換路徑，contrib/add-room-hooks.py 補 Windows 那份 settings.json。"""
import contextlib
import importlib.util
import io
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from rooms import isolate, paths

BRIDGE = isolate.ROOT / "contrib" / "win_bridge.py"
_spec = importlib.util.spec_from_file_location("win_bridge", BRIDGE)
bridge = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bridge)


def wslpath(cmd, **kw):
    path = cmd[-1]
    return subprocess.CompletedProcess(cmd, 0, stdout=f"/mnt/{path[0].lower()}{path[2:]}\n".replace("\\", "/"), stderr="")


class BridgeTest(unittest.TestCase):
    def convert(self, payload):
        with mock.patch.object(bridge.subprocess, "run", side_effect=wslpath):
            return json.loads(bridge.convert(json.dumps(payload)))

    def test_the_path_fields_are_converted(self):
        got = self.convert({"session_id": "s", "cwd": "D:\\my work", "transcript_path": "C:\\Users\\a\\.claude\\p\\s.jsonl",
                            "agent_transcript_path": "C:/Users/a/x.jsonl"})
        self.assertEqual(got, {"session_id": "s", "cwd": "/mnt/d/my work", "transcript_path": "/mnt/c/Users/a/.claude/p/s.jsonl",
                               "agent_transcript_path": "/mnt/c/Users/a/x.jsonl"})

    def test_everything_else_is_left_alone(self):
        same = {"cwd": "/mnt/c/x", "transcript_path": None, "prompt": "看 C:\\Users\\a 這個檔", "tool_input": {"file_path": "C:\\a.txt"}}
        self.assertEqual(self.convert(same), same)

    def test_unreadable_input_or_a_failing_wslpath_passes_through(self):
        self.assertEqual(bridge.convert("不是 JSON"), "不是 JSON")
        self.assertEqual(bridge.convert("3"), "3")
        self.assertEqual(bridge.convert(""), "{}")
        raw = json.dumps({"cwd": "C:\\x"})
        with mock.patch.object(bridge.subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(bridge.convert(raw), raw)

    def test_input_output_and_exit_code_go_straight_through(self):
        echo = "import sys; d = sys.stdin.buffer.read(); sys.stdout.buffer.write(d); sys.exit(2)"
        raw = b'{"cwd": "/w", "prompt": "\xe4\xbd\xa0 \\ud83d"}'               # 中文，加上被切一半的表情符號
        got = subprocess.run([sys.executable, str(BRIDGE), sys.executable, "-c", echo], input=raw, capture_output=True)
        self.assertEqual((got.returncode, json.loads(got.stdout)), (2, json.loads(raw)))


class WindowsInstallTest(unittest.TestCase):
    NEW = (f"wsl.exe -d Ubuntu-24.04 -- python3 {isolate.shlex.quote('/' + str(BRIDGE))} "
           f"{isolate.shlex.quote('/' + str(isolate.ROOT / 'bin' / 'room'))} hook; exit $LASTEXITCODE")
    OLD = f"MSYS_NO_PATHCONV=1 wsl.exe -d Ubuntu-24.04 -- python3 {isolate.shlex.quote(str(BRIDGE))} {isolate.command()}"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home, self.win = Path(tmp.name, "home"), Path(tmp.name, "win")
        self.home.mkdir()
        (self.win / ".claude").mkdir(parents=True)
        self.settings = self.win / ".claude" / "settings.json"
        self.bak = Path(str(self.settings) + ".bak")

    def run_it(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}), mock.patch.object(paths, "windows_home", lambda: self.win), \
                mock.patch.object(paths, "wsl_distro", lambda: "Ubuntu-24.04"), contextlib.redirect_stdout(out):
            runpy.run_path(str(isolate.ROOT / "contrib" / "add-room-hooks.py"))
        return out.getvalue()

    def commands(self):
        hooks = json.loads(self.settings.read_text(encoding="utf-8"))["hooks"]
        got = {event: [h["command"] for g in groups for h in g["hooks"]] for event, groups in hooks.items()}
        self.assertEqual(got["PreToolUse"].pop(), isolate._lock_command(self.settings.parent))       # 後備鎖，見 test_win_claude
        return got

    def test_without_an_existing_line_it_writes_its_own(self):
        before = json.dumps({"model": "opus", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "別的"}]}]}}, ensure_ascii=False)
        self.settings.write_text(before, encoding="utf-8")
        self.run_it()
        self.assertEqual(self.commands(), {e: (["別的"] if e == "Stop" else []) + [self.NEW] for e in isolate.EVENTS})
        self.assertEqual(json.loads(self.settings.read_text(encoding="utf-8"))["model"], "opus")
        self.assertEqual(self.bak.read_text(encoding="utf-8"), before)

    def test_a_second_run_changes_nothing(self):
        self.run_it()                                        # 還沒有 settings.json 也會建一份
        first = self.settings.read_text(encoding="utf-8")
        self.run_it()
        self.assertEqual(self.settings.read_text(encoding="utf-8"), first)
        self.assertFalse(self.bak.exists())

    def test_an_existing_line_is_kept_and_copied(self):
        old = f"MSYS_NO_PATHCONV=1 wsl.exe -d Ubuntu -- python3 /home/u/.claude/hooks/win_bridge.py {isolate.ROOT / 'bin' / 'room'} hook"
        self.settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": old, "timeout": isolate.WAIT}]}]}}))
        self.run_it()
        self.assertEqual(self.commands(), {e: [old] for e in isolate.EVENTS})

    def test_the_line_we_used_to_write_is_replaced(self):
        """以前寫的那一行 PowerShell 看不懂：沒裝 Git for Windows 的電腦，hook 全部失敗。再跑一次就換掉，等待時間和別的 hook 留著。"""
        entry = {"type": "command", "command": self.OLD, "timeout": isolate.WAIT, "asyncRewake": True}
        self.settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "other"}, entry]}]}}))
        self.assertIn("換成新的寫法", self.run_it())
        self.assertEqual(self.commands(), {e: (["other"] if e == "Stop" else []) + [self.NEW] for e in isolate.EVENTS})
        kept = json.loads(self.settings.read_text(encoding="utf-8"))["hooks"]["Stop"][0]["hooks"][1]
        self.assertEqual(kept, dict(entry, command=self.NEW))
        self.assertNotIn("換成新的寫法", self.run_it())

    def test_bash_keeps_the_exit_code(self):
        """結尾的 exit $LASTEXITCODE 在 Git Bash 裡要交出前一條的結束代碼（Stop hook 用 2 叫醒對話）。"""
        for code in (0, 2):
            self.assertEqual(subprocess.run(["bash", "-c", f"(exit {code})" + self.NEW[self.NEW.index(";"):]]).returncode, code)

    def test_no_claude_on_windows_means_nothing_is_written(self):
        (self.win / ".claude").rmdir()
        self.run_it()
        self.assertEqual(list(self.win.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
