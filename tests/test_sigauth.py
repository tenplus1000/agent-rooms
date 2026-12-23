"""遠端簽章認證：只收登記過的公鑰、擋重放、擋過期、本文被改就不算、公鑰只能本機登記。"""
import base64
import hashlib
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from rooms import server, sigauth
from rooms.core import USER, Core, RoomError


def sign(priv, method, target, body=b"", ts=None, nonce=None, ident="m1"):
    ts = str(int(time.time()) if ts is None else ts)
    nonce = nonce or base64.urlsafe_b64encode(hashlib.sha256(str(time.time_ns()).encode()).digest()[:12]).decode()
    sig = priv.sign(sigauth.message(method, target, ts, nonce, body))
    return {"X-Rooms-Id": ident, "X-Rooms-Time": ts, "X-Rooms-Nonce": nonce,
            "X-Rooms-Signature": base64.b64encode(sig).decode()}


def ssh_line(priv):
    return priv.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode() + " test@vm"


class Remote(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.core = Core(self._tmp.name)
        self.core.register("m1", "muse", "遠端助理")
        self.priv = Ed25519PrivateKey.generate()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.core, remote=True))
        self.httpd.daemon_threads = False  # 等還在處理的請求結束再刪測試資料
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        server.NONCES.seen.clear()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self._tmp.cleanup()

    def req(self, method, target, headers, body=b""):
        r = urllib.request.Request(self.base + target, data=body or None, method=method, headers=headers)
        if body:
            r.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_unregistered_key_is_rejected_then_accepted_after_registering(self):
        self.assertEqual(self.req("GET", "/api/overview", sign(self.priv, "GET", "/api/overview"))[0], 401)
        got = self.core.add_pubkey(USER, "m1", ssh_line(self.priv))
        blob = base64.b64decode(ssh_line(self.priv).split()[1])
        self.assertEqual(got["fingerprint"], "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("="))
        self.assertEqual(self.req("GET", "/api/overview", sign(self.priv, "GET", "/api/overview"))[0], 200)

    def test_post_body_and_identity(self):
        self.core.add_pubkey(USER, "m1", ssh_line(self.priv))
        body = json.dumps({"session": "m1", "role": "社群"}).encode()
        status, out = self.req("POST", "/api/role", sign(self.priv, "POST", "/api/role", body), body)
        self.assertEqual(status, 200, out)
        tampered = json.dumps({"session": "m1", "role": "別的"}).encode()
        self.assertEqual(self.req("POST", "/api/role", sign(self.priv, "POST", "/api/role", body), tampered)[0], 401)

    def test_query_string_is_signed(self):
        self.core.add_pubkey(USER, "m1", ssh_line(self.priv))
        # 只驗查詢字串，不讓第一次監聽順便把心跳寫回磁碟。
        t = "/api/listen?session=m1&heartbeat=0&wait=0"
        self.assertEqual(self.req("GET", t, sign(self.priv, "GET", t))[0], 200)
        self.assertEqual(self.req("GET", t.replace("wait=0", "wait=1"), sign(self.priv, "GET", t))[0], 401)

    def test_replay_and_stale_time_and_wrong_key(self):
        self.core.add_pubkey(USER, "m1", ssh_line(self.priv))
        h = sign(self.priv, "GET", "/api/overview")
        self.assertEqual(self.req("GET", "/api/overview", h)[0], 200)
        self.assertEqual(self.req("GET", "/api/overview", h)[0], 401)                    # 同一個 nonce 再送
        old = sign(self.priv, "GET", "/api/overview", ts=int(time.time()) - sigauth.SKEW - 5)
        self.assertEqual(self.req("GET", "/api/overview", old)[0], 401)
        other = Ed25519PrivateKey.generate()
        self.assertEqual(self.req("GET", "/api/overview", sign(other, "GET", "/api/overview"))[0], 401)

    def test_cannot_act_as_someone_else_or_register_keys_remotely(self):
        self.core.register("m2", "claude", "別人")
        self.core.add_pubkey(USER, "m1", ssh_line(self.priv))
        t = "/api/listen?session=m2&wait=0"
        self.assertEqual(self.req("GET", t, sign(self.priv, "GET", t))[0], 403)
        body = json.dumps({"identity": "m1", "key": ssh_line(Ed25519PrivateKey.generate())}).encode()
        self.assertEqual(self.req("POST", "/api/pubkeys", sign(self.priv, "POST", "/api/pubkeys", body), body)[0], 403)

    def test_only_user_registers_and_revoke_works(self):
        with self.assertRaises(RoomError):
            self.core.add_pubkey("m1", "m1", ssh_line(self.priv))
        raw = base64.b64encode(self.priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode()
        self.core.add_pubkey(USER, "m1", raw)                                             # 32 位元組 base64 也收
        self.assertEqual(self.req("GET", "/api/overview", sign(self.priv, "GET", "/api/overview"))[0], 200)
        self.core.revoke_pubkeys(USER, "m1")
        self.assertEqual(self.req("GET", "/api/overview", sign(self.priv, "GET", "/api/overview"))[0], 401)
        with self.assertRaises(ValueError):
            self.core.add_pubkey(USER, "m1", "ssh-rsa AAAAB3NzaC1yc2E")


if __name__ == "__main__":
    unittest.main()
