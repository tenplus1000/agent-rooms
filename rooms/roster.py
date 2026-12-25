"""總覽給網頁的精簡版：下線的成員只送人數，名單另外要（GET /api/offline）。

網頁每幾秒抓一次總覽，下線的成員會一直累積（實測 1,100 多個，佔九成以上的大小），畫面平常只用得到人數。
完整版照舊是預設：命令列、hook、轉送程式和別台機器上舊版的房間工具都靠它找得到每一個人。

- away：下線或收起來、而且畫面現在用不到的。每間房和整份各有 {n：幾個, rev：名單的指紋}；網頁看 rev 有沒有變，決定手上那份要不要重抓。
- 下線但照樣送的（keep）：全域角色、任何一間房的負責人、跟使用者有私訊的、正在跑一輪的、有訊息在等它收的。
"""
import hashlib
import json

HINT = ("suggest", "done", "pending", "why")
UNUSED = ("delivery", "model", "effort")                    # 下線的人在畫面上用不到的


def _entry(a):
    """名單上的一個人。空的欄位不送；判官建議只有要收起的才附理由（上千人的理由佔一大半）。"""
    out = {k: v for k, v in a.items() if v and k not in UNUSED}
    if "off" in out:
        out["off"] = True
    h = out.get("shelve_hint")
    if h:
        out["shelve_hint"] = {k: h.get(k) for k in HINT} if h.get("suggest") else {"error": True} if h.get("error") else {"suggest": False}
    return out


def _shown(a):
    """總覽裡的一個人：空的欄位不送，送達狀態只留畫面判斷用的那個字，判官看過的原文不送。"""
    out = {k: v for k, v in a.items() if v}
    if "delivery" in out:
        out["delivery"] = {"action": out["delivery"].get("action")}
    if "shelve_hint" in out:
        out["shelve_hint"] = _entry(a)["shelve_hint"]
    return out


def away(view):
    """[(成員, 名單上的樣子)]：總覽裡下線或收起來、畫面現在用不到的。空的欄位不送。"""
    keep = set(view["globals"])
    for r in view["rooms"]:
        keep.add(r["owner"])
        for q in r.get("queued") or ():
            keep.update(q["to"])
    return [_entry(a) for a in view["agents"]
            if (a.get("off") or a.get("shelved")) and not (a["session"] in keep or a.get("dm") or a.get("room_turn"))]


def _count(rows):
    text = json.dumps(rows, ensure_ascii=False, sort_keys=True)
    return {"n": len(rows), "rev": hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]}


def slim(view):
    """完整的總覽 → 網頁輪詢用的。"""
    rows = away(view)
    gone, by_room = {a["session"] for a in rows}, {}
    for a in rows:
        by_room.setdefault(a.get("room_id"), []).append(a)
    # shelved：收起來的不算在畫面的「下線 N」裡
    return {**view, "away": {**_count(rows), "shelved": sum(1 for a in rows if a.get("shelved"))},
            "agents": [_shown(a) for a in view["agents"] if a["session"] not in gone],
            "rooms": [{**r, "members": [m for m in r["members"] if m["session"] not in gone],
                       **({"away": _count(by_room[r["room_id"]])} if r["room_id"] in by_room else {})} for r in view["rooms"]]}


def pick(view, room=None, sids=None):
    """下線名單：全部、某一間房的，或指定的幾個。"""
    want = set(sids) if sids is not None else None
    return [a for a in away(view) if (room is None or a.get("room_id") == room) and (want is None or a["session"] in want)]
