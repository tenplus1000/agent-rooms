"""What an assistant may do with the owner's friends: read the address book and start a letter. Nothing else.
Its errors are read by agents and follow the core's language, unlike the owner's page."""
from rooms.core import RoomError
from rooms.i18n import tr
from . import turn
from .inbox import active, plain, waiting


def allowed(box, sid):
    """Only an assistant the owner named, and not while it still belongs to a friend's letter."""
    if sid not in box.state["contacts"]:
        raise RoomError(tr("你不是聯絡助手，主人可在「個人 → 朋友」設定"), 403)
    if turn.lock_of(box.core.data, sid) is not None:
        raise RoomError(tr("剛讀過朋友的信，要等主人跟你說話才能用工具"), 403)


def listing(box, sid):
    """Who can be written to, and what became of this assistant's own letters. Never any contents."""
    with box.lock:
        allowed(box, sid)
        rows = []
        for f in box.state["friends"].values():
            if not active(f):
                continue
            mine = [m for m in f["letters"].values() if not m["incoming"] and m["agent"] == sid]
            rows.append(dict(id=f["id"][:8], name=f["peer"]["name"], agent=f["peer"]["agent"],
                             status=tr("暫停") if f["paused"] else tr("已開通"), waiting=waiting(f),
                             last=dict(at=mine[-1]["at"], status=mine[-1]["status"]) if mine else None))
        return dict(friends=rows, approval=box.state["approval"], offline=box.offline)


def addressee(box, to):
    to = " ".join(str(to or "").split())
    friends = [f for f in box.state["friends"].values() if active(f)]

    def name(f):
        return " ".join(f["peer"]["name"].split())
    found = [f for f in friends if name(f).casefold() in (to.casefold(), to.casefold().removeprefix("@"))]
    if len(to) >= 8:
        found = [f for f in friends if f["id"].startswith(to)] or found
    if len(found) > 1:
        raise RoomError(tr("有 {0} 位朋友都叫「{1}」，改寫代號：{2}", len(found), to, tr("、").join(f["id"][:8] for f in found)), 409)
    if not found:
        raise RoomError(tr("沒有叫「{0}」的朋友。現在的朋友：{1}", to, tr("、").join(map(name, friends)) or tr("無")), 404)
    return found[0]


def answering(f, sid):
    """The letter this one answers: the friend's latest, if this assistant read it and nothing was written back since."""
    last = list(f["letters"].values())[-1:]
    return last[0]["id"] if last and last[0]["incoming"] and last[0]["agent"] == sid and not last[0]["answered"] else ""


def send(box, sid, to, text):
    """The owner's reply setting decides: held for approval, or sent. The receiving side keeps all its own limits."""
    with box.lock:
        allowed(box, sid)
        f = addressee(box, to)
        name = f["peer"]["name"]
        if f["paused"]:
            raise RoomError(tr("跟「{0}」的連線暫停中，主人恢復後才能寄", name), 409)
        try:
            plain(text)
        except ValueError:
            raise RoomError(tr("信要有內容，只收純文字，最多 2000 字"))
        held = box.state["approval"] != "auto"
        if held and waiting(f) >= box.state["limit"]:
            raise RoomError(tr("給「{0}」的信已經有 {1} 封在等主人核准，先請他到「個人 → 朋友」處理", name, waiting(f)), 409)
        reply = answering(f, sid)
        box.change(lambda: box._draft(f, reply, text, sid, mail=True) if held else box._post(f, reply, text, sid, auto=True, mail=True))
    if held:
        box.core.friend_notification(waiting=True)
    return dict(friend=name, held=held)
