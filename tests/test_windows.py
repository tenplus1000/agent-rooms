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
