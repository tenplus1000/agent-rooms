import json
import os
import tempfile
import unittest
from unittest import mock

from rooms import windows


class CodexWindowsTest(unittest.TestCase):
    """Codex 視窗接在背景服務上：服務只在有人看著時把對話留在記憶體，所以「載入著」就是有視窗。"""
    def setUp(self):
        self.home = tempfile.mkdtemp()

    def run_with(self, loaded, tui_homes, linux=True, fds=()):
        procs_ = [(100 + i, h, ["/x/codex", "resume"]) for i, h in enumerate(tui_homes)]
        with mock.patch.object(windows, "_loaded", return_value=loaded), \
                mock.patch.object(windows, "_codex_windows", return_value=procs_), \
                mock.patch.object(windows, "_open_files", return_value=list(fds)), \
                mock.patch.object(windows.procs, "LINUX", linux):
            return windows.codex_open([self.home], default_home="/nope")

    def test_loaded_and_idle_means_a_window_is_watching(self):
        self.assertEqual(self.run_with({"t-open": "idle"}, []), {"t-open"})

    def test_a_turn_the_room_sent_without_any_window_is_not_a_window(self):
        self.assertEqual(self.run_with({"t-bg": "active"}, []), set())
        self.assertEqual(self.run_with({"t-bg": "active"}, [self.home]), {"t-bg"})

    def test_a_window_not_attached_to_the_service_holds_the_rollout_file(self):
        tid = "00000000-0000-0000-0000-000000000000"
        got = self.run_with({}, [self.home], fds=[(100, f"/h/sessions/2026/12/15/rollout-2026-12-15T10-00-00-{tid}.jsonl")])
        self.assertEqual(got, {tid})


class RoomOpenedCodexWindowTest(unittest.TestCase):
    """房間開的 Codex 視窗跟背景服務用同一個執行檔（packages/app-server-daemon 底下）。
    2026-12-24 編曲：視窗開著，一跑起來就被當成沒有視窗，私訊框來回跳，按「開視窗」又多開一個。"""
    A, B = "00000000-0000-0000-0000-00000000000a", "00000000-0000-0000-0000-00000000000b"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.exe = os.path.join(self.home, "packages/app-server-daemon/current/bin/codex")
        self.service = (1, [self.exe, "app-server", "--listen", "unix://"])

    def patched(self, loaded, *running):
        """running：[(pid, 指令列)]，照真的程式清單那條路過濾，不換掉 _codex_windows。"""
        rows = [self.service, *running]
        for p in (mock.patch.object(windows, "_loaded", return_value=loaded),
                  mock.patch.object(windows, "_open_files", return_value=[]),
                  mock.patch.object(windows.procs, "LINUX", True),
                  mock.patch.object(windows.procs, "all_args", side_effect=lambda: iter(rows)),
                  mock.patch.object(windows.procs, "args", side_effect=dict(rows).get),
                  mock.patch.object(windows.procs, "exe", return_value=self.exe),
                  mock.patch.object(windows.procs, "environ", return_value={"CODEX_HOME": self.home})):
            p.start()
            self.addCleanup(p.stop)

    def open(self):
        return windows.codex_open([self.home], default_home="/nope")

    def test_window_stays_open_while_a_turn_runs(self):
        for status in ("idle", "active"):
            with self.subTest(status):
                self.patched({self.A: status}, (2, [self.exe, "resume", self.A]))
                self.assertEqual(self.open(), {self.A})

    def test_the_service_itself_is_not_a_window(self):
        self.patched({self.A: "active"})
        self.assertEqual(self.open(), set())

    def test_someone_elses_window_does_not_count(self):
        self.patched({self.A: "active", self.B: "idle"}, (2, [self.exe, "resume", self.B]))
        self.assertEqual(self.open(), {self.B})

    def test_a_window_that_moved_to_another_conversation_may_be_this_one(self):
        self.patched({self.A: "active"}, (2, [self.exe, "resume", self.B]))
        self.assertEqual(self.open(), {self.A})

    def test_pressing_open_again_during_a_turn_does_not_open_another(self):
        from rooms import dispatch, local
        self.patched({self.A: "active"}, (2, [self.exe, "resume", self.A]))
        with mock.patch.object(dispatch, "ACCOUNTS", [self.home]), mock.patch.object(dispatch, "claude_homes", return_value=[]), \
                mock.patch.object(dispatch, "CLAUDE_MEMBERS", self.home), mock.patch.object(dispatch, "report_windows"), \
                mock.patch.object(dispatch, "claude_transcript", return_value=None), \
                mock.patch.object(dispatch, "codex_target", return_value=(self.home, "/w")), \
                mock.patch.object(dispatch, "window_open", return_value=False), \
                mock.patch.object(dispatch, "open_codex", return_value=None) as opened:
            self.assertEqual(local.open_chat(self.A), {"state": "open"})
            self.assertFalse(local.open_window(self.A)["opened"])
        opened.assert_not_called()

    def test_window_holding_the_rollout_is_found_but_the_service_is_not(self):
        from rooms import dispatch
        self.patched({}, (2, [self.exe, "-c", "x=1", "resume", self.A]))
        with mock.patch.object(windows.procs, "holding", return_value=[1]):
            self.assertIsNone(dispatch.window_holder(self.A))
        with mock.patch.object(windows.procs, "holding", return_value=[1, 2]):
            self.assertEqual(dispatch.window_holder(self.A), self.home)


class ClaudeWindowsTest(unittest.TestCase):
    def test_the_rooms_background_run_is_not_a_window(self):
        home = tempfile.mkdtemp()
        os.makedirs(os.path.join(home, "sessions"))
        for pid, sid in ((11, "s-window"), (12, "s-background")):
            with open(os.path.join(home, "sessions", f"{pid}.json"), "w") as fh:
                json.dump({"pid": pid, "sessionId": sid, "procStart": "1"}, fh)
        with mock.patch.object(windows.procs, "alive", return_value=True), \
                mock.patch.object(windows.procs, "start_time", return_value="1"), \
                mock.patch.object(windows.procs, "all_args", return_value=[]):
            self.assertEqual(windows.claude_open([home], background={12}), {"s-window"})


if __name__ == "__main__":
    unittest.main()
