"""「開一個新對話」：小幫手開全新的 claude／codex 視窗（三個系統各自的指令），開好就登記成沒進房的點。"""
import json
import os
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from rooms import cli, dispatch, local, procs, windows
from tests.platforms import simulate

TID = "aaaaaaaa-0000-4000-8000-000000000001"
OTHER = "bbbbbbbb-0000-4000-8000-000000000002"


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.work = os.path.join(tmp.name, "工作 夾")
        os.mkdir(self.work)
        self.claude2, self.codex_b = os.path.join(tmp.name, ".claude-2"), os.path.join(tmp.name, ".codex-2")
        rows = {"claude": [{"name": "claude", "home": os.path.join(tmp.name, ".claude")}, {"name": "claude2", "home": self.claude2}],
                "codex": [{"name": "codex", "home": os.path.join(tmp.name, ".codex")}, {"name": "codexb", "home": self.codex_b}]}
        self.registered = []
        env = mock.patch.dict(os.environ, {"HOME": tmp.name, "ROOMS_PTY_SHELL": "off", "ROOMS_CODEX_BIN": "/opt/codex"})
        for p in (env, mock.patch.object(dispatch, "CLAUDE_OPEN", ""), mock.patch.object(dispatch, "CLAUDE_BIN", "/opt/claude"),
                  mock.patch.object(dispatch, "CLAUDE_HOME", rows["claude"][0]["home"]),
                  mock.patch.object(dispatch, "ACCOUNTS", [r["home"] for r in rows["codex"]]),
                  mock.patch.object(dispatch, "window_accounts", side_effect=lambda kind: rows[kind]),
                  mock.patch.object(dispatch, "_sock"), mock.patch.object(windows, "_loaded_threads", return_value={}),
                  mock.patch.object(windows, "_codex_windows", return_value=[]),
                  mock.patch.object(local, "installed", return_value=True),
                  mock.patch.object(dispatch.paths, "wsl_distro", return_value="Ubuntu"),
                  mock.patch.object(local, "_register_new", side_effect=lambda *a: self.registered.append(a))):
            p.start()
            self.addCleanup(p.stop)

    def scripts(self):
        return [p.read_text(encoding="utf-8") for p in Path(self.home, ".local/state/agent-rooms").glob("reopen-*.sh")]


