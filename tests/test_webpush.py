"""Web Push：金鑰、加密（RFC 8291）、VAPID JWT（RFC 8292）、訂閱存取、三種觸發、通知不帶訊息內容。
不連真的推播服務：送出的函式換成假的，收下本文和標頭，再用瀏覽器那一端的私鑰解開檢查。"""
import base64
import json
import os
import struct
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

os.environ["ROOMS_JUDGE"] = "off"

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from rooms import webpush
from rooms.core import USER, Core, RoomError
from rooms.server import make_handler
from rooms.webpush import PushError, Pusher, b64u, unb64u


def _hmac(key, data):
    import hashlib
    import hmac
    return hmac.new(key, data, hashlib.sha256).digest()


class Browser:
    """瀏覽器那一端：自己的 P-256 金鑰和 auth，收到本文後照 RFC 8291 解開。"""

    def __init__(self, n=0):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.public = self.key.public_key().public_bytes(serialization.Encoding.X962,
                                                         serialization.PublicFormat.UncompressedPoint)
        self.auth = os.urandom(16)
        self.endpoint = f"https://push.example.com/send/device-{n}"

    def subscription(self):
        return {"endpoint": self.endpoint, "keys": {"p256dh": b64u(self.public), "auth": b64u(self.auth)}}

    def decrypt(self, body):
        salt, rs, idlen = body[:16], *struct.unpack(">IB", body[16:21])
        as_public = body[21:21 + idlen]
        cipher = body[21 + idlen:]
        assert rs == webpush.RECORD_SIZE
        secret = self.key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public))
        prk_key = _hmac(self.auth, secret)
        ikm = _hmac(prk_key, b"WebPush: info\x00" + self.public + as_public + b"\x01")
        prk = _hmac(salt, ikm)
        cek = _hmac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
        nonce = _hmac(prk, b"Content-Encoding: nonce\x00\x01")[:12]
        plain = AESGCM(cek).decrypt(nonce, cipher, None)
        assert plain.endswith(b"\x02")
        return plain[:-1]


class FakeService:
    """假的推播服務：記下每一次送出，回指定的狀態碼。"""

    def __init__(self, status=201):
        self.sent, self.status = [], status

    def __call__(self, endpoint, body, headers):
        self.sent.append({"endpoint": endpoint, "body": body, "headers": headers})
        return self.status(endpoint) if callable(self.status) else self.status


class CryptoTest(unittest.TestCase):
    def test_rfc8291_example(self):
        # RFC 8291 附錄 A 的範例：固定的送件人私鑰與 salt，加密結果要一字不差
        as_private = ec.derive_private_key(int.from_bytes(unb64u("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big"),
                                           ec.SECP256R1())
        out = webpush.encrypt(b"When I grow up, I want to be a watermelon",
                              unb64u("BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"),
                              unb64u("BTBZMqHH6r4Tts7J_aSIgg"), salt=unb64u("DGv6ra1nlYgDCS1FRnbzlw"), as_private=as_private)
        self.assertEqual(b64u(out), "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6Tlz"
                                    "AC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")

    def test_browser_decrypts_and_each_message_is_fresh(self):
        b = Browser()
        one = webpush.encrypt("你好".encode(), b.public, b.auth)
        two = webpush.encrypt("你好".encode(), b.public, b.auth)
        self.assertNotEqual(one, two)                         # salt 和臨時金鑰每次都換
        self.assertEqual(b.decrypt(one).decode(), "你好")
        with self.assertRaises(PushError):
            webpush.encrypt(b"x" * 5000, b.public, b.auth)   # 超過一個 record

    def test_vapid_jwt_is_es256_and_scoped_to_the_push_service(self):
        key = ec.generate_private_key(ec.SECP256R1())
        token = webpush.vapid_jwt(key, "https://fcm.googleapis.com/fcm/send/abc", "https://example.org/x", now=1000)
        head, body, sig = token.split(".")
        self.assertEqual(json.loads(unb64u(head)), {"typ": "JWT", "alg": "ES256"})
        claims = json.loads(unb64u(body))
        self.assertEqual(claims, {"aud": "https://fcm.googleapis.com", "exp": 1000 + webpush.JWT_SECONDS,
                                  "sub": "https://example.org/x"})
        self.assertLessEqual(webpush.JWT_SECONDS, 24 * 3600)
        raw = unb64u(sig)
        self.assertEqual(len(raw), 64)                          # JWS 要的是 r||s，不是 DER
        der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
        key.public_key().verify(der, f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256()))
        with self.assertRaises(InvalidSignature):
            key.public_key().verify(der, f"{head}.{body}x".encode(), ec.ECDSA(hashes.SHA256()))


class PusherTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.folder = os.path.join(self._tmp.name, "push")
        self.service = FakeService()
        self.pusher = Pusher(self.folder, subject="mailto:ops@example.org", send=self.service, background=False)

    def tearDown(self):
        self._tmp.cleanup()

    def test_key_is_made_once_kept_private_and_reloaded(self):
        key = self.pusher.public_key()
        self.assertEqual(len(unb64u(key)), 65)
        self.assertEqual(unb64u(key)[0], 4)
        self.assertEqual(Pusher(self.folder).public_key(), key)     # 核心重開還是同一把
        if sys.platform != "win32":
            self.assertEqual(os.stat(os.path.join(self.folder, "vapid.pem")).st_mode & 0o777, 0o600)

    def test_subscription_format_is_checked(self):
        good = Browser().subscription()
        for bad in ({**good, "endpoint": "http://push.example.com/x"}, {**good, "endpoint": "file:///etc/passwd"},
                    {**good, "keys": {"p256dh": good["keys"]["p256dh"], "auth": b64u(b"short")}},
                    {**good, "keys": {"p256dh": b64u(b"\x04" + b"\x01" * 64), "auth": good["keys"]["auth"]}},
                    {"endpoint": good["endpoint"]}, "nope"):
            with self.assertRaises(PushError):
                self.pusher.subscribe(USER, bad)

    def test_several_devices_per_identity_and_unsubscribe(self):
        a, b = Browser(1), Browser(2)
        self.pusher.subscribe(USER, a.subscription(), "Android Chrome")
        self.pusher.subscribe(USER, b.subscription(), "iPhone Safari App")
        self.pusher.subscribe(USER, a.subscription(), "Android Chrome")       # 同一台再訂一次：不重複
        devices = self.pusher.devices(USER)
        self.assertEqual([d["label"] for d in devices], ["iPhone Safari App", "Android Chrome"])
        self.assertTrue(all("endpoint" not in d and "keys" not in d for d in devices))   # 給畫面的不含網址和金鑰
        self.assertEqual(self.pusher.devices("someone-else"), [])
        self.assertEqual(self.pusher.notify(USER, {"body": "x"}), 2)
        self.assertEqual({s["endpoint"] for s in self.service.sent}, {a.endpoint, b.endpoint})
        self.assertEqual(self.pusher.unsubscribe(USER, sub_id=devices[0]["id"]), 1)
        self.assertEqual(self.pusher.unsubscribe(USER, endpoint=a.endpoint), 1)
        self.assertEqual(self.pusher.devices(USER), [])
        self.assertEqual(self.pusher.notify(USER, {"body": "x"}), 0)

    def test_only_the_newest_devices_are_kept(self):
        for n in range(webpush.MAX_DEVICES + 3):
            self.pusher.subscribe(USER, Browser(n).subscription(), f"d{n}")
        labels = [d["label"] for d in self.pusher.devices(USER)]
        self.assertEqual(len(labels), webpush.MAX_DEVICES)
        self.assertEqual(labels[0], "d3")

    def test_request_headers_and_gone_devices_are_dropped(self):
        a, b = Browser(1), Browser(2)
        self.pusher.subscribe(USER, a.subscription())
        self.pusher.subscribe(USER, b.subscription())
        self.service.status = lambda endpoint: 410 if endpoint == b.endpoint else 201
        self.pusher.notify(USER, {"title": "房間", "body": "甲 在「乙」找你"}, topic="R3mention")
        sent = {s["endpoint"]: s for s in self.service.sent}
        h = sent[a.endpoint]["headers"]
        self.assertEqual(h["Content-Encoding"], "aes128gcm")
        self.assertEqual(h["Topic"], "R3mention")
        self.assertTrue(int(h["TTL"]) > 0)
        t, k = h["Authorization"].removeprefix("vapid ").split(", ")
        self.assertEqual(k, "k=" + self.pusher.public_key())
        claims = json.loads(unb64u(t.removeprefix("t=").split(".")[1]))
        self.assertEqual((claims["aud"], claims["sub"]), ("https://push.example.com", "mailto:ops@example.org"))
        self.assertEqual(json.loads(a.decrypt(sent[a.endpoint]["body"])), {"title": "房間", "body": "甲 在「乙」找你"})
        self.assertEqual([d["label"] for d in self.pusher.devices(USER)], [""])     # 410 的那台刪掉了
        self.assertTrue(self.pusher.devices(USER)[0]["last_ok"])

    def test_topic_keeps_only_allowed_characters(self):
        self.pusher.subscribe(USER, Browser().subscription())
        self.pusher.notify(USER, {"body": "x"}, topic="R1 暫停/paused" + "x" * 40)
        self.assertEqual(self.service.sent[0]["headers"]["Topic"], ("R1paused" + "x" * 40)[:32])


