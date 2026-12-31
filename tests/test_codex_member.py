import json
import os
import tempfile
import unittest
from unittest import mock

from rooms import dispatch


class CodexMemberTest(unittest.TestCase):
    """房間開 Codex 成員時指定模型與推理強度：先驗證帳號有這個模型，只記在這個成員身上，之後每一輪都帶。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.sent = []
        models = {"data": [{"model": "gpt-6.1-sol", "isDefault": True, "supportedReasoningEfforts": [{"reasoningEffort": "high"}]},
                           {"model": "gpt-5.6-sol", "supportedReasoningEfforts": [{"reasoningEffort": "medium"}, {"reasoningEffort": "high"}]}]}
        def adapter(kind, sock, request):
            self.sent.append(request)
            if request["method"] == "model/list":
                return models, None
            return {"threadId": "t-1"}, None
        self.patches = [mock.patch.object(dispatch, "adapter", adapter), mock.patch.object(dispatch, "CODEX_MEMBERS", self._tmp.name),
                        mock.patch.object(dispatch, "ACCOUNTS", ["/h/codex"]), mock.patch.object(dispatch, "NAMES", {"/h/codex": "codex"})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self._tmp.cleanup()

    def test_model_and_effort_are_checked_and_kept_for_this_member(self):
        thread, _ = dispatch.spawn("/work", "codex", "gpt-5.6-sol", "medium")
        start = next(r for r in self.sent if r["method"] == "thread/start")
        self.assertEqual(start["params"], {"cwd": "/work", "model": "gpt-5.6-sol"})
        got = dispatch.codex_member(thread)
        self.assertEqual((got["model"], got["effort"]), ("gpt-5.6-sol", "medium"))
        self.assertIn("account", got)                 # 開在哪個帳號也記下（畫面左邊算在跑幾個）

    def test_unknown_model_or_effort_is_refused_before_opening(self):
        for model, effort in (("gpt-9", None), ("gpt-5.6-sol", "ultra")):
            with self.assertRaises(RuntimeError):
                dispatch.spawn("/work", "codex", model, effort)
        self.assertFalse(any(r["method"] == "thread/start" for r in self.sent))

    def test_without_model_only_the_account_is_recorded(self):
        thread, _ = dispatch.spawn("/work", "codex")
        got = dispatch.codex_member(thread)
        self.assertEqual((got.get("model"), got.get("effort")), (None, None))   # 沒指定模型就不帶，照帳號設定



class DaemonStartTest(unittest.TestCase):
    def test_missing_socket_starts_that_accounts_daemon_once(self):
        # 電腦重開後 /tmp 的 socket 沒了：替那個帳號開背景服務，一分鐘內不重複開
        import tempfile
        from unittest import mock
        from rooms import dispatch
        home = tempfile.mkdtemp()
        with mock.patch.dict(dispatch._daemon_tried, clear=True), \
                mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout="{}", stderr="")) as run:
            dispatch._sock(home)
            dispatch._sock(home)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.kwargs["env"]["CODEX_HOME"], home)
        self.assertEqual(run.call_args.args[0][1:], ["app-server", "daemon", "start"])

    def test_stale_socket_left_after_a_restart_starts_the_daemon(self):
        # WSL 重開後舊的 socket 檔還在、沒人在聽：要當成沒開，替它開服務；問話用的 _running_sock 也回 None
        import os, socket, tempfile
        from unittest import mock
        from rooms import dispatch
        home = tempfile.mkdtemp()
        path = dispatch._sock_path(home)
        os.makedirs(os.path.dirname(path))
        dead = socket.socket(socket.AF_UNIX); dead.bind(path); dead.close()     # 檔案在、沒人聽
        self.assertTrue(os.path.exists(path))
        self.assertIsNone(dispatch._running_sock(home))
        with mock.patch.dict(dispatch._daemon_tried, clear=True), \
                mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout="{}", stderr="")) as run:
            dispatch._sock(home)
        self.assertEqual(run.call_count, 1)
        live = socket.socket(socket.AF_UNIX); os.unlink(path); live.bind(path); live.listen(1)
        try:
            self.assertEqual(dispatch._running_sock(home), path)
        finally:
            live.close()

if __name__ == "__main__":
    unittest.main()


class RecalledMemberAccountTest(unittest.TestCase):
    """2026-12-07：第二個 Codex 帳號開的成員被 room on 叫回來，跑到 ~/.codex，而且變唯讀。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.asked = []
        def adapter(kind, sock, request):
            self.asked.append(sock)
            return {"threadRuntimeStatus": {"type": "notLoaded"}}, None
        self.patches = [mock.patch.object(dispatch, "adapter", adapter), mock.patch.object(dispatch, "CODEX_MEMBERS", self._tmp.name),
                        mock.patch.object(dispatch, "ACCOUNTS", ["/h/codex", "/h/codex-b"]),
                        mock.patch.object(dispatch, "NAMES", {"/h/codex": "codex", "/h/codex-b": "codex-b"}),
                        mock.patch.object(dispatch, "_found", lambda d, t: d == dispatch.WSL_SESSIONS),
                        mock.patch.object(dispatch, "_sock", lambda h: h + "/sock"),
                        mock.patch.object(dispatch, "_running_sock", lambda h: h + "/sock"),   # 兩個帳號的背景服務都開著
                        mock.patch.object(dispatch, "CODEX_HOMES", os.path.join(self._tmp.name, "homes"))]
        for p in self.patches:
            p.start()
        with open(os.path.join(self._tmp.name, "t-2.json"), "w") as fh:
            json.dump({"account": "codex-b", "home": "/h/codex-b"}, fh)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self._tmp.cleanup()

    def test_recalled_member_stays_on_its_spawn_account(self):
        with mock.patch.object(dispatch, "_has_quota", lambda h: True):
            kind, sock, why = dispatch.locate("t-2")
        self.assertEqual(sock, "/h/codex-b/sock")
        self.assertEqual(self.asked, ["/h/codex-b/sock"])      # 不去問別的帳號有沒有掛著它

    def test_spawn_account_out_of_quota_does_not_switch(self):
        with mock.patch.object(dispatch, "_has_quota", lambda h: h != "/h/codex-b"):
            kind, sock, why = dispatch.locate("t-2")
        self.assertIsNone(sock)
        self.assertIn("codex-b", why)

    def test_other_threads_still_pick_any_account_with_quota(self):
        with mock.patch.object(dispatch, "_has_quota", lambda h: True):
            kind, sock, why = dispatch.locate("t-other")
        self.assertEqual(sock, "/h/codex/sock")