class Launch(Base):
    """終端機的開法沿用 dispatch.launch_window：這裡看每個系統實際送出去的指令，和腳本裡跑什麼。"""

    def open(self, system, kind, account="", which=None):
        win = Path(self.home, "win")
        wt = win / "AppData/Local/Microsoft/WindowsApps/wt.exe"
        wt.parent.mkdir(parents=True, exist_ok=True)
        wt.write_text("")
        with simulate(system), mock.patch.object(dispatch.paths, "windows_home", return_value=win), \
                mock.patch("shutil.which", side_effect=which or (lambda exe: "/usr/bin/" + exe if exe == "gnome-terminal" else None)), \
                mock.patch("subprocess.Popen") as popen:
            got = local.new_conversation(kind, account, self.work)
        self.assertEqual(got, {"opened": True, "why": None})
        command, script = popen.call_args.args[0], self.scripts()[-1]
        for path in Path(self.home, ".local/state/agent-rooms").glob("reopen-*.sh"):
            self.assertIn(str(path), " ".join(command))
            path.unlink()
        return command, script

    def check(self, system, first):
        for kind, account, runs, var in (
                ("claude", "", "exec /opt/claude --session-id ", None),
                ("claude", "claude2", "exec /opt/claude --session-id ", "export CLAUDE_CONFIG_DIR=" + self.claude2),
                ("codex", "", "exec /opt/codex\n", None), ("codex", "codexb", "exec /opt/codex\n", "export CODEX_HOME=" + self.codex_b)):
            with self.subTest(system=system, kind=kind, account=account):
                command, script = self.open(system, kind, account)
                self.assertEqual(command[:len(first)], first)
                self.assertIn(f"cd '{self.work}' || cd ~", script)
                self.assertIn(runs, script)
                self.assertIn(var, script) if var else self.assertNotIn("export", script)

    def test_mac(self):
        self.check("darwin", ["osascript", "-e", 'tell application "Terminal"'])

    def test_wsl(self):
        self.check("wsl", [str(Path(self.home, "win/AppData/Local/Microsoft/WindowsApps/wt.exe")), "-w", "new", "--title", "工作 夾", "wsl.exe"])

    def test_wsl_without_windows_terminal(self):
        # Win10 常見沒裝 Windows Terminal：start 的標題要是空字串，不然沒空白的名字（例如 user）會被當成程式
        win = Path(self.home, "win")
        win.mkdir(exist_ok=True)
        with simulate("wsl"), mock.patch.object(dispatch.paths, "windows_home", return_value=win), \
                mock.patch("subprocess.Popen") as popen:
            popen.return_value.communicate.side_effect = subprocess.TimeoutExpired("cmd", 3)
            self.assertIsNone(dispatch.launch_window("/x.sh", "user"))
        self.assertEqual(popen.call_args.args[0][:5], ["/mnt/c/Windows/system32/cmd.exe", "/c", "start", "", "wsl.exe"])

    def test_wsl_start_failure_says_why(self):
        win = Path(self.home, "win")
        win.mkdir(exist_ok=True)
        with simulate("wsl"), mock.patch.object(dispatch.paths, "windows_home", return_value=win), \
                mock.patch("subprocess.Popen") as popen:
            popen.return_value.communicate.return_value = (b"", b"The system cannot find the file specified.\n")
            popen.return_value.returncode = 1
            why = dispatch.launch_window("/x.sh", "n")
        self.assertIn("cannot find", why)

    def test_linux(self):
        self.check("linux", ["gnome-terminal", "--title", "工作 夾", "--", "/bin/bash", "-l"])

    def test_linux_without_a_terminal_says_why(self):
        with simulate("linux"), mock.patch("shutil.which", return_value=None), mock.patch("subprocess.Popen") as popen:
            got = local.new_conversation("claude", "", self.work)
        self.assertFalse(got["opened"])
        self.assertIn("終端機", got["why"])
        popen.assert_not_called()
        self.assertEqual(self.registered, [])

    def test_no_folder_means_home(self):
        with mock.patch.object(dispatch, "new_window", return_value=None) as opened:
            self.assertTrue(local.new_conversation("claude")["opened"])
        self.assertEqual(opened.call_args.args[3], self.home)


class Refuses(Base):
    def test_says_why_and_opens_nothing(self):
        with mock.patch.object(dispatch, "new_window") as opened:
            for args, word in ((("claude", "", "/沒有這裡"), "資料夾"), (("claude", "", "工作 夾"), "資料夾"), (("codex", "/etc", ""), "帳號")):
                got = local.new_conversation(*args)
                self.assertFalse(got["opened"])
                self.assertIn(word, got["why"])
            with mock.patch.object(local, "installed", return_value=False):
                self.assertIn("Codex", local.new_conversation("codex", "", self.work)["why"])
            with self.assertRaises(ValueError):
                local.new_conversation("bash")
        opened.assert_not_called()

    def test_http_endpoint(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), local.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def post(origin, body):
            return urllib.request.urlopen(urllib.request.Request(
                f"http://127.0.0.1:{srv.server_address[1]}/local/new", method="POST", data=json.dumps(body).encode(),
                headers={"X-Rooms-Local": "1", "Origin": origin}))
        with mock.patch.object(local, "ORIGINS", {"http://localhost:8775"}), \
                mock.patch.object(local, "new_conversation", return_value={"opened": True}) as opened:
            with post("http://localhost:8775", {"kind": "codex", "account": "codexb", "cwd": "/w"}) as resp:
                self.assertTrue(json.load(resp)["opened"])
            opened.assert_called_once_with("codex", "codexb", "/w")
            with self.assertRaises(urllib.error.HTTPError) as stopped:       # 別的網頁叫不動
                post("http://evil.example", {"kind": "claude"})
            stopped.exception.close()
            self.assertEqual(opened.call_count, 1)