class TriggerTest(unittest.TestCase):
    """三種情況推通知；通知只有誰、哪間房，沒有訊息內容。"""

    SECRET = "機密的訊息內容"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(self._tmp.name)
        self.service = FakeService()
        self.core._push = Pusher(os.path.join(self._tmp.name, "push"), send=self.service, background=False)
        self.phone = Browser()
        self.core.push_subscribe(USER, self.phone.subscription(), "手機")
        self.core.register("s-host", "claude", "主持")
        self.core.register("s-work", "codex", "工人")
        self.room = self.core.create_room(USER, "素材包", owner="s-host")["room_id"]
        for sid in ("s-host", "s-work"):
            self.core.move(sid, sid, self.room)

    def tearDown(self):
        self._tmp.cleanup()

    def pushed(self):
        got = [json.loads(self.phone.decrypt(s["body"])) for s in self.service.sent]
        self.service.sent.clear()
        return got

    def assert_no_content(self, messages):
        for m in messages:
            self.assertNotIn(self.SECRET, json.dumps(m, ensure_ascii=False))

    def test_mention_of_the_user(self):
        self.core.post("s-work", self.room, f"@{USER} {self.SECRET}")
        got = self.pushed()
        self.assertEqual([(m["kind"], m["room"]) for m in got], [("mention", self.room)])
        self.assertEqual(got[0]["body"], "工人 在「素材包」找你")
        self.assertEqual(got[0]["url"], f"./?room={self.room}")
        self.assert_no_content(got)
        self.core.post("s-work", self.room, f"@主持 {self.SECRET}")          # 沒 @ 使用者、也不是對話框：不推
        self.core.post(USER, self.room, f"@{USER} 自己 @ 自己")              # 使用者自己講的不推
        self.assertEqual(self.pushed(), [])

    def test_reply_in_a_resident_desk(self):
        self.core.register("s-res", "claude", "管家")
        self.core.set_global(USER, "s-res", "resident")
        desk = self.core.desk(USER, "s-res")["room_id"]
        self.core.post(USER, desk, "幫我看一下")
        self.assertEqual(self.pushed(), [])
        self.core.post("s-res", desk, self.SECRET)
        got = self.pushed()
        self.assertEqual([(m["kind"], m["room"]) for m in got], [("reply", desk)])
        self.assertEqual(got[0]["body"], f"管家 在「{self.core.state['rooms'][desk]['name']}」找你")
        self.assert_no_content(got)
        self.core.post("s-res", desk, f"@{USER} {self.SECRET}")              # 又 @ 又是對話框：只推一則
        self.assertEqual([m["kind"] for m in self.pushed()], ["mention"])

    def test_members_reporting_inside_a_desk_or_chat_do_not_push(self):
        # 對話框回話只算房主人講的：成員在專屬管道裡交件給主人、在綁成對話框的房裡講話，都不推（@ 使用者照推）
        self.core.register("s-res", "claude", "管家")
        self.core.set_global(USER, "s-res", "resident")
        desk = self.core.desk(USER, "s-res")["room_id"]
        self.core.move(USER, "s-work", desk)
        self.core.post("s-work", desk, f"@管家 {self.SECRET}")
        self.assertEqual(self.pushed(), [])
        self.core.post("s-work", desk, f"@{USER} {self.SECRET}")
        self.assertEqual([m["kind"] for m in self.pushed()], ["mention"])
        self.core.set_chat(USER, self.room, True)
        self.core.post("s-host", self.room, "主持回話")
        self.assertEqual([m["kind"] for m in self.pushed()], ["reply"])
        self.core.post("s-res", desk, "@工人 這件你接著做")               # 主人在專屬管道 @ 成員派工：不推
        self.assertEqual(self.pushed(), [])
        self.core.post("s-res", desk, "@管家 合併後同步沒成功")             # 主人只 @ 自己：寫給自己的提醒，不推
        self.assertEqual(self.pushed(), [])

    def test_reply_in_a_room_the_user_bound_as_chat(self):
        self.core.post("s-host", self.room, self.SECRET)
        self.assertEqual(self.pushed(), [])
        with self.assertRaises(RoomError):
            self.core.set_chat("s-host", self.room, True)                   # 只有使用者能綁
        self.assertTrue(self.core.set_chat(USER, self.room, True)["chat"])
        self.core.post("s-host", self.room, self.SECRET)
        got = self.pushed()
        self.assertEqual([(m["kind"], m["room"]) for m in got], [("reply", self.room)])
        self.assert_no_content(got)
        self.assertNotIn("chat", self.core.set_chat(USER, self.room, False))
        self.core.post("s-host", self.room, self.SECRET)
        self.assertEqual(self.pushed(), [])

    def test_room_paused_by_hand_or_by_the_hop_limit(self):
        self.core.set_paused(USER, self.room, True)                         # 使用者自己按的不推
        self.core.set_paused(USER, self.room, False)
        self.assertEqual(self.pushed(), [])
        self.core.set_paused("s-host", self.room, True)
        got = self.pushed()
        self.assertEqual([(m["kind"], m["room"]) for m in got], [("paused", self.room)])
        self.assertEqual(got[0]["body"], "「素材包」暫停了")
        self.core.set_paused(USER, self.room, False)
        self.core.set_hops(USER, self.room, 2)
        for n in range(4):
            self.core.post("s-work" if n % 2 else "s-host", self.room, f"@{'主持' if n % 2 else '工人'} {self.SECRET} {n}")
        got = self.pushed()
        self.assertEqual([m["kind"] for m in got], ["paused"])                # 互相 @ 超過上限：推一次
        self.assert_no_content(got)

    def test_text_goes_only_to_the_device_that_asked(self):
        other = Browser(9)
        self.core.push_subscribe(USER, other.subscription(), "電腦", text=True)
        def got():
            out = {s["endpoint"]: json.loads((other if s["endpoint"] == other.endpoint else self.phone).decrypt(s["body"]))
                   for s in self.service.sent}
            self.service.sent.clear()
            return out[self.phone.endpoint], out[other.endpoint]
        self.core.post("s-work", self.room, f"@{USER} **{self.SECRET}**\n\n| a | b |\n|---|---|\n看 [文件](https://example.org/x)")
        off, on = got()
        self.assertNotIn("text", off)
        self.assert_no_content([off])
        self.assertEqual(on.pop("text"), f"工人：@{USER} {self.SECRET} | a | b | 看 文件")
        self.assertEqual(on, off)                                            # 其他欄位兩台一樣
        self.core.post("s-work", self.room, f"@{USER} " + "長" * 5000)       # 截短，也塞得進一個加密 record
        self.assertLess(len(got()[1]["text"]), 260)
        self.core.push_subscribe(USER, other.subscription(), "電腦")         # 舊頁面沒說要不要：照原本的
        self.assertEqual({d["label"]: d["text"] for d in self.core.push_info(USER)["devices"]}, {"手機": False, "電腦": True})
        self.core.push_subscribe(USER, other.subscription(), "電腦", text=False)
        self.core.post("s-work", self.room, f"@{USER} {self.SECRET}")
        self.assert_no_content(got())
        self.core.set_paused("s-host", self.room, True)
        self.assertNotIn("text", got()[1])

    def test_direct_message_text_starts_at_the_beginning_of_the_answer(self):
        self.core.push_subscribe(USER, self.phone.subscription(), "手機", text=True)
        dm = self.core.open_dm(USER, "s-work")["room_id"]
        seq = self.core.post(USER, dm, "好了嗎")["seq"]
        self.core.ack("s-work", dm, seq)
        self.core.dm_answer("s-work", "收尾", parts=[{"text": "開頭 " + "甲" * 7990}, {"text": "乙" * 7990}, {"text": "收尾"}])
        got = self.pushed()
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0]["text"].startswith("開頭 甲"))

    def test_only_the_user_subscribes(self):
        with self.assertRaises(RoomError) as caught:
            self.core.push_subscribe("s-host", Browser().subscription())
        self.assertEqual(caught.exception.status, 403)
        with self.assertRaises(RoomError):
            self.core.push_info("s-host")
        info = self.core.push_info(USER)
        self.assertTrue(info["supported"])
        self.assertEqual(info["key"], self.core._push.public_key())
        self.assertEqual([d["label"] for d in info["devices"]], ["手機"])
        with self.assertRaises(RoomError):
            self.core.push_subscribe(USER, {"endpoint": "http://x/y", "keys": {}})

    def test_without_cryptography_push_is_off_and_rooms_still_work(self):
        core = Core(os.path.join(self._tmp.name, "other"))
        core._push = False
        self.assertFalse(core.push_info(USER)["supported"])
        with self.assertRaises(RoomError):
            core.push_subscribe(USER, Browser().subscription())
        core.register("s-a", "claude", "甲")
        rid = core.create_room(USER, "房", owner="s-a")["room_id"]
        core.move("s-a", "s-a", rid)
        core.post("s-a", rid, f"@{USER} 在嗎")                              # 不會因為沒有推播而出錯


