"""跑在別台機器的成員：大檔分段上傳、轉述時順手存原話、別人看得出它在別台。"""
import base64
import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from rooms import cli, server
from rooms.core import USER, Core, RoomError
from tests.http_case import request_bytes
from tests.test_sigauth import sign, ssh_line

ID = "video-0001"


def b64(data):
    return base64.b64encode(data).decode()


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.core = Core(self._tmp.name)
        self.priv = Ed25519PrivateKey.generate()          # 測試用的假鑰匙
        self.core.register("m1", "muse", "遠端助理")
        self.core.register("m2", "claude", "本機")
        self.core.register("m3", "dots", "代收發的")
        self.core.add_pubkey(USER, "m1", ssh_line(self.priv))
        self.room = self.core.create_room(USER, "發文")["room_id"]
        for sid in ("m1", "m2", "m3"):
            self.core.move(USER, sid, self.room)

    def signed(self, target, payload):
        server.NONCES.seen.clear()
        body = json.dumps(payload, ensure_ascii=False).encode()
        headers = {**sign(self.priv, "POST", target, body), "Content-Type": "application/json"}
        status, raw = request_bytes(server.make_handler(self.core, remote=True), "POST", target, headers, body, timeout=5)
        return status, json.loads(raw)

    def files(self):
        return self.core.room_files(USER, self.room)

    def parts(self):
        return sorted((self.core.data / "files" / ".uploads").glob("*/*"))


