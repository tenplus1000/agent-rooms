"""附件下載票：瀏覽器自己下載一個真網址，檔名由回應標頭帶。
起因 2026-12-23：手機上下載附件，檔名變成 3f2e76cb-….apk（頁面抓成 blob 再存，安卓不看 blob 網址的檔名）。"""
import io
import json
import os
import re
import unittest
import urllib.error
import urllib.request
from unittest import mock
from urllib.parse import quote, unquote

from rooms.core import Core
from rooms.identity import USER
from tests import test_big_upload

NAME = "季報 最終版 100%.apk"


class DownloadTicketTest(unittest.TestCase):
    setUp_base = test_big_upload.BigUploadTest.setUp
    serve = test_big_upload.BigUploadTest.serve
    tearDown = test_big_upload.BigUploadTest.tearDown

    def setUp(self):
        self.setUp_base()
        self.blob = os.urandom(200_000) + b"tail"
        self.rel = self.put(NAME, self.blob)
        self.remote = self.serve(remote=True)
        self.key = self.core.issue_key(USER, USER)["key"]

    def put(self, name, blob):
        return self.core.save_file_stream("s-a", self.room, name, io.BytesIO(blob), len(blob))["rel"]

    def http(self, url, headers=None, body=None):
        req = urllib.request.Request(url, headers=headers or {}, data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.headers, error.read()

    def ticket(self, base=None, rel=None, headers=None, **more):
        base = base or self.remote
        headers = {"Authorization": f"Bearer {self.key}"} if headers is None and base == self.remote else headers
        status, _, body = self.http(f"{base}/api/files/ticket", {**(headers or {}), "Content-Type": "application/json"},
                                    {"rel": rel or self.rel, "as": USER, **more})
        body = json.loads(body)
        return base + body["result"]["url"] if status == 200 else (status, body["error"])

    def saved_name(self, headers):
        """瀏覽器照 RFC 6266 讀到的檔名。"""
        self.assertTrue(headers["Content-Disposition"].startswith("attachment;"))
        return unquote(re.search(r"; filename\*=UTF-8''(\S+)$", headers["Content-Disposition"]).group(1))

    def test_both_entries_send_the_original_name(self):
        for base in (self.base, self.remote):
            with self.subTest(base=base):
                url = self.ticket(base)
                self.assertNotIn(self.key, url)
                status, headers, body = self.http(url)               # 不帶鑰匙，跟瀏覽器的下載一樣
                self.assertEqual((status, body), (200, self.blob))
                self.assertIn("filename*=UTF-8''" + quote(NAME, safe=""), headers["Content-Disposition"])
                self.assertEqual(headers["Content-Type"], "application/vnd.android.package-archive")

    def test_name_cannot_break_the_header_or_hide_the_extension(self):
        for given, want in (('a"b;c\r\nX-Evil: 1.txt', "a_b;c_X-Evil_ 1.txt"), ("../../etc/passwd", ".._.._etc_passwd"),
                            ("照片\u202egnp.exe", "照片_gnp.exe"), ("..", "file"), ("a" * 300 + ".pdf", "a" * 196 + ".pdf")):
            with self.subTest(given=given[:20]):
                status, headers, _ = self.http(self.ticket(rel=self.put(given, b"x")))
                self.assertEqual((status, self.saved_name(headers)), (200, want))
                self.assertIsNone(headers["X-Evil"])

    def test_used_ticket_only_continues_the_same_download(self):
        url = self.ticket()
        status, headers, _ = self.http(url)
        self.assertEqual(status, 200)
        etag, cut = headers["ETag"], 70_001
        self.assertEqual(self.http(url)[0], 403)                      # 只有網址：用過就沒了
        self.assertEqual(self.http(url, {"Range": f"bytes={cut}-"})[0], 403)
        self.assertEqual(self.http(url, {"Range": f"bytes={cut}-", "If-Range": '"guess"'})[0], 403)
        for proof in ("If-Range", "If-Match"):                        # Chrome、安卓系統的下載管理
            status, headers, body = self.http(url, {"Range": f"bytes={cut}-", proof: etag})
            self.assertEqual((status, body), (206, self.blob[cut:]), proof)
            self.assertEqual(headers["ETag"], etag)
        self.assertNotEqual(self.http(self.ticket())[1]["ETag"], etag)

    def test_expired(self):
        clock = [1000.0]
        with mock.patch("rooms.core.time.monotonic", lambda: clock[0]):
            late = self.core.download_ticket(USER, self.rel)["url"]
            began = self.core.download_ticket(USER, self.rel)["url"]
            etag = self.http(self.base + began)[1]["ETag"]
            clock[0] += Core.DOWNLOAD_START_SECONDS
            self.assertEqual(self.http(self.base + late)[0], 403)
            resume = {"Range": "bytes=5-", "If-Range": etag}
            self.assertEqual(self.http(self.base + began, resume)[0], 206)
            clock[0] += Core.DOWNLOAD_RESUME_SECONDS
            self.assertEqual(self.http(self.base + began, resume)[0], 403)

    def test_only_for_that_file(self):
        other = self.put("別的.txt", b"other")
        prefix = self.ticket().rsplit("/", 1)[0]
        for swapped in (quote("別的.txt"), quote(other, safe=""), quote(other), ""):
            self.assertEqual(self.http(f"{prefix}/{swapped}")[0], 403, swapped)
        self.assertEqual(self.http(f"{prefix}/{quote(NAME, safe='')}")[0], 200)     # 猜錯不會把票用掉
        url = self.ticket()
        path = self.core.data / "files" / self.rel
        path.write_bytes(b"swapped")                                  # 領票之後檔案被換掉
        self.assertEqual(self.http(url)[0], 403)
        url = self.ticket()
        path.unlink()
        self.assertEqual(self.http(url)[0], 404)

    def test_who_may_get_one_and_revoking_the_key(self):
        member = self.core.issue_key(USER, "s-a")["key"]
        self.assertEqual(self.ticket(headers={})[0], 401)
        self.assertEqual(self.ticket(headers={"Authorization": f"Bearer {member}"})[0], 403)
        self.assertEqual(self.ticket(self.base, **{"as": "s-a"})[0], 403)
        self.assertEqual(self.ticket(rel="../state.json")[0], 404)
        self.assertEqual(self.http(f"{self.remote}/api/download/guess/{quote(NAME)}")[0], 403)
        url, started = self.ticket(), self.ticket()
        etag = self.http(started)[1]["ETag"]
        self.core.revoke_keys(USER, USER)
        self.assertEqual(self.http(url)[0], 403)
        self.assertEqual(self.http(started, {"Range": "bytes=5-", "If-Range": etag})[0], 403)

    def test_tickets_are_capped(self):
        with mock.patch.object(Core, "DOWNLOAD_MAX", 3):
            urls = [self.ticket() for _ in range(5)]
        self.assertEqual([self.http(u)[0] for u in urls], [403, 403, 200, 200, 200])


if __name__ == "__main__":
    unittest.main()