class ServerTest(unittest.TestCase):
    """遠端入口：網頁殼（manifest、service worker、圖示）不用鑰匙；推播的接口要使用者的鑰匙。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(self._tmp.name)
        self.core._push = Pusher(os.path.join(self._tmp.name, "push"), send=FakeService(), background=False)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.core, remote=True))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.key = self.core.issue_key(USER, USER)["key"]
        self.core.register("s-a", "claude", "甲")
        self.member_key = self.core.issue_key(USER, "s-a")["key"]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def get(self, path, key=None, method="GET", body=None):
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        req = urllib.request.Request(self.base + path, method=method, headers=headers,
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, resp.headers.get("Content-Type", ""), resp.read()
        except urllib.error.HTTPError as error:
            return error.code, error.headers.get("Content-Type", ""), error.read()

    def test_shell_files_are_public(self):
        status, kind, body = self.get("/manifest.webmanifest")
        self.assertEqual(status, 200)
        self.assertIn("manifest+json", kind)
        manifest = json.loads(body)
        self.assertEqual((manifest["display"], manifest["start_url"]), ("standalone", "./"))
        sizes = {i["sizes"] for i in manifest["icons"] if i["type"] == "image/png"}
        self.assertTrue({"192x192", "512x512"} <= sizes)
        self.assertTrue(any(i.get("purpose") == "maskable" for i in manifest["icons"]))
        for icon in manifest["icons"]:
            self.assertFalse(icon["src"].startswith("/"))                   # 相對路徑：換網址照樣找得到
            status, kind, data = self.get("/" + icon["src"])
            self.assertEqual(status, 200, icon["src"])
            if icon["type"] == "image/png":
                w, h = struct.unpack(">II", data[16:24])
                self.assertEqual(f"{w}x{h}", icon["sizes"])
        status, kind, body = self.get("/sw.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", kind)
        self.assertIn(b"/api/", body)
        status, kind, body = self.get("/")
        self.assertIn(b'rel="manifest" href="manifest.webmanifest"', body)

    def test_push_endpoints_need_the_users_key(self):
        self.assertEqual(self.get("/api/push")[0], 401)
        self.assertEqual(self.get("/api/push", self.member_key)[0], 403)
        status, _, body = self.get("/api/push", self.key)
        self.assertEqual(status, 200)
        key = json.loads(body)["result"]["key"]
        self.assertEqual(len(unb64u(key)), 65)
        phone = Browser()
        status, _, body = self.get("/api/push/subscribe", self.key, "POST", {"subscription": phone.subscription(), "label": "手機"})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(self.get("/api/push", self.key)[2])["result"]["devices"][0]["label"], "手機")
        self.assertEqual(json.loads(self.get("/api/push/test", self.key, "POST", {})[2])["result"]["sent"], 1)
        status, _, body = self.get("/api/push/unsubscribe", self.key, "POST", {"endpoint": phone.endpoint})
        self.assertEqual(json.loads(body)["result"]["removed"], 1)
        rid = self.core.create_room(USER, "房")["room_id"]
        self.assertEqual(self.get(f"/api/rooms/{rid}/chat", self.member_key, "POST", {"on": True})[0], 403)
        status, _, body = self.get(f"/api/rooms/{rid}/chat", self.key, "POST", {"on": True})
        self.assertTrue(json.loads(body)["result"]["chat"])


if __name__ == "__main__":
    unittest.main()