class PartUpload(Base):
    def part(self, data, offset, final=False, actor="m1", upload=ID, name="參考.mp4"):
        return self.core.save_file(actor, self.room, name, b64(data), upload, offset, final)

    def test_signed_parts_become_one_room_file(self):
        target, blob = f"/api/rooms/{self.room}/upload", os.urandom(25)
        with mock.patch.object(Core, "FILE_LIMIT", 10):
            for offset in (0, 10):
                status, out = self.signed(target, {"name": "參考.mp4", "upload": ID, "offset": offset, "data": b64(blob[offset:offset + 10])})
                self.assertEqual((status, out["result"]), (200, {"upload": ID, "received": offset + 10}))
                self.assertEqual(self.files(), [])                      # 沒收完：房間裡看不到
            status, out = self.signed(target, {"name": "參考.mp4", "upload": ID, "offset": 20, "data": b64(blob[20:]), "final": True})
        meta = out["result"]
        self.assertEqual((status, set(meta), meta["name"], meta["size"], meta["type"]),
                         (200, {"rel", "name", "size", "type"}, "參考.mp4", 25, "video/mp4"))
        self.assertEqual((self.core.data / "files" / meta["rel"]).read_bytes(), blob)
        self.assertEqual([(r["rel"], r["by"]) for r in self.files()], [(meta["rel"], "m1")])
        self.assertEqual(self.parts(), [])
        self.core.post("m1", self.room, "影片", files=[meta])            # 跟一般附件一樣附得上

    def test_wrong_offset_says_how_much_arrived(self):
        self.part(b"12345", 0)
        for offset in (0, 3, 9):                                         # 重送、重疊、漏段
            status, out = self.signed(f"/api/rooms/{self.room}/upload",
                                      {"name": "參考.mp4", "upload": ID, "offset": offset, "data": b64(b"xx")})
            self.assertEqual((status, out["ok"], out["received"]), (409, False, 5))
            self.assertIn("5", out["error"])
        rel = self.part(b"678", 5, final=True)["rel"]                    # 照它說的接著傳
        self.assertEqual((self.core.data / "files" / rel).read_bytes(), b"12345678")

    def test_same_part_twice_at_once_is_kept_once(self):
        got, gate = [], threading.Barrier(4)

        def send():
            gate.wait()
            try:
                got.append(self.part(b"x" * 1000, 0)["received"])
            except RoomError as error:
                got.append(error.data)
        threads = [threading.Thread(target=send) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(got, key=str), sorted([1000] + [{"received": 1000}] * 3, key=str))

    def test_total_limit_and_bad_fields(self):
        with mock.patch.object(Core, "LOCAL_FILE_LIMIT", 8):
            self.part(b"12345", 0)
            with self.assertRaises(RoomError):
                self.part(b"6789", 5)
        for bad in ({"upload": "../../R1"}, {"upload": "short"}, {"upload": 12345678}, {"offset": -1}, {"offset": "0"}, {"offset": True}):
            with self.subTest(bad), self.assertRaises(RoomError):
                self.part(b"x", **{"offset": 0, "upload": "other-0001", **bad})
        with self.assertRaises(RoomError):
            self.part(b"", 0, final=True, upload="empty-0001")
        self.part(b"", 5, final=True)                                   # 最後只說「傳完了」也行
        self.assertEqual([r["size"] for r in self.files()], [5])

    def test_type_is_checked_from_the_first_part_to_the_last(self):
        with self.assertRaises(RoomError):
            self.part(b"x", 0, name="run.sh")
        self.assertEqual(self.parts(), [])
        self.part(b"x", 0)
        with self.assertRaises(RoomError):
            self.part(b"y", 1, final=True, name="run.sh")               # 最後一段才換名字也不行
        for name in ("a.zip", "a.exe", "a.apk"):
            with self.assertRaises(RoomError):
                self.core.save_file("m1", self.room, name, b64(b"x"))
        for name in ("a.mp3", "a.MOV", "a.docx", "a.heic"):
            self.core.save_file("m1", self.room, name, b64(b"x"))
        self.part(b"x", 0, True, actor="m2", name="tool.sh")            # 本機成員、使用者也能分段，不限類型
        self.part(b"x", 0, True, actor=USER, name="tool.zip")

    def test_identities_do_not_share_parts(self):
        self.part(b"mine", 0)
        self.part(b"theirs", 0, actor="m2")                              # 同一個 id，各自一份
        rel = next(p for p in self.parts() if p.read_bytes() == b"mine").relative_to(self.core.data / "files").as_posix()
        for path in (rel, f"{self.room}/../{rel}"):
            with self.subTest(path), self.assertRaises(RoomError):
                self.core.file_for("m2", path)

    def test_a_room_path_cannot_reach_another_room(self):
        other = self.core.create_room(USER, "別間")["room_id"]
        rel = self.core.save_file(USER, other, "私.txt", b64(b"x"))["rel"]
        for call in (self.core.file_for, self.core.read_file):
            with self.assertRaises(RoomError):
                call("m1", f"{self.room}/../{rel}")

    def test_leftovers_are_removed_after_a_day(self):
        self.part(b"old", 0, upload="old-000001")
        old = self.parts()[0]
        os.utime(old, (time.time() - 25 * 3600,) * 2)
        self.part(b"new", 0, actor="m2")
        self.assertFalse(old.parent.exists())
        self.assertEqual([p.read_bytes() for p in self.parts()], [b"new"])

    def test_a_failed_write_can_be_continued(self):
        self.part(b"12345", 0)
        real = open

        def full_disk(path, mode="r", *a, **k):
            fh = real(path, mode, *a, **k)
            if mode == "ab":
                fh.write(b"67")                                          # 寫了一半
                fh.close()
                raise OSError("No space left on device")
            return fh
        with mock.patch("builtins.open", full_disk), self.assertRaises(OSError):
            self.part(b"6789", 5)
        self.assertEqual(self.part(b"6789", 5)["received"], 9)

    def test_too_big_explains_the_parts(self):
        with mock.patch.object(Core, "FILE_LIMIT", 10), self.assertRaises(RoomError) as got:
            self.core.save_file("m1", self.room, "a.mp4", b64(b"x" * 11))
        for word in ("upload", "offset", "final", "data"):
            self.assertIn(word, str(got.exception))


