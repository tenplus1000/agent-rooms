"""Production wiring. Only a local file can enable networking or select endpoints."""
from http.client import HTTPException
import json
import sys
import threading

from rooms.core import RoomError
from . import relay
from . import turn
from .inbox import Inbox, plain, require


def configure(core):
    directory = core.data / "friends"
    config = directory / "config.json"
    settings = json.loads(config.read_bytes())
    owner = (directory / "owner.key")
    key = owner.read_text(encoding="ascii").strip() if owner.exists() else None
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


def start(core):
    stop = threading.Event()
    box = configure(core)
    threading.Thread(target=sync_loop, args=(box, stop), daemon=True).start()
    return stop


def request(box, method, data):
    if method == "GET":
        return box.request()
    require(method == "POST" and isinstance(data.get("op"), str))
    data.pop("as", None)
    try:
        return box.request(**data)
    except relay.Denied:
        raise RoomError("沒有中繼使用權或已被撤銷", 403)
    except (OSError, HTTPException):
        raise RoomError("中繼離線，請稍後再試", 424)
    except (KeyError, TypeError, RecursionError, AttributeError, ValueError) as exc:
        # Never reflect malformed packets, submitted credentials or missing IDs.
        if type(exc) is ValueError and str(exc) in (
                "請選一到三位不同的聯絡助手", "設定值超出範圍", "請先選聯絡助手", "邀請已使用、過期或中繼不符",
                "助手都忙碌或未開啟", "助手無法接收", "核對碼不符", "內容已變動，請重新確認"):
            raise RoomError(str(exc))
        raise RoomError("請檢查邀請、設定或重新整理")
