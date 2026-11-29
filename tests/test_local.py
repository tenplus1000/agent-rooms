import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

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


class OpenClaudeScriptTest(unittest.TestCase):
    def test_no_prompt_means_plain_resume(self):
        import os, tempfile
        from rooms import dispatch
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"HOME": d}), \
                mock.patch.object(dispatch, "CLAUDE_OPEN", "true"), mock.patch.object(dispatch.subprocess, "Popen"):
            dispatch.open_claude("s9", "x", "/home/x/教學 實踐", None, prompt=None)
            script = open(os.path.join(d, ".local/state/agent-rooms/reopen-s9.sh")).read()
        self.assertTrue(script.rstrip().endswith("--resume s9"), script)
        self.assertIn("cd '/home/x/教學 實踐' || cd ~", script)      # 中文、空白的資料夾照原樣，不寫成 \\uXXXX