class Finds(unittest.TestCase):
    """新視窗的對話 id：還沒打字就要認得出來。"""

    def setUp(self):
        self.addCleanup(local._new_taken.clear)
        self.folder = os.path.realpath(tempfile.gettempdir())

    def codex(self, threads, pids=(), files=(), loaded=(), running=()):
        with mock.patch.object(windows, "_loaded_threads", return_value={t: {"cwd": c, "status": {"type": "idle"}} for t, c in threads.items()}), \
                mock.patch.object(windows, "_codex_windows", return_value=[(p, None, ["codex"]) for p in pids]), \
                mock.patch.object(windows, "_open_files", side_effect=lambda want: [f for f in files if f[0] in want]):
            return local._codex_finder("/h", self.folder, set(loaded), set(running))()

    def test_codex_on_the_background_service(self):
        self.assertEqual(self.codex({OTHER: self.folder, TID: self.folder}, pids=[5], loaded=[OTHER]), (TID, True))

    def test_codex_in_another_folder_is_not_it(self):
        self.assertEqual(self.codex({TID: "/elsewhere"}, pids=[5]), (None, True))

    def test_two_at_once_get_one_each(self):
        both = {TID: self.folder, OTHER: self.folder}
        self.assertEqual({self.codex(both)[0], self.codex(both)[0]}, {TID, OTHER})
        self.assertIsNone(self.codex(both)[0])

    def test_codex_running_on_its_own_is_found_by_its_record(self):
        files = [(5, f"/h/sessions/rollout-2026-{TID}.jsonl"), (4, f"/h/sessions/rollout-2026-{OTHER}.jsonl")]
        for name in ("darwin", "wsl", "linux"):
            local._new_taken.clear()
            with simulate(name):
                self.assertEqual(self.codex({}, pids=[4, 5], files=files, running=[4]), (TID, True))

    def test_claude_waits_while_the_window_is_at_the_login_screen(self):
        at_login = [(9, ["claude", "--session-id", "s-1"])]
        with mock.patch.object(windows, "claude_open", return_value=set()), mock.patch.object(procs, "all_args", return_value=at_login):
            self.assertEqual(local._claude_started("s-1", "/h"), (None, True))
            self.assertEqual(local._claude_started("s-2", "/h"), (None, False))
        with mock.patch.object(windows, "claude_open", return_value={"s-1"}):
            self.assertEqual(local._claude_started("s-1", "/h"), ("s-1", True))


class Registers(unittest.TestCase):
    def run_it(self, answers, kind="claude", folder="/w/專案", call=None, **kw):
        answers = iter(answers)
        with mock.patch.object(dispatch, "call", side_effect=call) as called, mock.patch.object(dispatch, "report_windows") as report, \
                mock.patch.object(dispatch, "remember_claude_home") as claude, mock.patch.object(dispatch, "_seen_home") as codex:
            got = local._register_new(kind, "/h/.x", folder, lambda: next(answers), poll=0, slow=0, **kw)
        return got, called, report, claude, codex

    def test_shows_up_before_the_first_message(self):
        got, called, report, claude, codex = self.run_it([(None, False), (None, True), ("s-1", True)])
        self.assertEqual(got, "s-1")
        called.assert_called_once_with("POST", "/api/register", session="s-1", kind="claude", name="專案", auto_name="1")
        report.assert_called_once_with()
        claude.assert_called_once_with("s-1", "/h/.x")
        codex.assert_not_called()

    def test_codex_remembers_its_account(self):
        *_, claude, codex = self.run_it([(TID, True)], kind="codex", folder=os.path.expanduser("~"))
        codex.assert_called_once_with(TID, "/h/.x")
        claude.assert_not_called()

    def test_stops_when_the_window_is_closed_or_never_came(self):
        self.assertIsNone(self.run_it([(None, True), (None, False)])[0])
        self.assertIsNone(self.run_it([(None, False)], start=-1)[0])

    def test_core_restarting_is_tried_again(self):
        fails = [OSError("down"), {}]

        def call(*a, **k):
            r = fails.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        with mock.patch("builtins.print"):
            got, called, *_ = self.run_it([("s-1", True)], call=call)
        self.assertEqual((got, called.call_count), ("s-1", 2))

    def test_home_folder_has_no_name(self):
        self.assertEqual(cli.folder_name(os.path.expanduser("~")), "")
        self.assertEqual(cli.folder_name("/w/專案/"), "專案")


if __name__ == "__main__":
    unittest.main()
