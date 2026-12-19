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
