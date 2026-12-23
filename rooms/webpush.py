"""Web Push：核心自己送通知到瀏覽器廠商的推播服務（Google、Apple、Mozilla），不經第三方伺服器。

用到的只有 repo 原本就裝的 cryptography（簽章認證也用它）：
  - VAPID（RFC 8292）：核心第一次用到時產生一把 P-256 金鑰，存在 <資料夾>/push/vapid.pem（只有自己讀得到）；
    公鑰給網頁訂閱用，每次送出時用私鑰簽一張 ES256 JWT，推播服務靠它認出是同一個送件人。
  - 內容加密（RFC 8291，aes128gcm）：推播服務只轉送密文，看不到通知寫什麼。
訂閱存在 <資料夾>/push/subscriptions.json，每筆綁一個身分（目前只收使用者），同一個人可以有好幾台裝置。

送出在背景執行緒做，不卡住核心；推播服務回 404／410 表示那台裝置已退訂，直接刪掉那筆。
"""
import base64
import hashlib
import hmac
import json
import os
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from rooms.i18n import tr
from rooms.notifications import for_device

# JWT 的 sub：推播服務出問題時用來聯絡送件人。Apple 不收 localhost 這類假網址，預設寫這個專案的公開網址；
# 自己架的人可以用 ROOMS_VAPID_SUB 換成自己的 mailto: 或 https 網址。
DEFAULT_SUBJECT = "https://github.com/tenplus1000/agent-rooms"
RECORD_SIZE = 4096
TTL = 12 * 3600            # 手機關機半天以內開機還收得到；更久的通知已經沒意義
JWT_SECONDS = 12 * 3600    # RFC 8292：最長 24 小時
MAX_DEVICES = 20           # 一個身分最多留幾台裝置，超過丟最舊的
SEND_TIMEOUT = 10


class PushError(Exception):
    """訂閱格式不對之類，訊息回給呼叫端。"""


def b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64u(text):
    text = str(text or "").strip()
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _hmac(key, data):
    return hmac.new(key, data, hashlib.sha256).digest()


def _point(public_key):
    return public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def encrypt(payload, ua_public, auth_secret, *, salt=None, as_private=None):
    """RFC 8291：用瀏覽器給的公鑰（p256dh，65 bytes）和 auth（16 bytes）加密，回整段要 POST 的本文。
    salt、as_private 只給測試帶固定值（對 RFC 附錄 A 的範例）；平常每次隨機。"""
    if len(ua_public) != 65 or ua_public[0] != 4:
        raise PushError(tr("p256dh 要是 65 bytes 的未壓縮 P-256 公鑰"))
    if len(auth_secret) != 16:
        raise PushError(tr("auth 要是 16 bytes"))
    salt = salt or os.urandom(16)
    as_private = as_private or ec.generate_private_key(ec.SECP256R1())
    as_public = _point(as_private.public_key())
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    ecdh_secret = as_private.exchange(ec.ECDH(), ua_key)
    prk_key = _hmac(auth_secret, ecdh_secret)
    ikm = _hmac(prk_key, b"WebPush: info\x00" + ua_public + as_public + b"\x01")
    prk = _hmac(salt, ikm)
    cek = _hmac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = _hmac(prk, b"Content-Encoding: nonce\x00\x01")[:12]
    if len(payload) + 1 + 16 > RECORD_SIZE:
        raise PushError(tr("通知內容太長"))
    body = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)      # 0x02：最後一個 record
    return salt + struct.pack(">IB", RECORD_SIZE, len(as_public)) + as_public + body


def vapid_jwt(private_key, endpoint, subject, now=None):
    """RFC 8292 的 JWT（ES256）：aud 是推播服務的來源（scheme://host），exp 最長 24 小時。"""
    url = urlparse(endpoint)
    claims = {"aud": f"{url.scheme}://{url.netloc}", "exp": int((now or time.time()) + JWT_SECONDS), "sub": subject}
    head = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    body = b64u(json.dumps(claims, separators=(",", ":")).encode())
    signing = f"{head}.{body}".encode("ascii")
    r, s = decode_dss_signature(private_key.sign(signing, ec.ECDSA(hashes.SHA256())))
    return f"{head}.{body}.{b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


def check_subscription(sub):
    """瀏覽器 PushSubscription.toJSON() 的格式；回整理過的 dict，不對就丟 PushError。"""
    if not isinstance(sub, dict):
        raise PushError(tr("訂閱要是 {endpoint, keys: {p256dh, auth}}"))
    endpoint = str(sub.get("endpoint") or "")
    url = urlparse(endpoint)
    if url.scheme != "https" or not url.netloc or len(endpoint) > 2048:
        raise PushError(tr("推播網址要是 https"))
    keys = sub.get("keys") if isinstance(sub.get("keys"), dict) else {}
    try:
        p256dh, auth = unb64u(keys.get("p256dh")), unb64u(keys.get("auth"))
    except (ValueError, TypeError):
        raise PushError(tr("p256dh／auth 要是 base64url"))
    if len(p256dh) != 65 or p256dh[0] != 4:
        raise PushError(tr("p256dh 要是 65 bytes 的未壓縮 P-256 公鑰"))
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), p256dh)
    except ValueError:
        raise PushError(tr("p256dh 不是 P-256 曲線上的點"))
    if len(auth) != 16:
        raise PushError(tr("auth 要是 16 bytes"))
    return {"endpoint": endpoint, "keys": {"p256dh": b64u(p256dh), "auth": b64u(auth)}}


def _http_send(endpoint, body, headers):
    """回 HTTP 狀態碼；連不上回 0。"""
    req = urllib.request.Request(endpoint, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=SEND_TIMEOUT) as resp:
            return resp.status
    except urllib.error.HTTPError as error:
        return error.code
    except (urllib.error.URLError, OSError):
        return 0


