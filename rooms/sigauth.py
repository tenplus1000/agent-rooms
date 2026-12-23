"""遠端入口的簽章認證（Ed25519）：不用把鑰匙交給對方，對方自己產生金鑰、只給公鑰。

為什麼需要：有些代理平台不讓模型碰到秘密，鑰匙存進它的憑證保管後，模型手上只有一個代號，
送出前才在平台的出口換成真鑰匙；走 Tailscale 這類私人通道時不經過那個出口，代號沒被換掉，
核心收到的就是代號。改成簽章，私鑰從頭到尾留在對方機器上，沒有秘密要傳。

請求格式（四個標頭都要帶）：
    X-Rooms-Id         身分（session id，例如 muse-agent）
    X-Rooms-Time       送出時的 Unix 秒數（整數）
    X-Rooms-Nonce      這一次的隨機字串（8–128 字，同一把公鑰在時間窗內不能重複）
    X-Rooms-Signature  簽章，base64（標準或 URL-safe 都收）

被簽的內容（UTF-8，各行用 \\n 接起來，最後不加換行）：
    agent-rooms-v1
    <HTTP 方法，大寫>
    <路徑加查詢字串，跟請求列上的一字不差，例如 /api/listen?session=muse-agent&wait=30>
    <X-Rooms-Time>
    <X-Rooms-Nonce>
    <請求本文的 SHA-256，小寫十六進位；沒有本文就是空字串的雜湊>

時間跟核心差超過 SKEW 秒就拒絕；拒絕的原因只回「簽章不對」，詳細原因記在核心的 log。
"""
import base64
import binascii
import hashlib
import re
import threading
import time

from rooms.i18n import tr

PREFIX = "agent-rooms-v1"
SKEW = 300
NONCE_RE = re.compile(r"^[A-Za-z0-9_\-.:]{8,128}$")
HEADERS = ("X-Rooms-Id", "X-Rooms-Time", "X-Rooms-Nonce", "X-Rooms-Signature")


class SigError(Exception):
    """簽章認證失敗；訊息只給 log 看，不回給呼叫端。"""


def message(method, target, ts, nonce, body):
    return "\n".join([PREFIX, method.upper(), target, str(ts), nonce,
                      hashlib.sha256(body or b"").hexdigest()]).encode("utf-8")


def parse_public_key(text):
    """收 OpenSSH 一行（ssh-ed25519 AAAA… 註解）或 32 位元組公鑰的 base64；回存檔用的 base64（32 位元組）。"""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    text = (text or "").strip()
    if text.startswith("ssh-ed25519 "):
        key = serialization.load_ssh_public_key(" ".join(text.split()[:2]).encode())
        if not isinstance(key, Ed25519PublicKey):
            raise ValueError(tr("只收 Ed25519 公鑰"))
    else:
        try:
            raw = base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_" if "-" in text or "_" in text else None)
        except (binascii.Error, ValueError):
            raise ValueError(tr("看不懂這把公鑰：要 ssh-ed25519 開頭的一行，或 32 位元組的 base64"))
        if len(raw) != 32:
            raise ValueError(tr("Ed25519 公鑰要是 32 位元組"))
        key = Ed25519PublicKey.from_public_bytes(raw)
    raw = key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode()


def fingerprint(stored):
    """跟 `ssh-keygen -lf` 一樣的指紋（雜湊的是 OpenSSH 公鑰的二進位格式），方便跟對方給的對照。"""
    raw = base64.b64decode(stored)
    blob = b"".join(len(part).to_bytes(4, "big") + part for part in (b"ssh-ed25519", raw))
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


class NonceCache:
    """時間窗內看過的 (身分, nonce)；同一組再來一次就是重放。"""
    def __init__(self):
        self.seen = {}
        self.lock = threading.Lock()

    def use(self, identity, nonce, now):
        with self.lock:
            for k in [k for k, exp in self.seen.items() if exp < now]:
                del self.seen[k]
            if (identity, nonce) in self.seen:
                return False
            self.seen[(identity, nonce)] = now + 2 * SKEW
            return True


def verify(headers, method, target, body, keys_for, nonces, now=None):
    """驗一個請求；成功回身分，失敗丟 SigError。keys_for(identity) 回這個身分登記的公鑰（base64）清單。"""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    now = time.time() if now is None else now
    identity, ts, nonce, sig = (headers.get(h, "").strip() for h in HEADERS)
    if not (identity and ts and nonce and sig):
        raise SigError(tr("標頭不齊"))
    try:
        ts_n = int(ts)
    except ValueError:
        raise SigError(tr("時間不是整數"))
    if abs(now - ts_n) > SKEW:
        raise SigError(tr("時間差 {0} 秒，超過 {1}", int(now - ts_n), SKEW))
    if not NONCE_RE.match(nonce):
        raise SigError(tr("nonce 格式不對"))
    keys = keys_for(identity)
    if not keys:
        raise SigError(tr("{0} 沒有登記公鑰", identity))
    try:
        raw_sig = base64.b64decode(sig + "=" * (-len(sig) % 4), altchars=b"-_" if "-" in sig or "_" in sig else None)
    except (binascii.Error, ValueError):
        raise SigError(tr("簽章不是 base64"))
    msg = message(method, target, ts, nonce, body)
    for stored in keys:
        try:
            Ed25519PublicKey.from_public_bytes(base64.b64decode(stored)).verify(raw_sig, msg)
        except InvalidSignature:
            continue
        if not nonces.use(identity, nonce, now):
            raise SigError(tr("nonce 重複（重放）"))
        return identity
    raise SigError(tr("簽章對不上登記的公鑰"))