class SeenAccountTest(unittest.TestCase):
    """2026-12-15：視窗在第二個帳號，換輪時問不到，轉送程式從第一個帳號開了一輪，同一個對話變成兩個服務各跑一份。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.live = {}                     # sock -> 狀態
        self.patches = [
            mock.patch.object(dispatch, "adapter", lambda kind, sock, req: ({"threadRuntimeStatus": {"type": self.live.get(sock, "notLoaded")}}, None)),
            mock.patch.object(dispatch, "CODEX_MEMBERS", self._tmp.name),
            mock.patch.object(dispatch, "CODEX_HOMES", os.path.join(self._tmp.name, "homes")),
            mock.patch.object(dispatch, "ACCOUNTS", ["/h/codex", "/h/codex-b"]),
            mock.patch.object(dispatch, "NAMES", {"/h/codex": "codex", "/h/codex-b": "codex-b"}),
            mock.patch.object(dispatch, "_found", lambda d, t: d == dispatch.WSL_SESSIONS),
            mock.patch.object(dispatch, "_sock", lambda h: h + "/sock"),
            mock.patch.object(dispatch, "_running_sock", lambda h: h + "/sock"),
            mock.patch.object(dispatch, "_has_quota", lambda h: True)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self._tmp.cleanup()

    def test_stays_on_the_account_it_was_last_live_on(self):
        self.live["/h/codex-b/sock"] = "active"
        self.assertEqual(dispatch.locate("t-w")[1], "/h/codex-b/sock")
        self.live.clear()                                     # 換輪的瞬間兩邊都問不到
        self.assertEqual(dispatch.locate("t-w")[1], "/h/codex-b/sock")   # 不換到 codex 去載它

    def test_one_not_loaded_reading_does_not_mark_it_closed(self):
        self.live["/h/codex-b/sock"] = "active"
        dispatch.locate("t-w")
        worker = dispatch.Worker("t-w")
        with mock.patch.object(dispatch.time, "sleep"), mock.patch.object(dispatch.Worker, "hold"), mock.patch.object(dispatch, "window_open", return_value=False):
            self.assertFalse(worker.confirm_closed())         # 隔一下再問：還活著
            self.live.clear()
            self.assertTrue(worker.confirm_closed())          # 兩次都沒載入才算關了


class OfflineTargetsTest(unittest.TestCase):
    """下線的對話不開長連線；下線的 Codex 由主迴圈看使用者回來沒，回來了標回線上。"""

    def test_offline_members_get_no_connection(self):
        agents = [
            {"session": "on-cx", "kind": "codex", "room_id": "R1", "off": None},
            {"session": "off-cx", "kind": "codex", "room_id": "R1", "off": {"at": 100}},
            {"session": "off-cl", "kind": "claude", "room_id": "R1", "off": {"at": 100}},
            {"session": "out", "kind": "claude", "room_id": None, "off": None},
            {"session": "dot", "kind": "dots", "room_id": None, "off": None},
        ]
        wanted, watch = dispatch.targets(agents, {"dot": {}})
        self.assertEqual(wanted, {"on-cx": "codex", "dot": "dots"})
        self.assertEqual(watch, {"off-cx": {"at": 100}})

    def test_user_coming_back_marks_online(self):
        calls = []
        with mock.patch.object(dispatch, "call", side_effect=lambda *a, **k: calls.append((a, k))), \
                mock.patch.object(dispatch, "last_seen", side_effect=lambda s: {"back": 500, "still": 105}[s]):
            dispatch.revive({"back": {"at": 100}, "still": {"at": 100}})
        offs = [k for a, k in calls if a[1] == "/api/off"]
        self.assertEqual(offs, [{"session": "back", "on": 0, "as": "back"}])
