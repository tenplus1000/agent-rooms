import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from tests.platforms import covers, simulate

from rooms import local


class LocalHelperTest(unittest.TestCase):
    """本機小幫手綁 127.0.0.1，但任何網頁都連得到：沒帶標頭、來源不在名單的一律擋。"""

    def setUp(self):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), local.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self._p = mock.patch.object(local, "ORIGINS", {"http://localhost:8775"})
        self._p.start()

    def tearDown(self):
        self._p.stop()
        self.srv.shutdown()

    def get(self, path, headers):
        req = urllib.request.Request(self.url + path, headers=headers)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read()), r.headers
        except urllib.error.HTTPError as e:
            return e.code, None, e.headers

    def test_needs_header_and_known_origin(self):
        ok = {"X-Rooms-Local": "1", "Origin": "http://localhost:8775"}
        self.assertEqual(self.get("/local/caps", {"Origin": "http://localhost:8775"})[0], 403)
        self.assertEqual(self.get("/local/caps", {"X-Rooms-Local": "1", "Origin": "http://evil.example"})[0], 403)
        with mock.patch.object(local, "caps", return_value={"acc": False, "jl": False}):
            status, body, headers = self.get("/local/caps", ok)
        self.assertEqual((status, body), (200, {"acc": False, "jl": False}))
        self.assertEqual(headers["Access-Control-Allow-Origin"], "http://localhost:8775")

    def test_window_batch_checks_only_requested_candidates(self):
        headers = {"X-Rooms-Local": "1", "Origin": "http://localhost:8775"}
        req = urllib.request.Request(self.url + "/local/windows", headers=headers,
                                     data=b'{"sessions":["a","b","c","inactive","a"]}')
        with mock.patch.object(local.os, "listdir", side_effect=[["a.pid", "c.pid", "other.pid"], ["b"]]), \
             mock.patch.object(local, "window_state", side_effect=lambda s: {"background": s == "a", "pending": s == "b"}) as check:
            with urllib.request.urlopen(req) as r:
                self.assertEqual(json.load(r), {"a": {"background": True, "pending": False},
                                                "b": {"background": False, "pending": True}})
            self.assertCountEqual(check.call_args_list, [mock.call(s) for s in ("a", "b", "c")])

    def test_add_key_goes_through_the_same_gate(self):
        body = json.dumps({"name": "n", "key": "sk-or-v1-" + "f" * 64}).encode()
        def post(headers):
            req = urllib.request.Request(self.url + "/local/keys/add", data=body, method="POST", headers=headers)
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, None
        with mock.patch("rooms.keyswitch.add", return_value={"configured": True}) as add:
            self.assertEqual(post({"Origin": "http://localhost:8775"})[0], 403)
            self.assertEqual(post({"X-Rooms-Local": "1", "Origin": "http://evil.example"})[0], 403)
            add.assert_not_called()
            self.assertEqual(post({"X-Rooms-Local": "1", "Origin": "http://localhost:8775"}), (200, {"configured": True}))
            add.assert_called_once_with("n", "sk-or-v1-" + "f" * 64)
        with mock.patch("rooms.keyswitch.add", side_effect=ValueError("看起來不是 OpenRouter key")):
            self.assertEqual(post({"X-Rooms-Local": "1", "Origin": "http://localhost:8775"})[0], 400)

    def test_decide_rejects_unknown_choice(self):
        req = urllib.request.Request(self.url + "/local/decide", data=b'{"choice": "maybe"}', method="POST",
                                     headers={"X-Rooms-Local": "1", "Origin": "http://localhost:8775"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req)
        self.assertEqual(cm.exception.code, 400)


class LooseSuggestionsTest(unittest.TestCase):
    def test_lists_only_suggestions_no_shown_member_can_carry(self):
        rows = [{"id": "a", "subject": {"session": "s1"}}, {"id": "b", "subject": {"memory_entry": "e1", "file": "x.md"}},
                {"id": "c", "subject": {"session": "gone"}}, {"id": "d"}]
        with mock.patch.object(local, "jl_dir", return_value="/x"), mock.patch.object(local, "jl", return_value=rows):
            self.assertEqual([x["id"] for x in local.loose(["s1"])], ["b", "c", "d"])
        with mock.patch.object(local, "jl_dir", return_value=None):
            self.assertEqual(local.loose(["s1"]), [])


if __name__ == "__main__":
    unittest.main()


class OpenWindowTest(unittest.TestCase):
    """房間頁面的「開視窗」：已經開著的不重開；找得到紀錄就用原本的資料夾、帳號 resume，而且不送任何話。"""

    def test_does_not_open_a_second_window(self):
        from rooms import dispatch
        with mock.patch.object(dispatch, "claude_alive", return_value=True), \
                mock.patch.object(dispatch, "open_claude") as opened:
            self.assertFalse(local.open_window("s1")["opened"])
        opened.assert_not_called()

    def test_resumes_in_its_own_folder_without_a_prompt(self):
        from rooms import dispatch
        with mock.patch.object(dispatch, "claude_alive", return_value=False), \
                mock.patch.object(dispatch, "claude_transcript", return_value=("/t.jsonl", "/work", "auto", "/h")), \
                mock.patch.object(dispatch, "open_claude", return_value=None) as opened:
            self.assertTrue(local.open_window("s1")["opened"])
        opened.assert_called_once_with("s1", "s1", "/work", "auto", "/h", prompt=None)

    def test_no_transcript_on_this_machine(self):
        from rooms import dispatch
        with mock.patch.object(dispatch, "claude_alive", return_value=False), \
                mock.patch.object(dispatch, "claude_transcript", return_value=None):
            self.assertFalse(local.open_window("s1")["opened"])


class OpenAfterTest(unittest.TestCase):
    """成員在背景跑一輪時：鈕變「做完自動開」，按了記下來，那一輪跑完就開；視窗判斷要扣掉背景那個 claude -p。"""

    def setUp(self):
        import tempfile
        from rooms import dispatch
        self._tmp = tempfile.TemporaryDirectory()
        self.saved = dispatch.CLAUDE_MEMBERS
        dispatch.CLAUDE_MEMBERS = self._tmp.name

    def tearDown(self):
        from rooms import dispatch
        dispatch.CLAUDE_MEMBERS = self.saved
        self._tmp.cleanup()

    def test_background_turn_is_not_called_an_open_window(self):
        from rooms import dispatch
        with mock.patch.object(dispatch, "claude_transcript", return_value=("/t.jsonl", "/work", "auto", "/h")), \
                mock.patch.object(dispatch, "claude_running", return_value=True), \
                mock.patch.object(dispatch, "open_claude") as opened:
            got = local.open_window("s1")
        self.assertTrue(got["background"])
        self.assertNotIn("已經有視窗", got["why"])
        opened.assert_not_called()

    def test_window_check_leaves_out_the_background_process(self):
        from rooms import dispatch
        with mock.patch.object(dispatch, "background_pid", return_value=123), \
                mock.patch.object(dispatch, "claude_alive", return_value=False) as alive:
            self.assertFalse(dispatch.window_alive("s1"))
        alive.assert_called_once_with("s1", exclude=(123,))

    def test_open_after_waits_for_the_turn_then_opens_once(self):
        import os
        from rooms import dispatch
        running = [True]
        with mock.patch.object(dispatch, "claude_running", side_effect=lambda s: running[0]), \
                mock.patch.object(local, "open_window", return_value={"opened": True}) as opened, \
                mock.patch.object(local, "threading") as th:
            self.assertEqual(local.open_after("s1"), {"queued": True})
            self.assertTrue(local.window_state("s1")["pending"])
            local._watch_open_after(poll=0) if False else None
            opened.assert_not_called()
            running[0] = False
            local._watch_open_after(poll=0)
        opened.assert_called_once_with("s1")
        self.assertFalse(os.path.exists(dispatch.open_after_path("s1")))

    def test_open_after_when_not_running_just_opens(self):
        from rooms import dispatch
        with mock.patch.object(dispatch, "claude_running", return_value=False), \
                mock.patch.object(local, "open_window", return_value={"opened": True}) as opened:
            self.assertEqual(local.open_after("s1"), {"opened": True})
        opened.assert_called_once_with("s1")


class OpenClaudeScriptTest(unittest.TestCase):
    def test_no_prompt_means_plain_resume(self):
        import os, tempfile
        from rooms import dispatch
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"HOME": d}), \
                mock.patch.object(dispatch, "CLAUDE_OPEN", "true"), mock.patch.object(dispatch.subprocess, "Popen"), \
                mock.patch.object(dispatch, "CLAUDE_MEMBERS", os.path.join(d, "members")):
            dispatch.open_claude("s9", "x", "/home/x/教學 實踐", None, prompt=None)
            script = open(os.path.join(d, ".local/state/agent-rooms/reopen-s9.sh")).read()
        self.assertTrue(script.rstrip().endswith("--resume s9"), script)
        self.assertIn("cd '/home/x/教學 實踐' || cd ~", script)      # 中文、空白的資料夾照原樣，不寫成 \\uXXXX


