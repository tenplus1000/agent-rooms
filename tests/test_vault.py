"""個人保管區與房間資料夾：遠端只能放自己的、讀不到保管區；版本不覆蓋；房間檔案誰都蓋不掉別人的，只有使用者能刪。"""
import base64
import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from rooms import server
from rooms.core import USER, Core, RoomError
from tests.test_sigauth import Remote, sign, ssh_line


def b64(data):
    return base64.b64encode(data).decode()


class VaultCore(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(self._tmp.name)
        self.core.register("m1", "muse", "遠端助理")
        self.core.register("m2", "claude", "別人")

    def tearDown(self):
        self._tmp.cleanup()

    def test_versions_accumulate_and_identical_upload_is_not_duplicated(self):
        a = self.core.vault_put("m1", "soul.md", b64(b"v1"))
        same = self.core.vault_put("m1", "soul.md", b64(b"v1"))
        b = self.core.vault_put("m1", "soul.md", b64(b"v2"))
        self.assertTrue(a["changed"]); self.assertFalse(same["changed"]); self.assertTrue(b["changed"])
        self.assertEqual(b["versions"], 2)
        self.assertEqual(self.core.vault_read(USER, "m1", "soul.md"), b"v2")
        self.assertEqual(self.core.vault_read(USER, "m1", "soul.md", a["version"]), b"v1")   # 舊版還在
        rows = self.core.vault_list(USER)
        self.assertEqual([(r["agent"], r["name"], r["versions"]) for r in rows], [("遠端助理", "soul.md", 2)])

    def test_folder_names_kept_and_cannot_escape(self):
        self.core.vault_put("m1", "memory/bank/world.md", b64(b"w"))
        self.assertEqual(self.core.vault_read(USER, "m1", "memory/bank/world.md"), b"w")
        self.assertIn("memory/bank/world.md", [r["name"] for r in self.core.vault_list(USER, "m1")])
        got = self.core.vault_put("m1", "../../m2/evil", b64(b"x"))
        self.assertEqual(got["name"], "m2/evil")
        self.assertEqual(self.core.vault_list(USER, "m2"), [])                # 跳不出自己的保管區
        self.assertEqual(os.listdir(os.path.join(self._tmp.name, "vault")), ["m1"])

    def test_user_cannot_put(self):
        with self.assertRaises(RoomError):
            self.core.vault_read(USER, "../m1", "soul.md")
        with self.assertRaises(RoomError):
            self.core.vault_put(USER, "x.md", b64(b"x"))

    def test_vault_never_shows_up_in_room_views(self):
        room = self.core.create_room(USER, "工作")["room_id"]
        self.core.move(USER, "m1", room)
        self.core.vault_put("m1", "memory.json", b64(b"{}"))
        overview = json.dumps(self.core.overview(), ensure_ascii=False)
        self.assertNotIn("memory.json", overview)
        self.assertEqual(self.core.room_files("m1", room), [])


class RoomFolderCore(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(self._tmp.name)
        self.core.register("m1", "muse", "遠端助理")
        self.core.register("m2", "claude", "本機")
        self.core.add_pubkey(USER, "m1", ssh_line(Ed25519PrivateKey.generate()))   # m1 是遠端成員
        self.room = self.core.create_room(USER, "發文")["room_id"]
        self.core.move(USER, "m1", self.room); self.core.move(USER, "m2", self.room)

    def tearDown(self):
        self._tmp.cleanup()

    def test_listing_shows_who_put_what_and_names_never_collide(self):
        a = self.core.save_file("m2", self.room, "data.csv", b64(b"a,b"))
        b = self.core.save_file("m1", self.room, "data.csv", b64(b"c,d"))
        self.assertNotEqual(a["rel"], b["rel"])
        rows = {r["rel"]: r["by_name"] for r in self.core.room_files("m1", self.room)}
        self.assertEqual(rows, {a["rel"]: "本機", b["rel"]: "遠端助理"})

    def test_remote_member_limited_to_safe_types_local_is_not(self):
        with self.assertRaises(RoomError):
            self.core.save_file("m1", self.room, "run.sh", b64(b"rm -rf /"))
        self.core.save_file("m2", self.room, "tool.py", b64(b"print(1)"))

    def test_only_user_deletes(self):
        rel = self.core.save_file("m1", self.room, "draft.md", b64(b"hi"))["rel"]
        with self.assertRaises(RoomError):
            self.core.delete_file("m2", rel)
        self.core.delete_file(USER, rel)
        self.assertEqual(self.core.room_files(USER, self.room), [])
        with open(os.path.join(self._tmp.name, "files_log.jsonl"), encoding="utf-8") as fh:
            self.assertEqual([json.loads(l)["op"] for l in fh], ["put", "delete"])


class VaultRemote(Remote):
    def test_remote_can_put_own_but_cannot_read_vault(self):
        self.core.add_pubkey(USER, "m1", ssh_line(self.priv))
        body = json.dumps({"name": "soul.md", "data": b64(b"me")}).encode()
        status, out = self.req("POST", "/api/vault", sign(self.priv, "POST", "/api/vault", body), body)
        self.assertEqual(status, 200, out)
        self.assertEqual(self.core.vault_read(USER, "m1", "soul.md"), b"me")
        for target in ("/api/vault", "/api/vault/m1/soul.md"):
            self.assertEqual(self.req("GET", target, sign(self.priv, "GET", target))[0], 403)

    def test_local_entry_reads_vault(self):
        self.core.vault_put("m1", "soul.md", b64(b"me"))
        local = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.core))
        threading.Thread(target=local.serve_forever, daemon=True).start()
        try:
            import urllib.request
            url = f"http://127.0.0.1:{local.server_address[1]}/api/vault/m1/soul.md?as=someone-local"
            with urllib.request.urlopen(url, timeout=5) as resp:
                self.assertEqual(resp.read(), b"me")
        finally:
            local.shutdown()


