"""本機頁自動拿使用者鑰匙：小幫手讀檔或發一把，別的來源和遠端入口都拿不到。"""
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from rooms import local, owner_key, server, tool_proxy
from rooms.core import USER, Core
from tests.platforms import OSES, simulate

PAGE = "http://127.0.0.1:8775"


class OwnerKey(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.core = Core(self.root / "data")
        self.url = self.listen(server.make_handler(self.core))
        self.helper = self.listen(local.Handler)
        self.dir = self.root / "home" / "keys"
        self.enterContext(mock.patch.object(owner_key, "DIR", str(self.dir)))
        self.enterContext(mock.patch.object(local, "CORE", self.url))
        self.enterContext(mock.patch.object(local, "ORIGINS", {PAGE}))

    def listen(self, handler):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_port}"

    def ask(self, method="POST", **headers):
        headers = {"X-Rooms-Local": "1", "Origin": PAGE} if not headers else headers
        req = urllib.request.Request(self.helper + "/local/owner_key", method=method,
                                     data=b"{}" if method == "POST" else None, headers=headers)
        try:
            with urllib.request.urlopen(req) as resp:
                self.assertEqual(resp.headers["Cache-Control"], "no-store")
                return resp.status, json.load(resp)["key"]
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read().decode()

    def test_issues_once_then_reads_the_file_on_every_system(self):
        for name in OSES:
            with self.subTest(os=name), simulate(name), \
                    mock.patch.object(owner_key, "DIR", str(self.dir / name)):
                status, key = self.ask()
                self.assertEqual((status, self.core.identity_for_key(key)), (200, USER))
                path = self.dir / name / "user.key"
                self.assertEqual(path.read_text(), key + "\n")
                self.assertEqual((path.stat().st_mode & 0o777, path.parent.stat().st_mode & 0o777), (0o600, 0o700))
                count = len(self.core.state["keys"])
                self.assertEqual(self.ask(), (200, key))
                self.assertEqual(len(self.core.state["keys"]), count)

    def test_uses_the_key_the_owner_already_made(self):
        for name in dict.fromkeys(("user", USER)):
            key = self.core.issue_key(USER, USER)["key"]
            owner_key.write(owner_key.path_for(name), key)
            self.assertEqual(self.ask(), (200, key))
            os.unlink(owner_key.path_for(name))

    def test_key_of_another_core_is_kept(self):
        self.core.register("a", "claude", "成員")
        for old in ("belongs-to-another-core", "", "鑰匙", self.core.issue_key(USER, "a")["key"]):
            with self.subTest(old=old[:5]):
                self.dir.mkdir(parents=True, exist_ok=True)
                (self.dir / "user.key").write_text(old, encoding="utf-8")
                status, key = self.ask()
                self.assertEqual((status, self.core.identity_for_key(key)), (200, USER))
                self.assertEqual((self.dir / "user.key").read_text(encoding="utf-8"), old)
                self.assertEqual((self.dir / "user-page.key").read_text(), key + "\n")

    def test_other_pages_get_nothing(self):
        for headers in (dict(Origin=PAGE), {"X-Rooms-Local": "1"}, {"X-Rooms-Local": "1", "Origin": "https://evil.example"},
                        {"X-Rooms-Local": "1", "Origin": "http://127.0.0.1:8792"}, {"X-Rooms-Local": "1", "Origin": "null"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.ask(**headers)[0], 403)
        self.assertEqual(self.ask("GET")[0], 404)
        self.assertFalse(self.dir.exists())
        self.assertFalse(self.core.state.get("keys"))

    def test_remote_entry_never_forwards_it(self):
        self.assertNotIn("/local/owner_key", {*tool_proxy.HELPER_GET, *tool_proxy.HELPER_POST})
        remote = self.listen(server.make_handler(self.core, remote=True))
        with mock.patch.object(local, "CORE", remote):       # 小幫手接的是遠端核心：發不了鑰匙，也不留檔
            self.assertEqual(self.ask()[0], 500)
        self.assertFalse(self.dir.exists())

    def test_core_that_is_down_leaves_nothing(self):
        with mock.patch.object(local, "CORE", "http://127.0.0.1:1"):
            self.assertEqual(self.ask()[0], 500)
        self.assertFalse(self.dir.exists())


if __name__ == "__main__":
    unittest.main()