class Pusher:
    def __init__(self, folder, subject=None, send=_http_send, background=True):
        self.folder = Path(folder)
        self.subject = subject or os.environ.get("ROOMS_VAPID_SUB", "").strip() or DEFAULT_SUBJECT
        self._send = send                 # 測試換成假的，收下送出的內容
        self.background = background      # 測試設 False：同一個執行緒送完才回
        self._lock = threading.Lock()
        self._key = None

    # ── 金鑰 ─────────────────────────────────────────

    def _private(self):
        with self._lock:
            if self._key is None:
                path = self.folder / "vapid.pem"
                if path.exists():
                    self._key = serialization.load_pem_private_key(path.read_bytes(), password=None)
                else:
                    self.folder.mkdir(parents=True, exist_ok=True)
                    key = ec.generate_private_key(ec.SECP256R1())
                    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption())
                    tmp = path.with_suffix(".tmp")
                    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(pem)
                    os.replace(tmp, path)
                    self._key = key
            return self._key

    def public_key(self):
        """網頁訂閱時的 applicationServerKey（base64url 的未壓縮公鑰）。"""
        return b64u(_point(self._private().public_key()))

    # ── 訂閱 ─────────────────────────────────────────

    def _path(self):
        return self.folder / "subscriptions.json"

    def _load(self):
        try:
            rows = json.loads(self._path().read_text(encoding="utf-8"))
            return rows if isinstance(rows, list) else []
        except (OSError, ValueError):
            return []

    def _save(self, rows):
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = self._path().with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(rows, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self._path())

    @staticmethod
    def _view(row):
        """給畫面看的：不回推播網址全文和金鑰，只回服務主機、裝置名稱、時間。"""
        return {"id": hashlib.sha256(row["endpoint"].encode()).hexdigest()[:12], "service": urlparse(row["endpoint"]).netloc,
                "label": row.get("label", ""), "added": row.get("added", ""), "last_ok": row.get("last_ok", ""),
                "text": bool(row.get("text"))}

    def subscribe(self, identity, sub, label="", text=None):
        """text：這台的通知要不要帶訊息內容；沒給（舊頁面）就照它原本的，新的一台是不帶。"""
        sub = check_subscription(sub)
        with self._lock:
            rows = self._load()
            if text is None:
                text = any(r.get("text") for r in rows if r["endpoint"] == sub["endpoint"])
            rows = [r for r in rows if r["endpoint"] != sub["endpoint"]]
            row = {**sub, "identity": identity, "text": bool(text), "label": " ".join(str(label or "").split())[:60],
                   "added": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
            rows.append(row)
            mine = [r for r in rows if r["identity"] == identity]
            for old in mine[:-MAX_DEVICES]:
                rows.remove(old)
            self._save(rows)
        return self._view(row)

    def unsubscribe(self, identity, endpoint="", sub_id=""):
        with self._lock:
            rows = self._load()
            keep = [r for r in rows if not (r["identity"] == identity and
                                            (r["endpoint"] == endpoint or (sub_id and self._view(r)["id"] == sub_id)))]
            if len(keep) != len(rows):
                self._save(keep)
            return len(rows) - len(keep)

    def devices(self, identity):
        with self._lock:
            return [self._view(r) for r in self._load() if r["identity"] == identity]

    def has(self, identity, endpoint):
        with self._lock:
            return any(r["identity"] == identity and r["endpoint"] == endpoint for r in self._load())

    # ── 送出 ─────────────────────────────────────────

    def notify(self, identity, message, topic=""):
        """送給這個身分的每一台裝置。message 是 dict（service worker 收到的 JSON）。沒有訂閱就什麼都不做。"""
        with self._lock:
            targets = [r for r in self._load() if r["identity"] == identity]
        if not targets:
            return 0
        run = lambda: self._deliver_all(targets, message, topic)
        if self.background:
            threading.Thread(target=run, daemon=True, name="webpush").start()
        else:
            run()
        return len(targets)

    def _deliver_all(self, targets, message, topic):
        payload = {text: json.dumps(for_device(message, text), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                   for text in (False, True)}
        gone, ok = [], []
        for row in targets:
            try:
                status = self.deliver(row, payload[bool(row.get("text"))], topic)
            except Exception as error:          # 一台裝置出錯不影響其他台
                print(tr("推播送不出去：{0}：{1}", urlparse(row['endpoint']).netloc, error), file=sys.stderr, flush=True)
                continue
            if status in (404, 410):
                gone.append(row["endpoint"])
            elif 200 <= status < 300:
                ok.append(row["endpoint"])
            else:
                print(tr("推播服務回 {0}：{1}", status, urlparse(row['endpoint']).netloc), file=sys.stderr, flush=True)
        if gone or ok:
            with self._lock:
                rows = [r for r in self._load() if r["endpoint"] not in gone]
                stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
                for r in rows:
                    if r["endpoint"] in ok:
                        r["last_ok"] = stamp
                self._save(rows)

    def deliver(self, row, payload, topic=""):
        keys = row["keys"]
        body = encrypt(payload, unb64u(keys["p256dh"]), unb64u(keys["auth"]))
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Encoding": "aes128gcm",
            "TTL": str(TTL),
            "Urgency": "high",
            "Authorization": f"vapid t={vapid_jwt(self._private(), row['endpoint'], self.subject)}, k={self.public_key()}",
        }
        clean = "".join(ch for ch in topic if ch.isascii() and (ch.isalnum() or ch in "-_"))[:32]
        if clean:
            headers["Topic"] = clean           # 同一間房還沒送到的通知，新的蓋掉舊的
        return self._send(row["endpoint"], body, headers)
