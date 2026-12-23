"""本機與遠端使用者可串流附檔，遠端成員沿用 25 MB 限制。"""
import hashlib
import http.client
import io
import json
import os
import tempfile
import threading
import time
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

    def test_apk_is_served_as_an_android_package(self):
        # 手機下載安裝檔要這個型別才會當成可以安裝的 App；容器裡的 mimetypes 不認得 .apk
        path = os.path.join(self._tmp.name, "App.apk")
        with open(path, "wb") as fh:
            fh.write(b"PK\x03\x04apk")
        with mock.patch.object(cli, "BASE", self.base):
            meta = cli.upload_file(self.room, "s-a", path)
        with mock.patch("mimetypes.guess_type", return_value=(None, None)), \
                urllib.request.urlopen(f"{self.base}/api/files/{urllib.request.quote(meta['rel'])}?as={USER}") as resp:
            self.assertEqual(resp.headers["Content-Type"], "application/vnd.android.package-archive")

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
    def test_remote_stream_authenticates_before_reading_and_ignores_as(self):
        remote = self.serve(remote=True)
        member_key = self.core.issue_key(USER, "s-a")["key"]
        with mock.patch.object(self.core, "save_file_stream") as save:
            for headers, status, reason in (
                ({}, 401, "Bearer"),
                ({"Authorization": "Bearer wrong"}, 401, "Bearer"),
                ({"Authorization": f"Bearer {member_key}"}, 403, "25 MB"),
                ({"X-Rooms-Signature": "signature"}, 403, "完整原始本文"),
            ):
                with self.subTest(status=status, reason=reason):
                    req = urllib.request.Request(
                        f"{remote}/api/rooms/{self.room}/upload_raw?name=a.txt&as={USER}",
                        data=b"hi", headers=headers,
                    )
                    with self.assertRaises(urllib.error.HTTPError) as got:
                        urllib.request.urlopen(req, timeout=3)
                    with got.exception as resp:
                        self.assertEqual(resp.code, status)
                        self.assertEqual(resp.headers["Connection"], "close")
                        self.assertIn(reason, json.load(resp)["error"])
            save.assert_not_called()
        self.assertEqual(self.core.room_files(USER, self.room), [])

    def test_remote_user_can_stream_two_gib(self):
        remote = self.serve(remote=True)
        key = self.core.issue_key(USER, USER)["key"]
        folder = self.core.data / "files" / self.room
        length = 2 * 1024 ** 3
        chunk = b"x" * (1 << 20)
        conn = http.client.HTTPConnection(urllib.parse.urlsplit(remote).netloc, timeout=10)
        self.addCleanup(conn.close)
        conn.putrequest("POST", f"/api/rooms/{self.room}/upload_raw?name=large.bin&as=s-a")
        conn.putheader("Authorization", f"Bearer {key}")
        conn.putheader("Content-Length", str(length))
        conn.endheaders()
        conn.send(chunk)
        deadline = time.monotonic() + 5
        while not list(folder.glob("*.part")) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(list(folder.glob("*.part")), "核心應該在完整本文抵達前就開始寫檔")
        self.assertEqual(self.core.room_files(USER, self.room), [])
        for _ in range(length // len(chunk) - 2):
            conn.send(chunk)
        conn.send(b"y" * len(chunk))
        with conn.getresponse() as resp:
            self.assertEqual(resp.status, 200)
            meta = json.load(resp)["result"]
        self.assertEqual(meta["size"], length)
        self.assertEqual(self.core.room_files(USER, self.room)[0]["by"], USER)
        with (self.core.data / "files" / meta["rel"]).open("rb") as uploaded:
            self.assertEqual(uploaded.read(len(chunk)), chunk)
            self.assertEqual(uploaded.seek(-len(chunk), os.SEEK_END), length - len(chunk))
            self.assertEqual(uploaded.read(), b"y" * len(chunk))
        self.assertFalse(list(folder.glob("*.part")))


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
