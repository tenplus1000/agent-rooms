"""本機附檔改成串流：超過 25 MB 的影片也收得下、讀得回來；遠端入口和遠端成員照舊 25 MB。"""
import hashlib
import io
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from rooms import cli
from rooms.core import Core, RoomError
from rooms.identity import USER
from rooms.server import make_handler


class BigUploadTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(os.path.join(self._tmp.name, "data"))
        self.servers = []
        self.base = self.serve(remote=False)
        self.core.register("s-a", "claude", "甲")
        self.room = self.core.create_room("s-a", "房")["room_id"]
        self.core.move("s-a", "s-a", self.room)

    def serve(self, remote):
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core, remote=remote))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def tearDown(self):
        for s in self.servers:
            s.shutdown()
            s.server_close()
        self._tmp.cleanup()

    def test_a_file_over_25mb_goes_in_and_comes_back_whole(self):
        path = os.path.join(self._tmp.name, "片.mp4")
        blob = os.urandom(1 << 20) * 30                       # 30 MB，舊的上限是 25 MB
        with open(path, "wb") as fh:
            fh.write(blob)
        with mock.patch.object(cli, "BASE", self.base):
            meta = cli.upload_file(self.room, "s-a", path)
        self.assertEqual((meta["size"], meta["type"]), (len(blob), "video/mp4"))
        rows = self.core.room_files(USER, self.room)
        self.assertEqual([r["rel"] for r in rows], [meta["rel"]])
        with urllib.request.urlopen(f"{self.base}/api/files/{urllib.request.quote(meta['rel'])}?as={USER}") as resp:
            self.assertEqual(int(resp.headers["Content-Length"]), len(blob))
            self.assertEqual(hashlib.sha256(resp.read()).digest(), hashlib.sha256(blob).digest())
        self.assertFalse([p for p in os.listdir(os.path.join(self.core.data, "files", self.room)) if p.endswith(".part")])

    def test_limits_and_who_may_stream(self):
        with mock.patch.object(Core, "LOCAL_FILE_LIMIT", 10):
            with self.assertRaises(RoomError):
                self.core.save_file_stream("s-a", self.room, "大.bin", io.BytesIO(b"x" * 11), 11)
        with self.assertRaises(RoomError):                   # 本文沒收完：不留半截檔
            self.core.save_file_stream("s-a", self.room, "斷.bin", io.BytesIO(b"x" * 5), 10)
        self.assertEqual(self.core.room_files(USER, self.room), [])
        with mock.patch.object(Core, "_is_remote", lambda self, actor: actor == "s-a"):
            with self.assertRaises(RoomError):
                self.core.save_file_stream("s-a", self.room, "a.txt", io.BytesIO(b"hi"), 2)
        remote = self.serve(remote=True)                    # 遠端入口不開串流上傳
        req = urllib.request.Request(f"{remote}/api/rooms/{self.room}/upload_raw?name=a.txt", data=b"hi", method="POST",
                                     headers={"Authorization": "Bearer nope"})
        with self.assertRaises(urllib.error.HTTPError) as got:
            urllib.request.urlopen(req)
        self.assertIn(got.exception.code, (401, 403))


class RemoteDownloadTest(unittest.TestCase):
    """遠端入口下載房間資料夾的大檔：一塊一塊送、收 Range 續傳；權限照舊（看不到那間房就拿不到）。
    起因 2026-12-20：雲端成員下載 69 MB 影片每次到約 45 MB 就斷，Range 也接不起來。"""

    setUp_base = BigUploadTest.setUp
    serve = BigUploadTest.serve
    tearDown = BigUploadTest.tearDown

    def setUp(self):
        self.setUp_base()
        self.blob = os.urandom(1 << 20) * 3 + b"tail"
        self.rel = self.core.save_file_stream("s-a", self.room, "片.mp4", io.BytesIO(self.blob), len(self.blob))["rel"]
        self.remote = self.serve(remote=True)
        self.key = self.core.issue_key(USER, "s-a")["key"]        # 甲之後算遠端成員（雲端助理那樣）

    def get(self, rng=None, key=None):
        req = urllib.request.Request(f"{self.remote}/api/files/{urllib.request.quote(self.rel)}",
                                     headers={"Authorization": f"Bearer {key or self.key}", **({"Range": rng} if rng else {})})
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as error:
            return error.code, dict(error.headers), error.read()

    def test_whole_file_streams_over_the_remote_entry(self):
        status, headers, body = self.get()
        self.assertEqual((status, headers["Accept-Ranges"], body), (200, "bytes", self.blob))

    def test_range_resumes_where_it_broke(self):
        cut = 45 * 1024 + 7
        status, headers, body = self.get(f"bytes={cut}-")
        self.assertEqual((status, headers["Content-Range"], body), (206, f"bytes {cut}-{len(self.blob) - 1}/{len(self.blob)}", self.blob[cut:]))
        self.assertEqual(self.get("bytes=0-9")[2], self.blob[:10])
        self.assertEqual(self.get("bytes=-4")[2], b"tail")
        self.assertEqual(self.get(f"bytes={len(self.blob)}-")[0], 416)

    def test_permission_and_key_still_checked(self):
        self.assertEqual(self.get(key="wrong")[0], 401)
        self.core.register("s-b", "claude", "乙")
        other = self.core.issue_key(USER, "s-b")["key"]
        self.assertEqual(self.get(key=other)[0], 403)                 # 乙不在那間房