class QuotesWithSaidAt(Base):
    SAID = "影片放到發文房的資料夾"

    def post(self, actor, *quotes):
        return self.core.post(actor, self.room, "他交代的", quotes=list(quotes))["quotes"]

    def stored(self):
        return [json.loads(line) for p in (self.core.data / "turns-remote").glob("*/*.jsonl")
                for line in p.read_text(encoding="utf-8").splitlines()]

    def test_remote_quote_is_stored_and_found_in_one_call(self):
        q = {"text": self.SAID, "said_at": "2026-12-25T08:00:00+08:00"}
        status, out = self.signed(f"/api/rooms/{self.room}/post", {"text": "他交代的", "quotes": [q]})
        mark = out["result"]["quotes"][0]
        self.assertEqual((status, mark["found"], mark["kind"], mark["place"]), (200, True, "uploaded", "m1"))
        self.assertTrue(self.post("m1", {**q, "at": q["said_at"]})[0]["found"])     # 連 at 一起帶也對得上
        self.assertEqual([(r["text"], r["said_at"], r["who"]) for r in self.stored()], [(self.SAID, q["said_at"], "user")])   # 只存一次

    def test_without_said_at_nothing_is_stored(self):
        self.assertFalse(self.post("m1", {"text": self.SAID})[0]["found"])
        self.assertFalse(self.post("m1", self.SAID)[0]["found"])
        self.assertEqual(self.stored(), [])

    def test_local_member_cannot_store_this_way(self):
        self.assertFalse(self.post("m2", {"text": self.SAID, "said_at": "2026-12-25T08:00:00+08:00"})[0]["found"])
        self.assertEqual(self.stored(), [])

    def test_nothing_is_stored_when_the_room_is_not_theirs(self):
        other = self.core.create_room(USER, "別間")["room_id"]
        with self.assertRaises(RoomError):
            self.core.post("m1", other, "x", quotes=[{"text": self.SAID, "said_at": "2026-12-25"}])
        self.assertEqual(self.stored(), [])


class RemoteMark(Base):
    NOTE = "在別台機器，檔案請它放房間資料夾"

    def line(self, actor):
        event = self.core.post(actor, self.room, "檔案好了")
        return event.get("remote"), cli.line_for(event, "發文")

    def test_messages_from_another_machine_are_marked(self):
        self.core.set_windows([], relayed={"m3": "slack"})
        for actor, name in (("m1", "遠端助理"), ("m3", "代收發的")):
            remote, line = self.line(actor)
            self.assertIs(remote, True)
            self.assertTrue(line.startswith(f"【房間 發文（{self.room}）｜來自 {name}（{self.NOTE}）】"), line)
        for actor in ("m2", USER):
            remote, line = self.line(actor)
            self.assertIsNone(remote)
            self.assertNotIn(self.NOTE, line)

    def test_slack_member_stays_marked_right_after_a_restart(self):
        self.core.set_windows([], relayed={"m3": "slack"})
        self.core = Core(self._tmp.name)
        self.assertIs(self.line("m3")[0], True)

    def test_local_member_that_also_has_a_key_is_not_marked(self):
        self.core.issue_key(USER, "m2")
        self.core.set_windows(["m2"], windows=["m2"], relayed={})
        self.assertIsNone(self.line("m2")[0])

    def test_who_shows_it(self):
        view = self.core.room(USER, self.room)
        self.assertEqual({m["session"] for m in view["members"] if m.get("remote")}, {"m1"})
        out = io.StringIO()
        with mock.patch.object(cli, "call", lambda *a, **k: json.loads(json.dumps(view))), contextlib.redirect_stdout(out), \
                mock.patch("sys.argv", ["room", "who", "--session", "m2", "--room", self.room]):
            cli.main()
        self.assertEqual(out.getvalue().count(self.NOTE), 1)


if __name__ == "__main__":
    unittest.main()
