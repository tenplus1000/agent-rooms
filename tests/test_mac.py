"""macOS：沒有 /proc 時改問 ps／lsof；開視窗用「終端機」；轉送程式順便開本機小幫手。"""
import json
import os
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from rooms import dispatch, local, procs


def fake_run(table):
    """依指令回固定輸出：table 的 key 是指令開頭（tuple）。"""
    def run(cmd, **kw):
        for head, out in table.items():
            if tuple(cmd[:len(head)]) == head:
                return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
    return run


class MacProcs(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(procs, "LINUX", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_args_start_parent_from_ps(self):
        table = {("ps", "-p", "42", "-o", "args="): "/usr/local/bin/claude --resume s-1\n",
                 ("ps", "-p", "42", "-o", "lstart="): "Thu Dec 10 12:00:00 2026\n",
                 ("ps", "-p", "42", "-o", "ppid="): "  7\n"}
        with mock.patch("subprocess.run", side_effect=fake_run(table)):
            self.assertEqual(procs.args(42), ["/usr/local/bin/claude", "--resume", "s-1"])
            self.assertEqual(procs.start_time(42), "Thu Dec 10 12:00:00 2026")
            self.assertEqual(procs.parent(42), 7)
            self.assertIsNone(procs.args(43))
            self.assertIsNone(procs.environ(42))

    def test_all_args_and_holding(self):
        table = {("ps", "-axww"): "  1 /sbin/launchd\n 42 /usr/local/bin/claude --resume s-1\n",
                 ("lsof",): "p42\nfcwd\nn/Users/a/.codex/sessions/rollout-th-9.jsonl\np50\nn/tmp/x\n"}
        with mock.patch("subprocess.run", side_effect=fake_run(table)):
            self.assertIn((42, ["/usr/local/bin/claude", "--resume", "s-1"]), list(procs.all_args()))
            self.assertEqual(procs.holding("th-9"), [42])

    def test_claude_alive_without_proc(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "sessions").mkdir()
            # macOS 的 procStart 跟 ps 的格式不同：pid 還在就算開著
            (home / "sessions" / "1.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": "s-1", "procStart": "1765"}))
            with mock.patch.object(dispatch, "claude_homes", return_value=[str(home)]), \
                    mock.patch("subprocess.run", side_effect=fake_run({})):
                self.assertTrue(dispatch.claude_alive("s-1"))
                self.assertFalse(dispatch.claude_alive("s-2"))


class MacWindow(unittest.TestCase):
    def test_launch_uses_terminal(self):
        with mock.patch.object(dispatch, "CLAUDE_OPEN", ""), \
                mock.patch.object(dispatch.sys, "platform", "darwin"), \
                mock.patch("subprocess.Popen") as popen:
            self.assertIsNone(dispatch.launch_window("/Users/a b/reopen.sh", '標"1'))
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[0], "osascript")
        script = "\n".join(cmd)
        self.assertIn('do script "exec /bin/bash -l \'/Users/a b/reopen.sh\'"', script)
        self.assertIn('set custom title of t to "標\\"1"', script)

    def test_custom_command_still_wins(self):
        with mock.patch.object(dispatch, "CLAUDE_OPEN", "echo {script} {title}"), \
                mock.patch.object(dispatch.sys, "platform", "darwin"), \
                mock.patch("subprocess.Popen") as popen:
            dispatch.launch_window("/x.sh", "n")
        self.assertEqual(popen.call_args.args[0], "echo /x.sh n")


class LocalHelperStartsWithDispatcher(unittest.TestCase):
    def test_really_answers(self):
        import time
        import urllib.request
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            free = s.getsockname()[1]
        with mock.patch.object(local, "PORT", free), mock.patch.object(dispatch, "log"), \
                mock.patch("rooms.keyswitch.background"):
            dispatch.start_local_helper()
            req = urllib.request.Request(f"http://127.0.0.1:{free}/local/caps",
                                         headers={"Origin": "http://127.0.0.1:8775", "X-Rooms-Local": "1"})
            for _ in range(50):
                try:
                    got = json.loads(urllib.request.urlopen(req, timeout=2).read())
                    break
                except OSError:
                    time.sleep(0.05)
        self.assertTrue(got["open"])

    def test_starts_when_port_free(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            free = s.getsockname()[1]
        with mock.patch.object(local, "PORT", free), mock.patch.object(local, "serve") as serve, \
                mock.patch.object(dispatch, "log"):
            dispatch.start_local_helper()
            for _ in range(50):
                if serve.called:
                    break
                import time
                time.sleep(0.02)
        serve.assert_called_once_with(free)

    def test_skips_when_already_running(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen(1)
            busy = s.getsockname()[1]
            with mock.patch.object(local, "PORT", busy), mock.patch.object(local, "serve") as serve, \
                    mock.patch.object(dispatch, "log"):
                dispatch.start_local_helper()
        serve.assert_not_called()

    def test_off_when_port_zero(self):
        with mock.patch.object(local, "PORT", 0), mock.patch.object(local, "serve") as serve:
            dispatch.start_local_helper()
        serve.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class OpenFolder(unittest.TestCase):
    """房間資料夾按鈕：各系統用自己的檔案管理員打開。"""
    def test_command_per_platform(self):
        from rooms import local
        self.assertEqual(local.folder_command("/d/files/R8", "darwin"), ["open", "/d/files/R8"])
        self.assertEqual(local.folder_command("/d/files/R8", "linux", wsl=False), ["xdg-open", "/d/files/R8"])
        self.assertEqual(local.folder_command("C:/d/files/R8", "win32")[0], "explorer")
        with mock.patch.object(local.shutil, "which", return_value=None), \
                mock.patch.object(local.subprocess, "run", side_effect=OSError):
            self.assertTrue(local.windows_explorer().endswith("explorer.exe"))     # 系統服務的 PATH 沒有 Windows 資料夾也找得到
            self.assertTrue(local.windows_explorer().startswith("/"))
        with mock.patch("subprocess.run", return_value=mock.Mock(stdout="\\\\wsl$\\Ubuntu\\d\\files\\R8\n")), \
                mock.patch.object(local, "windows_explorer", return_value="/mnt/c/Windows/explorer.exe"):
            self.assertEqual(local.folder_command("/d/files/R8", "linux", wsl=True),
                             ["/mnt/c/Windows/explorer.exe", "\\\\wsl$\\Ubuntu\\d\\files\\R8"])

    def test_creates_folder_and_rejects_bad_room(self):
        import tempfile
        from rooms import local
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"ROOMS_DATA_DIR": tmp}), \
                mock.patch("rooms.local.folder_command", side_effect=lambda p: ["xdg-open", str(p)]), \
                mock.patch("rooms.local.shutil.which", return_value="/usr/bin/x"), \
                mock.patch("rooms.local.subprocess.Popen") as popen:
            got = local.open_folder("R8")
            self.assertTrue(got["opened"])
            self.assertTrue(os.path.isdir(os.path.join(tmp, "files", "R8")))
            self.assertTrue(popen.called)
            with self.assertRaises(ValueError):
                local.open_folder("../etc")
