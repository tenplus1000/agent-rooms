"""Signed letters inside libsodium sealed boxes. Keys belong to one friendship."""
import base64
import ctypes as C
from ctypes.util import find_library
import hashlib
import json
import os

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

PREFIX = b"agent-rooms/friends/v1\0"
BREW = ("/opt/homebrew/lib/libsodium.dylib", "/usr/local/lib/libsodium.dylib")


def pack(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def digest(obj):
    return hashlib.sha256(pack(obj)).hexdigest()


def encode(data):
    return base64.urlsafe_b64encode(data).decode("ascii")


def decode(s, size=None):
    if not isinstance(s, str) or len(s) > 32768:
        raise ValueError("bad encoding")
    data = base64.b64decode(s, altchars=b"-_", validate=True)
    if (size is not None and len(data) != size) or encode(data) != s:
        raise ValueError("bad length or encoding")
    return data


# The lab uses the OS library directly so it needs no network install.
def _sodium():
    # Homebrew on Apple silicon installs outside the default search path of other Pythons.
    path = find_library("sodium") or next((p for p in BREW if os.path.exists(p)), None)
    if not path:
        raise ImportError("The local friends lab requires libsodium")
    lib = C.CDLL(path)
    if lib.sodium_init() < 0:
        raise RuntimeError("libsodium init failed")
    p = C.c_void_p
    lib.crypto_box_keypair.argtypes = [p, p]
    lib.crypto_box_seal.argtypes = [p, p, C.c_ulonglong, p]
    lib.crypto_box_seal_open.argtypes = [p, p, C.c_ulonglong, p, p]
    if (lib.crypto_box_publickeybytes(), lib.crypto_box_secretkeybytes(), lib.crypto_box_sealbytes()) != (32, 32, 48):
        raise RuntimeError("unsupported sealed box sizes")
    return lib


_lib = _sodium()


def keys():
    sign = Ed25519PrivateKey.generate()
    public, secret = C.create_string_buffer(32), C.create_string_buffer(32)
    if _lib.crypto_box_keypair(public, secret):
        raise RuntimeError("key generation failed")
    return dict(sign=encode(sign.private_bytes_raw()), secret=encode(secret.raw),
                verify=encode(sign.public_key().public_bytes_raw()), box=encode(public.raw))


def signed(k, message):
    signature = Ed25519PrivateKey.from_private_bytes(decode(k["sign"], 32)).sign(PREFIX + pack(message))
    return pack([message, encode(signature)])


def verify(raw, expected=None):
    msg, sig = json.loads(raw)
    if not isinstance(msg, dict) or (expected is not None and msg["sender"] != expected):
        raise ValueError("wrong sender")
    try:
        Ed25519PublicKey.from_public_bytes(decode(msg["sender"], 32)).verify(decode(sig, 64), PREFIX + pack(msg))
    except InvalidSignature as exc:
        raise ValueError("bad signature") from exc
    return msg


def seal(k, recipient, msg):
    data = signed(k, msg)
    out = C.create_string_buffer(len(data) + 48)
    if _lib.crypto_box_seal(out, data, len(data), decode(recipient, 32)):
        raise ValueError("bad recipient key")
    return encode(out.raw)


def read(k, ciphertext, expected):
    data = decode(ciphertext)
    if len(data) <= 48:
        raise ValueError("truncated")
    out = C.create_string_buffer(len(data) - 48)
    if _lib.crypto_box_seal_open(out, data, len(data), decode(k["box"], 32), decode(k["secret"], 32)):
        raise ValueError("invalid ciphertext")
    return verify(out.raw, expected)
