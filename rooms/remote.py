"""在別台機器上用房間：room 指令、hook、叫醒程式（rooms/remote_member.py）經網路連核心的遠端入口。

本機的核心不驗證，什麼都不用設。連遠端入口時用這幾個環境變數（說明見 docs/remote-member.md）：
  ROOMS_URL        核心的網址
  ROOMS_KEY_FILE   身分檔，權限 600。Ed25519 私鑰（ssh-keygen -t ed25519）：每個請求簽章，私鑰不離開這台；
                   其他內容當成 `room key` 發的鑰匙，放在 Authorization 標頭
  ROOMS_IDENTITY   在核心登記的身分。Claude 的對話可以換，身分不變，所以有設就用它，不看對話的 session id
  ROOMS_CORES      好幾套核心時的設定檔（remote_member 的那一份），`room --core <名字>` 靠它換一套
  ROOMS_CORE       現在用的是哪一套
"""
import base64
import functools
import json
import os
import re
import secrets
import time

from rooms.i18n import tr

PART = 20 << 20            # 附件一段多大（核心每段最多收 25 MB）
FETCH_MAX = 100 << 20      # 別人附的檔案超過這麼大就不自動抓


def active():
    return bool(os.environ.get("ROOMS_KEY_FILE", "").strip())


def identity(session=""):
    return os.environ.get("ROOMS_IDENTITY", "").strip() or session


@functools.lru_cache(maxsize=8)
def _secret(path):
    """(私鑰物件, 鑰匙文字)，其中一個是 None。別人讀得到的檔不用。"""
    path = os.path.expanduser(path)
    if os.stat(path).st_mode & 0o077:
        raise PermissionError(tr("{0} 別人也讀得到，先 chmod 600", path))
    with open(path, "rb") as fh:
        raw = fh.read()
    if b"PRIVATE KEY-----" not in raw:
        return None, raw.decode("ascii").strip()
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import load_ssh_private_key
    key = load_ssh_private_key(raw, None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError(tr("{0} 不是 Ed25519 私鑰", path))
    return key, None


def sign(req):
    """替一個 urllib 的請求加上身分；連本機核心（沒設 ROOMS_KEY_FILE）時原樣。
    用 add_unredirected_header：萬一被轉到別的網址，身分不會跟著送過去。"""
    if not active():
        return req
    from rooms import sigauth
    key, token = _secret(os.environ["ROOMS_KEY_FILE"].strip())
    if token is not None:
        req.add_unredirected_header("Authorization", "Bearer " + token)
        return req
    now, nonce = str(int(time.time())), secrets.token_urlsafe(18)
    signature = key.sign(sigauth.message(req.get_method(), req.selector, now, nonce, req.data or b""))
    for name, value in zip(sigauth.HEADERS, (identity(), now, nonce, base64.b64encode(signature).decode())):
        req.add_unredirected_header(name, value)
    return req


# ── 好幾套核心 ─────────────────────────────────────

def config():
    path = os.environ.get("ROOMS_CORES", "").strip()
    if not path:
        return {}
    with open(os.path.expanduser(path), encoding="utf-8") as fh:
        return json.load(fh)


def state_dir(conf):
    return os.path.expanduser(conf.get("state") or "~/.local/state/agent-rooms/remote-member")


def core_env(conf, name):
    """連 name 那套要用的環境變數。"""
    one = (conf.get("cores") or {}).get(name)
    if not one:
        raise KeyError(tr("設定檔沒有「{0}」這套核心（有：{1}）", name, tr("、").join(conf.get("cores") or ())))
    return {"ROOMS_URL": one["url"].rstrip("/"), "ROOMS_KEY_FILE": os.path.expanduser(one["key_file"]),
            "ROOMS_IDENTITY": conf["identity"], "ROOMS_CORE": name,
            "ROOMS_DATA_DIR": os.path.join(state_dir(conf), "data", name)}


# ── 收到的訊息 ─────────────────────────────────────

_DM_HEAD = re.compile(r"\A(?:【使用者私訊｜|\[Private message from the user \|)[^\n]*\n")      # i18n-skip


def plain(event):
    """遠端入口會在文字前面加私訊規則（教對方自己打 API 回）和回覆的摘要。這裡的人用 room 指令、回答由程式送，
    規則由 line_for 另外加，所以拿掉，還原成核心存的那則。"""
    if event.get("type") != "post" or not (event.get("dm") or event.get("reply_preview")):
        return event
    from rooms.cli import reply_mark
    text = _DM_HEAD.sub("", event["text"], count=1) if event.get("dm") else event["text"]
    return dict(event, text=text.removeprefix(reply_mark(event)))


def note_shown(events):
    """hook 在做事途中把訊息交給它了：記下來，叫醒程式才知道這一輪還欠誰回答。"""
    path = os.environ.get("ROOMS_TURN_LOG", "").strip()
    if path and events:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events))


def fetch(events, opener):
    """把訊息附的檔案抓到這台，放在 line_for 印的那個路徑。抓不到不擋訊息。opener：怎麼送請求（cli.fetch_file）。"""
    from rooms.cli import file_path
    failed = []
    for event in events:
        for f in event.get("files") or ():
            rel, root = str(f.get("rel", "")), os.path.realpath(file_path(""))
            path = os.path.realpath(os.path.join(root, rel))
            if not path.startswith(root + os.sep) or os.path.exists(path):
                continue
            if int(f.get("size") or 0) > FETCH_MAX:
                failed.append((rel, tr("超過 {0} MB，沒有自動抓", FETCH_MAX >> 20)))
                continue
            try:
                opener(rel, path)
            except Exception as error:          # noqa: BLE001
                failed.append((rel, repr(error)[:200]))
    return failed


# ── 職位權限 ──────────────────────────────────────

def _perms_path():
    return os.path.join(os.environ.get("ROOMS_DATA_DIR", "").strip() or state_dir({}), "perms.json")


def perms(got):
    """核心回的職位權限記一份；這次沒問到（got 是 None）就用上次的。從來沒問到過就當成不能改檔：
    隔著網路斷線很平常，不能一斷線就變成什麼都能改。"""
    if got is None:
        try:
            with open(_perms_path(), encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {"perms": {"edit": False}, "kind": "", "title": tr("（問不到核心）")}
    try:
        os.makedirs(os.path.dirname(_perms_path()), exist_ok=True)
        tmp = f"{_perms_path()}.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(got, fh, ensure_ascii=False)
        os.replace(tmp, _perms_path())
    except OSError:
        pass
    return got
