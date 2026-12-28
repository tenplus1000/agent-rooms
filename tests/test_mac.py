"""macOS：沒有 /proc 時改問 ps／lsof；開視窗用「終端機」；轉送程式順便開本機小幫手。"""
import json
import os
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from rooms import dispatch, local, procs
from tests.platforms import covers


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
                mock.patch.object(dispatch.paths, "system", lambda: "darwin"), \
                mock.patch("subprocess.Popen") as popen:
            self.assertIsNone(dispatch.launch_window("/Users/a b/reopen.sh", '標"1'))
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[0], "osascript")
        script = "\n".join(cmd)
        self.assertIn('do script "exec /bin/bash -l \'/Users/a b/reopen.sh\'"', script)
        self.assertIn('set custom title of t to "標\\"1"', script)

    def test_custom_command_still_wins(self):
        with mock.patch.object(dispatch, "CLAUDE_OPEN", "echo {script} {title}"), \
                mock.patch.object(dispatch.paths, "system", lambda: "darwin"), \
                mock.patch("subprocess.Popen") as popen:
            dispatch.launch_window("/x.sh", "n")
        self.assertEqual(popen.call_args.args[0], "echo /x.sh n")


class LocalHelperStartsWithDispatcher(unittest.TestCase):
    """沒有 systemd 服務的電腦（macOS）：轉送程式順便開小幫手。有服務時交給服務，見 test_systems。"""
    def setUp(self):
        p = mock.patch.object(dispatch, "local_service_installed", return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def test_really_answers(self):
        import urllib.request
        ready = threading.Event()
        # 先綁住埠，等轉送程式探測完、小幫手真的啟動才開始 listen。
        with local.ThreadingHTTPServer(("127.0.0.1", 0), local.Handler, bind_and_activate=False) as server:
            server.server_bind()

            def activate(address, handler):
                server.server_activate()
                ready.set()
                return server

            with mock.patch.object(local, "PORT", server.server_port), mock.patch.object(dispatch, "log"), \
                    mock.patch.object(local, "ThreadingHTTPServer", side_effect=activate) as make_server, \
                    mock.patch("rooms.keyswitch.background"), mock.patch("rooms.clipwatch.background"), \
                    mock.patch.object(local, "_watch_open_after"), mock.patch.object(local, "window_accounts", return_value={}):
                dispatch.start_local_helper()
                self.assertTrue(ready.wait(10), "小幫手沒有開始監聽")
                try:
                    make_server.assert_called_once_with(server.server_address, local.Handler)
                    req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/local/caps",
                                                 headers={"Origin": "http://127.0.0.1:8775", "X-Rooms-Local": "1"})
                    with urllib.request.urlopen(req, timeout=2) as response:
                        self.assertTrue(json.load(response)["open"])
                finally:
                    server.shutdown()

    def test_starts_when_port_free(self):
        started = threading.Event()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            free = s.getsockname()[1]
            with mock.patch.object(local, "PORT", free), mock.patch.object(dispatch, "log"), \
                    mock.patch.object(local, "serve", side_effect=lambda port: started.set()) as serve:
                dispatch.start_local_helper()
                self.assertTrue(started.wait(10))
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


class LaunchFailed(unittest.TestCase):
    """開檔案管理員失敗時要說打不開，不能說打開了（WSL 的 Windows 互通壞掉時 explorer.exe 一啟動就失敗）。"""
    def run_with(self, system, cmd, popen_effect=None, rc=0, err=b""):
        from rooms import local
        with mock.patch("rooms.paths.system", return_value=system), \
                mock.patch("rooms.local.subprocess.Popen") as popen:
            if popen_effect:
                popen.side_effect = popen_effect
            popen.return_value.communicate.return_value = (b"", err)
            popen.return_value.returncode = rc
            return local.launch_failed(cmd)

    @covers("rooms.local.launch_failed", os="wsl")
    def test_wsl_exe_that_cannot_run_names_interop(self):
        got = self.run_with("wsl", ["/mnt/c/Windows/explorer.exe", "x"], popen_effect=OSError(8, "Exec format error"))
        self.assertIn("互通", got)

    def test_wsl_explorer_success_returns_one_but_counts_as_opened(self):
        self.assertEqual(self.run_with("wsl", ["/mnt/c/Windows/explorer.exe", "x"], rc=1), "")

    def test_wsl_explorer_with_error_output_fails(self):
        self.assertIn("互通", self.run_with("wsl", ["/mnt/c/Windows/explorer.exe", "x"], rc=1, err=b"UtilAcceptVsock: failed"))

    @covers("rooms.local.launch_failed", os="linux")
    def test_linux_xdg_open_failure_reports_its_error(self):
        self.assertIn("no method", self.run_with("linux", ["xdg-open", "x"], rc=3, err=b"xdg-open: no method available"))

    @covers("rooms.local.launch_failed", os="darwin")
    def test_mac_open_failure_reports_its_error(self):
        self.assertIn("does not exist", self.run_with("darwin", ["open", "x"], rc=1, err=b"The file /x does not exist."))
        self.assertEqual(self.run_with("darwin", ["open", "x"], rc=0), "")

    def test_still_running_counts_as_opened(self):
        import subprocess
        from rooms import local
        with mock.patch("rooms.paths.system", return_value="linux"), \
                mock.patch("rooms.local.subprocess.Popen") as popen:
            popen.return_value.communicate.side_effect = subprocess.TimeoutExpired("x", 3)
            self.assertEqual(local.launch_failed(["xdg-open", "x"]), "")


class OpenFolder(unittest.TestCase):
    """房間資料夾按鈕：各系統用自己的檔案管理員打開。"""
    def test_creates_folder_and_rejects_bad_room(self):
        import tempfile
        from rooms import local
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"ROOMS_DATA_DIR": tmp}), \
                mock.patch("rooms.local.folder_command", side_effect=lambda p: ["xdg-open", str(p)]), \
                mock.patch("rooms.local.shutil.which", return_value="/usr/bin/x"), \
                mock.patch("rooms.local.subprocess.Popen") as popen:
            popen.return_value.communicate.return_value = (b"", b"")
            popen.return_value.returncode = 0
            got = local.open_folder("R8")
            self.assertTrue(got["opened"])
            self.assertTrue(os.path.isdir(os.path.join(tmp, "files", "R8")))
            self.assertTrue(popen.called)
            with self.assertRaises(ValueError):
                local.open_folder("../etc")