class UploadedTurns(Remote):
    """廠商主機上的 agent：使用者在那邊說的每一句由平台程式推過來，原話查核和負責人申請查得到。"""

    def put(self, text, msg_id=""):
        body = json.dumps({"text": text, "msg_id": msg_id}, ensure_ascii=False).encode()
        return self.req("POST", "/api/turns", sign(self.priv, "POST", "/api/turns", body), body)

    def test_uploaded_words_are_found_and_labelled(self):
        self.core.add_pubkey(USER, "m1", ssh_line(self.priv))
        status, out = self.put("你回 R9 當主持吧", "msg-1")
        self.assertEqual(status, 200, out)
        self.assertEqual(self.put("你回 R9 當主持吧", "msg-1")[1]["result"]["stored"], False)   # 同一則只記一次
        got = self.core._recent_user_words("m1", "回 R9 當主持")            # 負責人申請查得到
        self.assertEqual(got["source"], "uploaded")
        self.assertIn("你回 R9 當主持吧", got["said"])
        files = list((self.core.data / "turns-remote" / "m1").glob("*.jsonl"))
        self.assertEqual(len(files), 1)
        self.assertEqual(sum(1 for _ in open(files[0], encoding="utf-8")), 1)
        self.assertFalse((self.core.data / "vault").exists() and any((self.core.data / "vault").rglob("*")))

    def test_agent_replies_are_kept_but_never_count_as_the_users_words(self):
        self.core.add_pubkey(USER, "m1", ssh_line(self.priv))
        self.core.turn_put("m1", "好，我這就去 R9 當主持", msg_id="r-1", who="agent")
        self.assertIsNone(self.core._recent_user_words("m1", "去 R9 當主持"))

    def test_uploaded_words_can_back_a_lead_request_and_are_labelled(self):
        from unittest import mock
        from rooms import cli
        self.core.add_pubkey(USER, "m1", ssh_line(self.priv))
        room = self.core.create_room(USER, "發文")["room_id"]
        self.core.turn_put("m1", "你去發文房當主持", msg_id="u-1")
        with mock.patch("rooms.judge.host", return_value=(0.9, None)):
            self.core.host_request("m1", room, "你去發文房當主持")
        ev = [e for e in self.core.events[room] if e["type"] == "owner"][-1]
        self.assertEqual(ev["quote"]["source"], "uploaded")
        self.assertIn("對方上傳的紀錄", cli.line_for(ev, "發文"))

    def test_local_agents_cannot_upload(self):
        self.core.register("m9", "claude", "本機")
        from rooms.core import RoomError
        with self.assertRaises(RoomError):
            self.core.turn_put("m9", "使用者說的話")


del Remote   # 不重跑繼承來的簽章測試


class AttachmentEncoding(unittest.TestCase):
    def test_text_files_are_served_as_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            core = Core(tmp)
            core.register("m2", "claude", "本機")
            room = core.create_room(USER, "發文")["room_id"]
            core.move(USER, "m2", room)
            rel = core.save_file("m2", room, "報告.md", b64("# 九月\n瀏覽".encode()))["rel"]
            body, kind = core.read_file("m2", rel)
            self.assertEqual(kind, "text/plain; charset=utf-8")
            rel = core.save_file("m2", room, "a.png", b64(b"\x89PNG"))["rel"]
            self.assertEqual(core.read_file("m2", rel)[1], "image/png")