class OpenWindowAccountTest(unittest.TestCase):
    """「開視窗」旁的帳號選單：選了就照那個帳號開，沒選照原本的帳號；只認列出來的帳號名字。"""

    def setUp(self):
        from rooms import dispatch
        self.dispatch = dispatch
        rows = {"claude": [{"name": "claude", "home": "/h/.claude"}, {"name": "claude2", "home": "/h/.claude-2"}],
                "codex": [{"name": "codex", "home": "/h/.codex"}, {"name": "codex-b", "home": "/h/.codex-b"}]}
        self.p = mock.patch.object(dispatch, "window_accounts", side_effect=lambda kind: rows.get(kind, []))
        self.p.start()
        self.addCleanup(self.p.stop)

    def test_claude_opens_on_the_chosen_account(self):
        d = self.dispatch
        with mock.patch.object(d, "claude_running", return_value=False), mock.patch.object(d, "window_alive", return_value=False), \
                mock.patch.object(d, "claude_transcript", return_value=("/t.jsonl", "/work", "auto", "/h/.claude", "auto")), \
                mock.patch.object(d, "open_claude", return_value=None) as opened:
            self.assertTrue(local.open_window("s1", "claude2")["opened"])
            opened.assert_called_once_with("s1", "s1", "/work", "auto", "/h/.claude-2", prompt=None)
            with self.assertRaises(ValueError):
                local.open_window("s1", "/etc")

    def test_codex_opens_on_the_chosen_account(self):
        d = self.dispatch
        from rooms import windows
        with mock.patch.object(d, "claude_transcript", return_value=None), \
                mock.patch.object(d, "codex_target", return_value=("/h/.codex", "/w")), \
                mock.patch.object(d, "window_open", return_value=False), mock.patch.object(windows, "codex_open", return_value=set()), \
                mock.patch.object(d, "open_codex", return_value=None) as opened:
            local.open_window("th", "codex-b")
            local.open_window("th")
        self.assertEqual([c.args[2] for c in opened.call_args_list], ["/h/.codex-b", "/h/.codex"])

    def test_caps_lists_each_kind_separately(self):
        with mock.patch.object(self.dispatch, "refresh_accounts"):
            self.assertEqual(local.window_accounts(), {"claude": ["claude", "claude2"], "codex": ["codex", "codex-b"]})

    def test_account_goes_through_the_http_endpoint(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), local.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/local/open", method="POST",
                                     data=b'{"session":"s1","account":"claude2"}',
                                     headers={"X-Rooms-Local": "1", "Origin": "http://localhost:8775"})
        with mock.patch.object(local, "ORIGINS", {"http://localhost:8775"}), \
                mock.patch.object(local, "open_window", return_value={"opened": True}) as opened:
            with urllib.request.urlopen(req) as r:
                self.assertEqual(json.load(r), {"opened": True})
        opened.assert_called_once_with("s1", "claude2")



