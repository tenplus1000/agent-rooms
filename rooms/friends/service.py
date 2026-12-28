"""Production wiring. The relay comes from a local file, or once from the first invitation the owner accepts."""
from http.client import HTTPException
import json
import re
import sys
import threading
import time

from rooms.core import USER_NAME, RoomError
from . import relay
from . import turn
from .inbox import OTHER_RELAY, USED, Inbox, invitation, plain, require

NOT_HTTPS = "邀請裡的中繼不是 https 網址，不能接上"
SHOWN = ("請選一到三位不同的聯絡助手", "設定值超出範圍", "請先選聯絡助手", USED, OTHER_RELAY, NOT_HTTPS,
         "助手都忙碌或未開啟", "助手無法接收", "核對碼不符", "內容已變動，請重新確認")
joining = threading.Lock()
accounts = {}      # ticket -> the credential offered with it. A retry after a lost answer must present the same one.


def configure(core, account=None):
    directory = core.data / "friends"
    config = directory / "config.json"
    settings = json.loads(config.read_bytes())
    owner = (directory / "owner.key")
    key = owner.read_text(encoding="ascii").strip() if owner.exists() else account
    require(key is None or relay.valid(key))
    client = relay.Client(443, origin=plain(settings["origin"], 512), registration=key)
    pin = directory / "trusted-origin"
    # Refuse to adopt lab data or send the saved registration to a different relay.
    if not pin.exists():
        require(not (core.data / "friends.json").exists())
        with pin.open("x", encoding="utf-8") as out:
            out.write(client.origin)
    require(pin.read_text(encoding="utf-8") == client.origin)
    allowed = settings.get("guarded_sessions", {}) if settings.get("wake_enabled", True) is True else {}
    contacts = turn.contacts(directory / "turns", allowed)
    box = Inbox(core, plain(settings["name"], 60), client, contacts)
    box.invite_base = "agentrooms://friends/"
    box.on_letter = core.friend_notification
    core.friends = box
    return box


def sync_loop(box, stop):
    while not stop.wait(2):
        try:
            box.sync()
        except Exception:
            # No secrets, relay data, addresses or exception bodies in the log.
            box.offline = True
            print("Friend mailbox sync failed", file=sys.stderr, flush=True)


def start(core, account=None):
    stop = threading.Event()
    box = configure(core, account)
    threading.Thread(target=sync_loop, args=(box, stop), daemon=True).start()
    return stop


def offered(core, text):
    """Check an invitation on a core without a relay. Reads local files only, contacts nobody."""
    msg = invitation(text, int(time.time()))
    origin, directory = msg["relay"], core.data / "friends"
    try:
        # The owner decides by reading this address: plain ASCII, nothing hidden in it.
        require(re.fullmatch(r"https://[A-Za-z0-9.:\[\]-]{1,300}", origin))
        relay.Client(443, origin=origin)
    except ValueError:
        raise ValueError(NOT_HTTPS)
    pin = directory / "trusted-origin"
    require(not pin.exists() or pin.read_text(encoding="utf-8") == origin, OTHER_RELAY)
    # An owner key is for this person's own relay. Never present it to the inviter's.
    if (directory / "owner.key").exists() or ((core.data / "friends.json").exists() and not pin.exists()):
        raise RoomError("這套核心留有別的中繼資料（friends/owner.key 或 friends.json），請先照文件設定 friends/config.json", 409)
    return msg


def connect(core, data):
    """Adopt the inviter's relay. Nothing is written until that relay has taken this core in."""
    with joining:
        if core.friends:      # another device finished first
            return core.friends.request()
        name, contact = plain(data["name"], 60).strip(), data["contact"]
        require(isinstance(contact, str) and contact in core.state["agents"], "請先選聯絡助手")
        msg = offered(core, data["invitation"])
        directory = core.data / "friends"
        saved = core.data / "friends.json"
        account = (json.loads(saved.read_bytes())["account"] if saved.exists()
                   else accounts.setdefault(msg["ticket"], relay.token()))
        try:
            relay.Client(443, origin=msg["relay"], registration=account).ask("join", msg["ticket"], name=name)
        except relay.Denied:
            raise ValueError(USED)
        directory.mkdir(mode=0o700, exist_ok=True)
        config, pin = directory / "config.json", directory / "trusted-origin"
        pinned = pin.exists()
        turn.write(config, dict(name=name, origin=msg["relay"], wake_enabled=True, guarded_sessions={}))
        try:
            start(core, account)
        except Exception:
            config.unlink()
            if not pinned:
                pin.unlink(missing_ok=True)
            raise
        accounts.clear()
        if not core.friends.state["contacts"]:
            core.friends.request("settings", contacts=[contact])
        return core.friends.request()


def setup(core, method, data):
    """The mailbox of a core that has no relay yet: read an invitation, then connect."""
    if (core.data / "friends" / "config.json").exists() and not joining.locked() and not core.friends:
        raise RoomError("朋友功能沒有啟動，請檢查這套核心的 friends/config.json 與啟動紀錄", 424)
    op = data.get("op") if method == "POST" else "view"
    if op == "preview":
        msg = offered(core, data["invitation"])
        return dict(name=msg["profile"]["name"], agent=msg["profile"]["agent"], relay=msg["relay"])
    if op == "connect":
        return connect(core, data)
    require(op == "view")
    with core.cond:
        agents = {sid: a["name"] for sid, a in core.state["agents"].items() if not a.get("off")}
    return dict(setup=True, name=USER_NAME[:60], agents=agents)


def request(core, method, data):
    if method == "GET":
        return core.friends.request() if core.friends else setup(core, method, data)
    require(method == "POST" and isinstance(data.get("op"), str))
    data.pop("as", None)
    try:
        if not core.friends:
            return setup(core, method, data)
        if data["op"] == "connect":      # another device connected this core first
            return core.friends.request()
        return core.friends.request(**data)
    except relay.Denied:
        raise RoomError("沒有中繼使用權或已被撤銷", 403)
    except (OSError, HTTPException):
        raise RoomError("中繼離線，請稍後再試", 424)
    except (KeyError, TypeError, RecursionError, AttributeError, ValueError) as exc:
        # Never reflect malformed packets, submitted credentials or missing IDs.
        if type(exc) is ValueError and str(exc) in SHOWN:
            raise RoomError(str(exc))
        raise RoomError("請檢查邀請、設定或重新整理")
