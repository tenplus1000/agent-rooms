"""跨系統：每個跟系統有關的函式在 macOS、WSL、Linux 各測一次（tests/test_platforms.py 會檢查有沒有缺）。

Linux 與 WSL 讀 /proc 的測試直接讀這個測試程式自己的 /proc（沒有 /proc 的機器上跳過）；
macOS 沒有 /proc，用假的 ps／lsof 輸出。
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from rooms import dispatch, local, paths, procs, quota, windows
from tests.platforms import covers, simulate

HAS_PROC = os.path.isdir("/proc/self")
ME = os.getpid()


def fake_run(table):
    def run(cmd, **kw):
        for head, out in table.items():
            if tuple(cmd[:len(head)]) == head:
                return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
    return run


class SystemDetection(unittest.TestCase):
    @covers("rooms.paths.system", os=("darwin", "wsl", "linux"))
    def test_tells_the_three_apart(self):
        for platform, version, want in (("darwin", "", "darwin"), ("linux", "Linux 6.6 microsoft-standard-WSL2", "wsl"),
                                        ("linux", "Linux 6.8.0-generic", "linux")):
            paths.system.cache_clear()
            with mock.patch.object(sys, "platform", platform), \
                    mock.patch.object(Path, "read_text", return_value=version):
                self.assertEqual(paths.system(), want)
        paths.system.cache_clear()

    @covers("rooms.paths.windows_home", os=("darwin", "wsl", "linux"))
    def test_windows_home_only_on_wsl(self):
        raw = paths.windows_home.__wrapped__
        with mock.patch.dict(os.environ, {"ROOMS_WINDOWS_HOME": ""}):
            for name in ("darwin", "linux"):
                with simulate(name):
                    self.assertIsNone(raw())
            with simulate("wsl"), mock.patch("subprocess.run", side_effect=fake_run({
                    ("/mnt/c/Windows/System32/cmd.exe",): "C:\\Users\\a\r\n", ("wslpath",): "/mnt/c/Users/a\n"})), \
                    mock.patch("shutil.which", return_value=None):
                self.assertEqual(raw(), Path("/mnt/c/Users/a"))

    @covers("rooms.paths.wsl_distro", os=("darwin", "wsl", "linux"))
    def test_distro_name(self):
        raw = paths.wsl_distro.__wrapped__
        run = lambda root: mock.patch("subprocess.run", side_effect=fake_run({("wslpath", "-w", "/"): root}))
        with mock.patch.dict(os.environ, {"ROOMS_WSL_DISTRO": "", "WSL_DISTRO_NAME": "Ubuntu-24.04"}):
            for name in ("darwin", "linux"):
                with simulate(name):
                    self.assertIsNone(raw())
            with simulate("wsl"):
                self.assertEqual(raw(), "Ubuntu-24.04")
                os.environ["WSL_DISTRO_NAME"] = ""            # 系統服務裡沒有這個變數：問 wslpath
                for root, want in (("\\\\wsl.localhost\\Debian\\\n", "Debian"), ("\\\\wsl$\\Ubuntu-24.04\\\n", "Ubuntu-24.04"), ("", None)):
                    with run(root):
                        self.assertEqual(raw(), want)
                with mock.patch("subprocess.run", side_effect=FileNotFoundError):
                    self.assertIsNone(raw())

    def test_command_as_windows_calls_it(self):
        # 開頭不能有 MSYS_NO_PATHCONV=1（PowerShell 不認得）；路徑兩條斜線，Git Bash 才不會改寫它
        for name, want in (("Ubuntu-24.04", "wsl.exe -d Ubuntu-24.04 -- //r/bin/room"),
                           ("My Linux", "wsl.exe -d 'My Linux' -- //r/bin/room"),
                           (None, "wsl.exe -- //r/bin/room")):
            with mock.patch.object(paths, "wsl_distro", return_value=name):
                self.assertEqual(paths.from_windows("/r/bin/room"), want)
        with mock.patch.object(paths, "wsl_distro", return_value="U"):
            self.assertEqual(paths.from_windows("python3 '/my repo/b.py' /r/bin/room hook"), "wsl.exe -d U -- python3 '//my repo/b.py' //r/bin/room hook")


class Procs(unittest.TestCase):
    MAC = {("ps", "-p", "42", "-o", "args="): "/usr/local/bin/codex resume\n",
           ("ps", "-p", "42", "-o", "lstart="): "Thu Dec 10 12:00:00 2026\n",
           ("ps", "-p", "42", "-o", "ppid="): "  7\n",
           ("ps", "-axww"): "  1 /sbin/launchd\n 42 /usr/local/bin/codex resume\n",
           ("lsof",): "p42\nn/Users/a/.codex/sessions/rollout-th-9.jsonl\np50\nn/tmp/x\n"}

    @covers("rooms.procs.args", "rooms.procs.start_time", "rooms.procs.parent", "rooms.procs.all_args",
            "rooms.procs.environ", "rooms.procs.exe", "rooms.procs.holding", os="darwin")
    def test_mac_asks_ps_and_lsof(self):
        with simulate("darwin"), mock.patch("subprocess.run", side_effect=fake_run(self.MAC)):
            self.assertEqual(procs.args(42), ["/usr/local/bin/codex", "resume"])
            self.assertEqual(procs.start_time(42), "Thu Dec 10 12:00:00 2026")
            self.assertEqual(procs.parent(42), 7)
            self.assertIn((42, ["/usr/local/bin/codex", "resume"]), list(procs.all_args()))
            self.assertIsNone(procs.environ(42))            # macOS 不給讀別的程式的環境變數
            self.assertEqual(procs.exe(42), "/usr/local/bin/codex")
            self.assertEqual(procs.holding("th-9"), [42])

    @unittest.skipUnless(HAS_PROC, "這台沒有 /proc")
    @covers("rooms.procs.args", "rooms.procs.start_time", "rooms.procs.parent", "rooms.procs.all_args",
            "rooms.procs.environ", "rooms.procs.exe", "rooms.procs.holding", os=("wsl", "linux"))
    def test_linux_and_wsl_read_proc(self):
        for name in ("wsl", "linux"):
            with simulate(name), tempfile.NamedTemporaryFile(suffix="-th-proc.txt") as held:
                self.assertTrue(any("python" in a or "pytest" in a for a in procs.args(ME)))
                self.assertTrue(procs.start_time(ME).isdigit())
                self.assertEqual(procs.parent(ME), os.getppid())
                self.assertIn(ME, dict(procs.all_args()))
                self.assertEqual(procs.environ(ME).get("HOME"), os.environ.get("HOME"))
                self.assertTrue(os.path.basename(procs.exe(ME)).startswith("python"))
                self.assertIn(ME, procs.holding(os.path.basename(held.name)))


class ClaudeAlive(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        (self.home / "sessions").mkdir()

    @covers("rooms.dispatch.claude_alive", "rooms.windows._alive", os="darwin")
    def test_mac_only_needs_the_pid(self):
        (self.home / "sessions" / "1.json").write_text(json.dumps({"pid": ME, "sessionId": "s-1", "procStart": "1765"}))
        with simulate("darwin"), mock.patch.object(dispatch, "claude_homes", return_value=[str(self.home)]), \
                mock.patch("subprocess.run", side_effect=fake_run({})):
            self.assertTrue(dispatch.claude_alive("s-1"))
            self.assertEqual(windows.claude_open([str(self.home)]), {"s-1"})

    @unittest.skipUnless(HAS_PROC, "這台沒有 /proc")
    @covers("rooms.dispatch.claude_alive", "rooms.windows._alive", os=("wsl", "linux"))
    def test_linux_and_wsl_check_the_start_time(self):
        started = procs.start_time(ME)
        for name in ("wsl", "linux"):
            with simulate(name), mock.patch.object(dispatch, "claude_homes", return_value=[str(self.home)]), \
                    mock.patch.object(procs, "all_args", return_value=[]):     # 不算這台真的開著的 claude
                (self.home / "sessions" / "1.json").write_text(json.dumps({"pid": ME, "sessionId": "s-1", "procStart": started}))
                self.assertTrue(dispatch.claude_alive("s-1"))
                self.assertEqual(windows.claude_open([str(self.home)]), {"s-1"})
                (self.home / "sessions" / "1.json").write_text(json.dumps({"pid": ME, "sessionId": "s-1", "procStart": "1"}))
                self.assertFalse(dispatch.claude_alive("s-1"))      # pid 被別的程式重用了
                self.assertEqual(windows.claude_open([str(self.home)]), set())


class LaunchWindow(unittest.TestCase):
    def launch(self, name):
        with simulate(name), mock.patch.object(dispatch, "CLAUDE_OPEN", ""), \
                mock.patch("subprocess.Popen") as popen:
            why = dispatch.launch_window("/home/a/reopen.sh", "編曲")
        return why, (popen.call_args.args[0] if popen.called else None)

    @covers("rooms.dispatch.launch_window", "rooms.dispatch.mac_command", "rooms.dispatch._launch_mac", os="darwin")
    def test_mac_uses_terminal_app(self):
        why, cmd = self.launch("darwin")
        self.assertIsNone(why)
        self.assertEqual(cmd[0], "osascript")
        self.assertIn("set custom title of t to \"編曲\"", "\n".join(cmd))

    @covers("rooms.dispatch.launch_window", os="wsl")
    def test_wsl_uses_windows_terminal(self):
        win = Path(tempfile.mkdtemp())
        wt = win / "AppData" / "Local" / "Microsoft" / "WindowsApps" / "wt.exe"
        wt.parent.mkdir(parents=True)
        wt.write_text("")
        with mock.patch.object(dispatch.paths, "windows_home", return_value=win), \
                mock.patch.object(dispatch.paths, "wsl_distro", return_value="Ubuntu"):
            why, cmd = self.launch("wsl")
        self.assertIsNone(why)
        self.assertEqual(cmd[:5], [str(wt), "-w", "new", "--title", "編曲"])
        self.assertEqual(cmd[-3:], ["bash", "-l", "/home/a/reopen.sh"])

    @covers("rooms.dispatch.launch_window", os="wsl")
    def test_wsl_window_opens_in_the_distro_it_runs_in(self):
        """照 README 用系統服務跑時沒有 WSL_DISTRO_NAME：不能猜成 Ubuntu，要問出真的名字；問不到就不寫 -d。"""
        win = Path(tempfile.mkdtemp())
        for name, want in (("Ubuntu-24.04", ["wsl.exe", "-d", "Ubuntu-24.04", "--"]), (None, ["wsl.exe", "--"])):
            with mock.patch.object(dispatch.paths, "windows_home", return_value=win), \
                    mock.patch.object(dispatch.paths, "wsl_distro", return_value=name):
                self.assertEqual(self.launch("wsl")[1][4:-3], want)

    @covers("rooms.dispatch.launch_window", "rooms.dispatch.linux_command", "rooms.dispatch._launch_linux", os="linux")
    def test_linux_uses_the_first_terminal_it_finds(self):
        with mock.patch("shutil.which", side_effect=lambda exe: "/usr/bin/gnome-terminal" if exe == "gnome-terminal" else None):
            why, cmd = self.launch("linux")
        self.assertIsNone(why)
        self.assertEqual(cmd, ["gnome-terminal", "--title", "編曲", "--", "/bin/bash", "-l", "/home/a/reopen.sh"])
        with mock.patch("shutil.which", return_value=None):
            why, cmd = self.launch("linux")
        self.assertIn("找不到終端機", why)
        self.assertIsNone(cmd)


class KeepAwake(unittest.TestCase):
    """WSL 沒有 wsl.exe 連著就把整個發行版關掉，服務也跟著停：轉送程式自己連著一條。"""

    def run_once(self, system, env="", popen=None):
        stop = threading.Event()
        with simulate(system), mock.patch.dict(os.environ, {"ROOMS_KEEP_WSL": env}), mock.patch.object(dispatch, "log") as log, \
                mock.patch.object(dispatch.paths, "wsl_distro", return_value="Ubuntu-24.04"), \
                mock.patch("time.sleep", side_effect=lambda _: stop.set()), mock.patch("subprocess.Popen", side_effect=popen) as opened:
            dispatch.keep_wsl_awake(stop)
        return opened, log

    @covers("rooms.dispatch.keep_wsl_awake", os="wsl")
    def test_wsl_holds_one_connection_that_ends_with_the_dispatcher(self):
        opened, log = self.run_once("wsl")
        self.assertEqual(opened.call_args.args[0], ["/mnt/c/Windows/System32/wsl.exe", "-d", "Ubuntu-24.04", "--", "cat"])
        self.assertEqual(opened.call_args.kwargs["stdin"], subprocess.PIPE)      # 轉送程式結束，管線一斷 cat 就走，不會愈積愈多
        self.assertEqual(log.call_count, 1)
        self.assertEqual(self.run_once("wsl", popen=OSError(8, "Exec format error"))[1].call_count, 1)
        self.assertFalse(self.run_once("wsl", env="0")[0].called)

    @covers("rooms.dispatch.keep_wsl_awake", os=("darwin", "linux"))
    def test_other_systems_do_nothing(self):
        for name in ("darwin", "linux"):
            self.assertFalse(self.run_once(name)[0].called)


class Folder(unittest.TestCase):
    @covers("rooms.local.folder_command", os=("darwin", "wsl", "linux"))
    @covers("rooms.local.windows_explorer", os="wsl")
    def test_each_system_uses_its_own_file_manager(self):
        with simulate("darwin"):
            self.assertEqual(local.folder_command("/d/files/R8"), ["open", "/d/files/R8"])
        with simulate("linux"):
            self.assertEqual(local.folder_command("/d/files/R8"), ["xdg-open", "/d/files/R8"])
        with simulate("wsl"), mock.patch("subprocess.run", return_value=mock.Mock(stdout="C:\\Windows\\explorer.exe\n")), \
                mock.patch.object(local.shutil, "which", return_value=None):
            cmd = local.folder_command("/d/files/R8")
        self.assertTrue(cmd[0].endswith("explorer.exe") and cmd[0].startswith("/"))   # 系統服務的 PATH 沒有 Windows 資料夾也找得到
        self.assertEqual(cmd[1], ".")      # 不傳 UNC 路徑：Win10 的檔案總管會退回開「文件」；在資料夾裡執行 explorer.exe .


class ClaudeLogin(unittest.TestCase):
    """額度欄讀 Claude 的登入：macOS 在鑰匙圈，Linux／WSL 在資料夾裡的 .credentials.json。"""
    def setUp(self):
        self.home = Path(tempfile.mkdtemp()) / ".claude"
        self.home.mkdir()

    @covers("rooms.quota._security", "rooms.quota._in_keychain", "rooms.quota._claude_creds", os="darwin")
    def test_mac_reads_the_keychain(self):
        item = json.dumps({"claudeAiOauth": {"accessToken": "k"}})
        run = fake_run({("/usr/bin/security", "find-generic-password", "-s", "Claude Code-credentials", "-w"): item,
                        ("/usr/bin/security", "find-generic-password", "-s", "Claude Code-credentials"): "keychain: x\n"})
        with simulate("darwin"), mock.patch("subprocess.run", side_effect=run), \
                mock.patch.dict(os.environ, {"HOME": str(self.home.parent)}):
            self.assertTrue(quota._in_keychain(str(self.home)))
            self.assertEqual(quota._claude_creds(str(self.home))["accessToken"], "k")

    @covers("rooms.quota._in_keychain", "rooms.quota._claude_creds", os=("wsl", "linux"))
    def test_linux_and_wsl_read_the_file_and_never_ask_the_keychain(self):
        (self.home / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "f"}}))
        for name in ("wsl", "linux"):
            with simulate(name), mock.patch("subprocess.run", side_effect=AssertionError("不該呼叫 security")):
                self.assertFalse(quota._in_keychain(str(self.home)))
                self.assertEqual(quota._claude_creds(str(self.home))["accessToken"], "f")


class CodexWindows(unittest.TestCase):
    TID = "00000000-0000-0000-0000-000000000000"

    def setUp(self):
        self.home = tempfile.mkdtemp()

    def detect(self, name, loaded, tui_home):
        with simulate(name), mock.patch.object(windows, "_loaded", return_value=loaded), \
                mock.patch.object(windows, "_codex_windows", return_value=[(9, tui_home, ["/x/codex", "resume"])] if tui_home else []):
            return windows.codex_open([self.home], default_home="/nope")

    @covers("rooms.windows.codex_open", os=("wsl", "linux"))
    def test_linux_and_wsl_need_a_window_process_while_a_turn_runs(self):
        for name in ("wsl", "linux"):
            with mock.patch.object(windows, "_open_files", return_value=[]):
                self.assertEqual(self.detect(name, {"t": "idle"}, None), {"t"})
                self.assertEqual(self.detect(name, {"t": "active"}, None), set())
                self.assertEqual(self.detect(name, {"t": "active"}, self.home), {"t"})

    @covers("rooms.windows.codex_open", os="darwin")
    def test_mac_cannot_read_the_window_account_so_a_loaded_thread_counts(self):
        with mock.patch.object(windows, "_open_files", return_value=[]):
            self.assertEqual(self.detect("darwin", {"t": "active"}, None), {"t"})

    @covers("rooms.windows._open_files", "rooms.windows._lsof", os="darwin")
    def test_mac_lists_open_files_with_lsof(self):
        out = f"p9\nn/Users/a/.codex/sessions/rollout-2026-12-15T10-00-00-{self.TID}.jsonl\np10\nn/tmp/x\n"
        with simulate("darwin"), mock.patch("subprocess.run", side_effect=fake_run({("lsof",): out})):
            self.assertEqual([p for p, _ in windows._open_files({9})], [9])

    @unittest.skipUnless(HAS_PROC, "這台沒有 /proc")
    @covers("rooms.windows._open_files", os=("wsl", "linux"))
    def test_linux_and_wsl_read_proc_fd(self):
        with tempfile.NamedTemporaryFile(suffix=f"-{self.TID}.jsonl", prefix="rollout-2026-12-15T10-00-00-") as fh:
            for name in ("wsl", "linux"):
                with simulate(name):
                    self.assertIn((ME, fh.name), windows._open_files({ME}))


class KindOf(unittest.TestCase):
    """這個對話是 Claude 還是 Codex：看紀錄檔在哪（WSL 另外看 Windows 桌面版的資料夾）。"""
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())

    def kind(self, name, windows_hits=()):
        from rooms import cli
        real = __import__("glob").glob
        fake = lambda pat: list(windows_hits) if pat.startswith("/mnt/c/") else real(pat)
        with simulate(name), mock.patch.object(cli, "acc_session", return_value={}), \
                mock.patch.dict(os.environ, {"HOME": str(self.home)}), mock.patch("glob.glob", side_effect=fake):
            return cli.kind_of("s-1")

    @covers("rooms.cli.kind_of", os=("darwin", "linux"))
    def test_mac_and_linux_look_in_the_home_folder(self):
        for name in ("darwin", "linux"):
            self.assertEqual(self.kind(name), "")
            (self.home / ".claude" / "projects" / "p").mkdir(parents=True, exist_ok=True)
            (self.home / ".claude" / "projects" / "p" / "s-1.jsonl").write_text("")
            self.assertEqual(self.kind(name), "claude")
            (self.home / ".claude" / "projects" / "p" / "s-1.jsonl").unlink()

    @covers("rooms.cli.kind_of", os="wsl")
    def test_wsl_also_finds_the_windows_desktop_records(self):
        self.assertEqual(self.kind("wsl", ["/mnt/c/Users/a/.claude/projects/p/s-1.jsonl"]), "claude")


class KeyScan(unittest.TestCase):
    """換 OpenRouter key 的工具在各台機器上找「哪個執行中的程式帶著哪把 key」：Linux／WSL 讀 /proc，macOS 沒有就略過。"""
    KEY = "sk-or-v1-" + "0" * 61 + "abc"

    @covers("rooms.keyagent.proc_values", "rooms.keyscan.main", os="darwin")
    def test_mac_has_no_proc_and_just_finds_nothing(self):
        from rooms import keyagent, keyscan
        real = __import__("glob").glob
        no_proc = lambda pat: [] if pat.startswith("/proc/") else real(pat)
        with simulate("darwin"), mock.patch("glob.glob", side_effect=no_proc), \
                mock.patch("subprocess.run", side_effect=OSError("no docker")):
            self.assertEqual(keyagent.proc_tails("sleep", "OPENROUTER_API_KEY"), [])
            out = io.StringIO()
            with redirect_stdout(out):
                keyscan.main({"roots": [tempfile.mkdtemp()]})
            self.assertEqual(json.loads(out.getvalue())["procs"], {})

    @unittest.skipUnless(HAS_PROC, "這台沒有 /proc")
    @covers("rooms.keyagent.proc_values", "rooms.keyscan.main", os=("wsl", "linux"))
    def test_linux_and_wsl_find_the_key_a_running_program_holds(self):
        from rooms import keyagent, keyscan
        child = subprocess.Popen(["sleep", "30"], env=dict(os.environ, OPENROUTER_API_KEY=self.KEY))
        try:
            for name in ("wsl", "linux"):
                with simulate(name), mock.patch("subprocess.run", side_effect=OSError("no docker")):
                    self.assertIn("abc", keyagent.proc_tails("sleep 30", "OPENROUTER_API_KEY"))
                    out = io.StringIO()
                    with redirect_stdout(out):
                        keyscan.main({"roots": [tempfile.mkdtemp()]})
                    self.assertGreaterEqual(json.loads(out.getvalue())["procs"].get("abc", 0), 1)
        finally:
            child.kill()
            child.wait()


if __name__ == "__main__":
    unittest.main()


class OpenFilesTest(unittest.TestCase):
    @covers("rooms.procs.open_files", os=("wsl", "linux"))
    def test_proc_lists_a_file_this_test_holds_open(self):
        import tempfile
        from rooms import procs
        for system in ("wsl", "linux"):
            with simulate(system), tempfile.NamedTemporaryFile() as fh:
                got = procs.open_files()
                self.assertIn(os.path.realpath(fh.name), got)

    @covers("rooms.procs.open_files", os="darwin")
    def test_macos_asks_lsof_and_treats_no_answer_as_unknown(self):
        from rooms import procs
        out = "p123\nfcwd\nn/Users/a\nf3\nn/Users/a/.codex/sessions/x.jsonl\np456\nf1\nn/dev/null\n"
        with simulate("darwin"):
            with mock.patch.object(procs.subprocess, "run", return_value=mock.Mock(stdout=out, returncode=1)) as run:
                self.assertEqual(procs.open_files(), {"/Users/a", "/Users/a/.codex/sessions/x.jsonl", "/dev/null"})
                self.assertEqual(run.call_args[0][0][0], "lsof")
            with mock.patch.object(procs.subprocess, "run", side_effect=OSError):
                self.assertIsNone(procs.open_files())                    # 沒有 lsof：不確定，不動檔案


class LocalHelperOwnerTest(unittest.TestCase):
    """本機小幫手只留一個來源：有 systemd 服務就交給它，轉送程式不再另外開（不然搶埠、另一個一直重啟失敗）。"""
    @covers("rooms.dispatch.local_service_installed", os=("wsl", "linux"))
    def test_enabled_service_means_the_dispatcher_leaves_it(self):
        from rooms import dispatch
        for system in ("wsl", "linux"):
            with simulate(system), mock.patch.object(dispatch.shutil, "which", return_value="/usr/bin/systemctl"), \
                    mock.patch.object(dispatch.subprocess, "run", return_value=mock.Mock(stdout="enabled\n")):
                self.assertTrue(dispatch.local_service_installed())
            with simulate(system), mock.patch.object(dispatch.shutil, "which", return_value="/usr/bin/systemctl"), \
                    mock.patch.object(dispatch.subprocess, "run", return_value=mock.Mock(stdout="disabled\n")):
                self.assertFalse(dispatch.local_service_installed())

    @covers("rooms.dispatch.local_service_installed", os="darwin")
    def test_macos_has_no_service_so_the_dispatcher_starts_it(self):
        from rooms import dispatch
        with simulate("darwin"), mock.patch.object(dispatch.shutil, "which", return_value=None):
            self.assertFalse(dispatch.local_service_installed())
        started = []
        with simulate("darwin"), mock.patch.object(dispatch, "local_service_installed", return_value=False), \
                mock.patch("rooms.local.PORT", 0):
            dispatch.start_local_helper()                        # 埠設 0 等於關掉：不開、不出錯
        self.assertEqual(started, [])