class OwnScopeTest(unittest.TestCase):
    """從頁面開的工具：有 systemd 的 Linux／WSL 放進自己的 scope（小幫手重啟不連帶殺掉），macOS 直接開。"""

    def systemd(self):
        from rooms import local
        return [mock.patch.object(local.shutil, "which", return_value="/usr/bin/systemd-run"),
                mock.patch.object(local.os.path, "isdir", return_value=True),
                mock.patch.dict(local.os.environ, {"XDG_RUNTIME_DIR": "/run/user/1000"})]

    @covers("rooms.local._own_scope", os="darwin")
    def test_macos_opens_directly(self):
        from rooms import local
        with simulate("darwin"):
            self.assertEqual(local._own_scope("K1"), [])

    @covers("rooms.local._own_scope", os=("wsl", "linux"))
    def test_linux_and_wsl_use_their_own_scope(self):
        from rooms import local
        for system in ("wsl", "linux"):
            patches = self.systemd()
            with simulate(system), patches[0], patches[1], patches[2]:
                got = local._own_scope("K1")
            self.assertEqual(got[:5], ["systemd-run", "--user", "--scope", "--quiet", "--collect"], system)
            self.assertTrue(got[5].startswith("--unit=rooms-tool-K1-"), system)
            with simulate(system), mock.patch.object(local.shutil, "which", return_value=None):
                self.assertEqual(local._own_scope("K1"), [], system)      # 沒有 systemd 就照舊直接開


class RunningCountTest(unittest.TestCase):
    """帳號的「在跑 N 個」只算此刻真的在跑一輪的成員；在房裡、沒標下線但閒著的不算（2026-12-22）。"""

    def test_only_members_running_a_turn_count(self):
        from rooms import local, dispatch
        rows = [{"name": "claude"}]
        agents = [{"session": "busy", "name": "在跑的", "room_id": "R1"},
                  {"session": "idle", "name": "閒著的", "room_id": "R1"}]

        class Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps({"result": {"agents": agents}}).encode()

        with mock.patch("rooms.quota.all_usage", return_value=rows), \
                mock.patch("urllib.request.urlopen", return_value=Resp()), \
                mock.patch.object(local, "member_accounts", return_value={"busy": "claude", "idle": "claude"}), \
                mock.patch.object(dispatch, "running_sessions", return_value={"busy"}):
            got = local.accounts_view()
        self.assertEqual((got[0]["running"], got[0]["running_names"]), (1, ["在跑的"]))
