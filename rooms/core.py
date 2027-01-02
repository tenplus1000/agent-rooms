"""房間核心：房間、成員、移動紀錄、訊息、線頭、勿擾、任務。

只用標準函式庫。一個行程一把鎖：所有寫入都在 `self.cond` 裡做，
做完 `notify_all()` 叫醒正在監聽的人。

存放（`data/`）：
  state.json             房間、agent、任務、線頭的目前狀態（先寫暫存檔再 os.replace）
  rooms/<room_id>.jsonl  這間房的全部事件，一行一筆，seq 從 1 起
  moves.jsonl            每一次進出房間

身分：agent 用 session id（acc 的那個）；使用者是 identity.USER（由設定決定）。
"""

import datetime
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
import uuid
from collections import defaultdict
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from rooms import i18n, judge, perms, roster, wakecheck
from rooms.i18n import tr
from rooms.identity import USER, USER_NAME, local_time, owner_label, relay_marks, squash


def read_jsonl(path):
    """讀一份 jsonl；壞掉的行跳過，不讓整個核心起不來。
    2026-12-07：WSL 被 Windows 砍掉時，正在寫的那一行變成一串 NUL，核心啟動讀到就整個掛掉、
    所有房間停擺。先去掉 NUL 再試；還是解不開就跳過並記在 stderr（docker logs 看得到）。"""
    rows = []
    for n, line in enumerate(Path(path).read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        line = line.replace("\x00", "").strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            print(tr("跳過壞掉的一行：{0} 第 {1} 行：{2!r}", path, n, line[:80]), file=sys.stderr, flush=True)
    return rows


# 全域角色：不待在房裡、每間房都看得到、管得動人和房間（不能用使用者的身分發言）。
#   maintainer：改房間工具本身；被 @、房間暫停、訊息送不到時叫醒它
#   resident  ：常駐型代理（掌握全局、派房，不改程式）；被 @、有人 @使用者、房間暫停時叫醒它，另外定時檢查（wakecheck.py）
GLOBAL_KINDS = {
    "maintainer": ("mention", "paused", "delivery"),
    "resident": ("mention", "user", "paused"),
}
# 兩個職位在畫面上的預設叫法；使用者可以改（role_titles），程式不認任何特定的名字
ROLE_TITLES = {"maintainer": "維修", "resident": "常駐"}
DM_VIEW_SECONDS = 25      # 成員對話框：看得到的頁面每 10 秒報一次「開著」，掉一次還撐得住；這麼久沒報就算關了（斷線、當掉、沒電）
ONLINE_SECONDS = 75          # 監聽一輪最長 50 秒，再寬一點才算離線
MAX_HOPS = int(os.environ.get("ROOMS_MAX_HOPS", "60"))   # agent 之間連續互相 @ 幾次就暫停（agentchattr 的 loop guard）；每間房可另設，0＝不限
JUDGE_CONTEXT = 4             # 判官看這則之前最近幾則發言（看得出誰派的工作）
def paused_text(limit):
    return (tr("房間暫停了：agent 之間連續互相 @ 超過 {0} 次（{1} 一直沒出現），之後的訊息照記但不叫醒任何人。"
            "{2} 在房裡、或在任何一個成員自己的對話裡講一句話就恢復；請負責人告訴 {3}。"
            "這間房常需要長時間互傳的話，可以用 hops 調高上限或設成 off。", limit, USER_NAME, USER_NAME, USER_NAME))
EVERYONE = ("all", "全部", "大家")       # i18n-skip
MENTION = re.compile(r"[@＠]([\w\-\.㐀-鿿]+)")     # 全形＠也算：中文輸入法常打出這個；i18n-skip
# 畫面上房間是等角立方體（寬、深 150，高 100，cos 30°／sin 30°）。兩間的位置差剛好是其中一面的距離就算「接上」：
# 地板四個方向加上下疊，共六面。網頁拖近時會吸到這些位置。
_CW, _CD, _CH, _COS, _SIN = 150, 150, 100, 0.866, 0.5
NEIGHBOR_SIDES = {"右後": (_CW * _COS, _CW * _SIN), "左前": (-_CW * _COS, -_CW * _SIN),
                  "左後": (-_CD * _COS, _CD * _SIN), "右前": (_CD * _COS, -_CD * _SIN),
                  "上": (0, -_CH), "下": (0, _CH)}
NEIGHBOR_SLACK = 2.0
JUDGE_LAST_CHARS = 1200   # 判官看前文時，最後一則給這麼長（其他每則 200 字）
NEW_ROOM_GAP = 340        # 新房離旁邊那間的格距（遠大於貼邊的距離，不會自動接上）
NEW_ROOM_CLEAR = 260      # 跟任何一間在兩個方向都近於這個距離就算擠到，往下挪一格


def gate_enforce_ready():
    return os.environ.get("ROOMS_GATE_ENFORCE", "").strip().lower() == "ready"


def _tokens_wan(n):
    """14.4 萬、100 萬。"""
    wan = n / 10000
    if i18n.lang() == "en":
        return f"{n / 1e6:.1f}M".replace(".0M", "M") if n >= 1e6 else f"{n / 1000:.0f}k"
    return (f"{wan:.1f}".rstrip("0").rstrip(".") if wan < 100 else f"{wan:.0f}") + tr(" 萬")


class RoomError(Exception):
    """給呼叫端看的錯誤；HTTP 層轉成 4xx。"""

    def __init__(self, message, status=400, **data):
        super().__init__(message)
        self.status = status
        self.data = data            # 跟錯誤訊息一起回的欄位，給程式讀（例如分段上傳目前收到多少）


def _now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _notice_time(value):
    """命令列與 datetime-local 都是台北時間，存成帶時區的 UTC。"""
    try:
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d", value):
            raise ValueError
        local = datetime.datetime.fromisoformat(value).replace(tzinfo=ZoneInfo("Asia/Taipei"))
        return local.astimezone(datetime.timezone.utc).isoformat()
    except (ValueError, OverflowError):
        raise RoomError(tr("公告時間請填台北時間，例如 2026-12-25 16:00"), 400)


def _notice_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


# 工具的分類：畫面右側照這三類排，加新工具時照該類的模板填（見 contrib/tool-templates.md）
TOOL_KINDS = {"dashboard": "儀表板", "database": "資料庫與檢視介面", "assistant": "助手工具"}
TOOL_PORT_BASE = 18800
# https 入口的工具轉送另開一組埠（同一個 tailnet 埠只能是 http 轉發或 https 其中一種），= 原埠 + 這個位移。
# 要跟 rooms.tool_proxy 的 --origin https://…=+N 一致。
TOOL_HTTPS_OFFSET = int(os.environ.get("ROOMS_TOOL_HTTPS_OFFSET", "100"))
TOOL_SESSION_SECONDS = 1800
HELPER_ID = "K0"   # 保留，工具登記從 K1 開始
HELPER_PORT = int(os.environ.get("ROOMS_LOCAL_PORT", "").strip() or 0) or 8777     # 0 是不開小幫手，頁面照舊去問預設的埠

SELF_WAKES = 3          # SELF_WINDOW 秒內被自己叫醒幾次（中間沒有別人的訊息）之後就不再叫：防空轉
SELF_WINDOW = 1800      # 只看最近 30 分鐘：每小時回來看一次的排程不會被擋

HEARTBEAT_SAVE = 30
# 看板卡片與每一列的狀態（畫面上用中文）
PLAN_STATUSES = {"todo": "還沒開始", "doing": "進行中", "blocked": "卡住", "ready": "可以結案", "done": "已結案"}
# 卡連到的房的主持能自己改的卡片狀態（使用者 12-19：「除了卡住跟結案，保持我跟全域，其他狀態要開放房間主持來改」）
PLAN_HOST_STATUSES = ("todo", "doing", "ready")
PLAN_ROW_FIELDS = ("text", "status", "room", "task", "note", "deadline")
PLAN_DEADLINE_COLORS = {"days": [30, 14, 7], "colors": ["#4ade80", "#facc15", "#fb923c", "#f87171"]}
# 優先序＝房內排名：卡在它連的每一間房裡各有一個名次（1 最優先），沒連房的卡另成一組「全域」排名。
# 同一組的名次不重複、從 1 連續排；卡進房排最後，離開房間時後面的往前補。存在 card["rank"] = {房號或 "_": 名次}
PLAN_GLOBAL = "_"
PLAN_GLOBAL_NAME = "全域"
_OLD_PRIORITY = {"high": 0, "mid": 1, "low": 2}          # 舊版高中低：轉成排名時用來決定先後
PLAN_SENT_KEEP = 20          # 卡上留最近幾筆「已送出」
PLAN_APPROVE_KEEP = 50      # 每一列的同意紀錄留最近幾筆
PLAN_LOG_KEEP = 200          # 看板編輯紀錄：每張卡留最近幾筆
PLAN_TITLE_MAX, PLAN_TEXT_MAX, PLAN_NOTE_MAX = 200, 1000, 1000
NOTEBOOK_MAX = 200_000
NOTEBOOK_SETTLE = 30.0       # 記事本存檔後停這麼多秒沒再改，才算改完一次、叫醒看板管理者
NOTEBOOK_WAKE_CHARS = 3000   # 叫醒看板管理者時附的記事本字數上限（其餘用指令看）
# 授權判官的房間模式：關＝不送判官；觀察＝送判官、只記錄不攔；開＝依判決攔工具。
# 開要等判官驗收過，核心才肯切（ROOMS_GATE_ENFORCE=ready），之前一律擋下，畫面也標未就緒。
GATE_MODES = ("off", "observe", "enforce")


class Core(wakecheck.WakeCheck):
    def __init__(self, data_dir):
        self.data = Path(data_dir)
        (self.data / "rooms").mkdir(parents=True, exist_ok=True)
        self.cond = threading.Condition()
        self._dm_viewers = {}   # session -> {開著它對話框的那一頁: (到期時間, 計時器, 第幾次回報, 哪種裝置)}；剛關的到期時間是 0，只在記憶體
        self._dm_given = {}     # 私訊頻道 -> 遠端成員 listen 時給到第幾則：它先回、後確認收到時，知道回到哪一則
        self._upload_lock = threading.Lock()   # 分段上傳：查大小和接著寫要一口氣做完（見 _save_part）
        self._dm_relays = None  # {session: "slack"／"fire"}：本機轉送程式替誰收訊息、叫醒誰（見 set_windows）；None 是還沒回報過
        self._tool_grants = {}  # 短票和轉送 cookie 只在記憶體，核心重開就失效
        self._downloads = {}    # 附件的下載票，同樣只在記憶體（見 download_ticket）
        self.friends = None
        self.letters = None         # 朋友來信交給聯絡助手的那一段（rooms/friends/turn.py）；沒接朋友功能就是 None
        self._push = None       # Web Push，第一次用到才載入（見 _pusher）
        from rooms import fcm, handoff, notifications
        self.notifications = notifications.Notifications(self.data / "notifications.log")
        self._fcm = fcm.configured(self.data / "push")
        self._overview_condition = threading.Condition()
        self._overview_revision = 0
        self._handoffs = handoff.Handoffs(self._overview_changed)   # 傳到手機的文字，只在記憶體
        fresh = not (self.data / "state.json").exists()
        self.state = self._load()
        self._start_language(fresh)
        self.events = {}          # room_id -> list[event]，啟動時從 jsonl 讀回
        for room_id in self.state["rooms"]:
            path = self._events_path(room_id)
            rows = []
            if path.exists():
                rows = read_jsonl(path)
            self.events[room_id] = rows
        self.progress = {}        # 給使用者看的房間過程，不進 events、游標或成員上下文
        for rid in self.events:
            path = self._progress_path(rid)
            if path.exists():
                self.progress[rid] = read_jsonl(path)
        self._drop_stale_cursors()
        with self.cond:
            self._adopt_desks()
            if not self.state.get("hidden_split"):
                # 2026-12-14 起隱藏只管畫不畫、暫停另外記；之前隱藏的房都等於暫停，照舊歸到「隱藏＋暫停」
                for room in self.state["rooms"].values():
                    if room.get("hidden"):
                        room["paused"] = True
                self.state["hidden_split"] = True
                self._save()
            self._save_gates()                      # 啟動時就重算：hook 不能讀到上一版程式寫的舊格式
            book = self.state.get("notebook") or {}
            if book.get("pending"):                 # 存了記事本、還沒等到叫醒管理者就重啟：接著等
                self._notebook_timer(NOTEBOOK_SETTLE - (time.time() - book.get("edited", 0)))

    # ── 存放 ─────────────────────────────────────────────

    def _load(self):
        path = self.data / "state.json"
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        return {"rooms": {}, "agents": {}, "tasks": {}, "threads": {}, "seq": {"room": 0, "task": 0, "thread": 0}}

    SLOW_SAVE = 1.0          # 存狀態檔超過這麼久記一筆（拿著鎖存，慢了大家都在等）

    def _save(self):
        started = time.monotonic()
        path = self.data / "state.json"
        tmp = path.with_suffix(".tmp")
        # 不縮排：拿著鎖存整份（好幾 MB），縮排會讓 json 改走慢的那條路，時間多一倍，機器忙時大家都在等這把鎖
        text = json.dumps(self.state, ensure_ascii=False)
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
        self._save_gates()
        took = time.monotonic() - started
        if took >= self.SLOW_SAVE:
            self.slow_note({"what": "save", "sec": round(took, 2), "mb": round(len(text) / 1e6, 1)})

    def slow_note(self, row):
        """核心慢下來的紀錄（data/slow.jsonl）：哪個請求、存檔花了多久。只追加，寫不進去就算了，不影響本來的事。"""
        try:
            with open(self.data / "slow.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"at": _now(), **row}, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _save_gates(self):
        """gates.json：給 Claude Code 掛的判官 hook 唯讀查「這個對話在哪間房、那間房是什麼模式」。
        格式固定（version 1），只在內容變了才重寫。不在任何房間的對話跟著全域走：全域＝維修專屬房的開關
        （default 欄位；不管維修的視窗開不開都算）。沒登記過的對話 hook 也要用 default。"""
        rooms = {rid: r.get("gate", "off") for rid, r in self.state["rooms"].items()}
        home = self._global_gate_room()
        default = {"room_id": home, "mode": rooms.get(home, "off") if home else "off"}
        sessions = {}
        for sid, a in self.state["agents"].items():
            rid = a.get("room_id") if a.get("room_id") in rooms else None
            sessions[sid] = {"room_id": rid, "mode": rooms[rid] if rid else default["mode"],
                             "kind": a.get("kind", ""), "name": a.get("name", ""), "global": not rid}
        text = json.dumps({"version": 1, "enforce_ready": gate_enforce_ready(), "rooms": rooms,
                           "default": default, "sessions": sessions}, ensure_ascii=False, indent=1, sort_keys=True)
        if text == getattr(self, "_gates_text", None):
            return
        path = self.data / "gates.json"
        tmp = path.with_suffix(".gtmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
        self._gates_text = text

    def _save_listen(self, changed, heartbeat):
        """監聽大多沒有任何變動（轉送程式替每個成員掛一條，整份狀態一存就是幾 MB）：
        游標動了才存；心跳只影響畫面上的在不在，重啟後會自己更新，最多每 30 秒存一次。"""
        if changed or (heartbeat and time.time() - getattr(self, "_heartbeat_saved", 0) > HEARTBEAT_SAVE):
            if heartbeat:
                self._heartbeat_saved = time.time()
            self._save()

    def _progress_path(self, room_id):
        return self.data / "rooms" / f"{room_id}.progress.jsonl"

    def _events_path(self, room_id):
        return self.data / "rooms" / f"{room_id}.jsonl"

    def _next(self, kind, prefix):
        self.state["seq"][kind] += 1
        return f"{prefix}{self.state['seq'][kind]}"

    def _free_room_id(self):
        """房號用最小的空號：刪掉的房間讓出號碼（舊的游標、任務、討論串在刪房時已經跟它脫鉤）。
        號碼交出去前再把所有人對這個號碼的舊游標清掉：11-25 以前刪的房沒有清，留下的游標比新房的
        訊息編號還大，新房的訊息就永遠算「已讀」，叫不醒人（2026-12-02 R1）。"""
        n = 1
        while f"R{n}" in self.state["rooms"] or (self.data / "rooms" / f"R{n}.jsonl").exists():
            n += 1
        for agent in self.state["agents"].values():
            agent.get("cursor", {}).pop(f"R{n}", None)
        for rec in self.state.get("wake_check", {}).values():
            for marks in (rec["marks"], rec["told"]):
                marks.pop(f"R{n}", None)
        return f"R{n}"

    def _drop_stale_cursors(self):
        """啟動時清掉不存在的房間的游標；游標比房裡最後一則還大的（舊房號的殘留）拉回最後一則。"""
        for agent in self.state.get("agents", {}).values():
            cursor = agent.get("cursor", {})
            for room_id in list(cursor):
                if room_id not in self.state["rooms"]:
                    cursor.pop(room_id)
                elif cursor[room_id] > len(self.events.get(room_id, [])):
                    cursor[room_id] = len(self.events.get(room_id, []))

    def _emit(self, room_id, kind, actor, **fields):
        room = self.state["rooms"].get(room_id) or {}
        if room.get("paused") and actor != USER and kind == "post" and fields.get("wake"):
            # 暫停中的房：訊息照記，不叫醒任何人（從別房轉進來的也一樣；使用者自己開口的照送）
            fields = {**fields, "wake": [], "held": True, "held_wake": list(fields["wake"])}
        rows = self.events.setdefault(room_id, [])
        event = {"seq": len(rows) + 1, "at": _now(), "room_id": room_id, "type": kind,
                 "from": actor, "from_name": self._speaker(actor),
                 **({"remote": True} if self._elsewhere(actor) else {}), **fields}
        rows.append(event)
        with self._events_path(room_id).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        if kind in ("post", "task") and actor in self.state["agents"] and not event.get("background"):
            self.state["agents"][actor].pop("passive", None)      # 他說話了：不是只被順帶通知（見 wakecheck._woken_by）
        self._wake_note(event.get("wake"))
        return event

    def _speaker(self, actor):
        """訊息上標的發言者：全域職位的現任名字跟職位叫法不一樣時兩個都標（「阿明（管家）」），
        別人看得出這是 @管家 找的那一個。"""
        name = self.name_of(actor)
        alias = (self._shown_globals().get(actor) or {}).get("alias")
        return tr("{0}（{1}）", name, alias) if alias and alias != name else name

    def _commit(self):
        self._save()
        self._overview_changed()
        self.cond.notify_all()

    def _overview_changed(self):
        with self._overview_condition:
            self._overview_revision += 1
            self._overview_condition.notify_all()

    def wait_for_overview_change(self, revision, timeout):
        """回目前版本；第一次連線或上次推送後已有變動就立即回。"""
        with self._overview_condition:
            self._overview_condition.wait_for(lambda: self._overview_revision != revision, timeout)
            return self._overview_revision

    # ── 傳一段文字到使用者的裝置（rooms/handoff.py）──────────

    def handoff_send(self, actor, text, secret=False):
        with self.cond:
            if not self._admin(actor):
                raise RoomError(tr("只有{0}和全域角色能傳文字到他的裝置", USER_NAME), 403)
        try:
            return self._handoffs.send(text, secret)
        except ValueError as error:
            raise RoomError(str(error))

    # ── 剪貼簿同步，電腦 → 手機：小幫手送來，常駐連線送走，只留最新一段在記憶體（rooms/notifications.py）──

    def clipboard_publish(self, actor, text):
        from rooms.handoff import check
        if actor != USER:
            raise RoomError(tr("只有{0}的電腦能同步剪貼簿", USER_NAME), 403)
        try:
            check(text)
        except ValueError as error:
            raise RoomError(str(error))
        self.notifications.publish_clip(text)
        return {"sent": True}

    def clipboard_wanted(self, actor):
        if actor != USER:
            raise RoomError(tr("只有{0}的電腦能同步剪貼簿", USER_NAME), 403)
        return {"wanted": self.notifications.clip_wanted()}

    def handoff_waiting(self, actor, keyed):
        """keyed：這個請求帶的是使用者的鑰匙。沒帶的（本機入口）看不到機密的那幾段。"""
        if actor != USER:
            raise RoomError(tr("只有{0}的裝置能收", USER_NAME), 403)
        return self._handoffs.waiting(keyed)

    def handoff_drop(self, actor, key, keyed):
        if actor != USER:
            raise RoomError(tr("只有{0}的裝置能收", USER_NAME), 403)
        return self._handoffs.drop(key, keyed)

    # ── 查詢小工具 ───────────────────────────────────────

    def name_of(self, actor):
        if actor == USER:
            return USER_NAME
        agent = self.state["agents"].get(actor)
        return agent["name"] if agent else actor

    def _room(self, room_id):
        room = self.state["rooms"].get(room_id)
        if not room:
            raise RoomError(tr("沒有這間房：{0}", room_id), 404)
        return room

    def _agent(self, session):
        agent = self.state["agents"].get(session)
        if not agent:
            raise RoomError(tr("這個 session 還沒登記：{0}", session), 404)
        return agent

    def _members(self, room_id):
        return [sid for sid, a in self.state["agents"].items() if a.get("room_id") == room_id]

    def _global_gate_room(self):
        """全域判官開關放在維修的專屬房（沒有維修就沒有全域，當成關）。"""
        maint = {sid for sid, g in self._globals().items() if g.get("kind") == "maintainer"}
        for rid, r in self.state["rooms"].items():
            if r.get("desk") in maint or r.get("desk_kind") == "maintainer":
                return rid
        return None

    @staticmethod
    def _title(kind, title):
        """職位叫法照目前語言顯示：使用者自訂的照原樣；存著的是預設叫法（不管哪種語言的）就換成現在這種。"""
        return tr(ROLE_TITLES[kind]) if kind in ROLE_TITLES and (title or ROLE_TITLES[kind]) in i18n.both(ROLE_TITLES[kind]) else title

    def _shown_globals(self):
        return {sid: {**g, "alias": self._title(g["kind"], g["alias"]) if g.get("alias") else g.get("alias", "")}
                for sid, g in self._globals().items()}

    def _globals(self):
        """{session: {"kind", "alias"}}。"""
        return self.state.setdefault("globals", {})

    def role_titles(self):
        """{kind: 職位叫法}：使用者設的；沒設過就用現任的叫法（舊資料），再沒有用預設。"""
        stored = self.state.get("role_titles") or {}
        holders = {g["kind"]: g.get("alias") for g in self._globals().values() if g.get("alias")}
        return {k: self._title(k, stored.get(k) or holders.get(k) or d) for k, d in ROLE_TITLES.items()}

    def role_perms(self):
        """{職位: {權限: 開或關}}：只列受限的職位（維修不受限，不在裡面）。"""
        stored = self.state.get("role_perms")
        return {kind: perms.merged(stored, kind) for kind in perms.DEFAULTS}

    def perms_for(self, session):
        """這個對話現在坐的職位和那個職位的權限（hook、命令列、轉送程式查）；不受限回 perms 為 None。"""
        with self.cond:
            g = self._globals().get(session)
            kind = g["kind"] if g else ""
            got = perms.merged(self.state.get("role_perms"), kind) if kind else None
            return {"session": session, "kind": kind, "title": self.role_titles().get(kind, "") if kind else "",
                    "perms": got}

    def _require_perm(self, session, perm):
        """session 坐的職位不允許 perm 就擋（拿著鎖時呼叫）。限制跟著職位，不看是哪個對話。"""
        g = self._globals().get(session)
        got = perms.merged(self.state.get("role_perms"), g["kind"]) if g else None
        if got is not None and not got.get(perm):
            raise RoomError(perms.refusal(self.role_titles().get(g["kind"], g["kind"]), perm, g["kind"]), 403)

    def set_role_perms(self, actor, kind, changes):
        """使用者調職位的權限（changes：{權限: 開或關}，沒寫的不動）。坐在職位上的 agent 自己不能改。"""
        if actor != USER:
            raise RoomError(tr("只有使用者能改職位的權限"), 403)
        if kind not in perms.DEFAULTS:
            raise RoomError(tr("這個職位沒有可以調的權限：{0}（可以調的：{1}）", kind, tr('、').join(perms.DEFAULTS)))
        unknown = set(changes) - set(perms.DEFAULTS[kind]) - {perms.COMMANDS}
        if unknown:
            raise RoomError(tr("沒有這種權限：{0}（有：{1}）", tr('、').join(sorted(unknown)), tr('、').join(perms.DEFAULTS[kind])))
        commands = changes.pop(perms.COMMANDS, None)
        if commands is not None:
            if not isinstance(commands, list) or not all(isinstance(c, str) and c.startswith("/") for c in commands):
                raise RoomError(tr("放行的程式要寫完整路徑（/ 開頭）"))
        with self.cond:
            stored = self.state.setdefault("role_perms", {}).setdefault(kind, {})
            for key, value in changes.items():
                stored[key] = value in (True, 1, "1", "true", "on", "yes")
            if commands is not None:
                stored[perms.COMMANDS] = sorted(set(commands))
            self._commit()
            return {"kind": kind, "perms": perms.merged(self.state["role_perms"], kind)}

    def set_role_title(self, actor, kind, title):
        """改職位的叫法（房裡 @ 它就找現任的）。現任自己的名字不動，名字用「改名」改。"""
        if actor != USER:
            raise RoomError(tr("只有使用者能改職位名稱"), 403)
        if kind not in GLOBAL_KINDS:
            raise RoomError(tr("沒有這種全域角色：{0}", kind))
        title = " ".join(str(title or "").split())
        if not title or len(title) > 20:
            raise RoomError(tr("職位名稱要 1～20 個字"))
        with self.cond:
            other = [k for k, t in self.role_titles().items() if k != kind and t == title]
            if other:
                raise RoomError(tr("「{0}」已經是另一個職位的名稱", title))
            holders = [sid for sid, g in self._globals().items() if g["kind"] == kind]
            if any(a["name"] == title for sid, a in self.state["agents"].items() if sid not in holders):
                raise RoomError(tr("「{0}」是別的對話的名字，@ 起來會分不清", title))
            for sid in holders:
                self._globals()[sid]["alias"] = title
            self.state.setdefault("role_titles", {})[kind] = title
            self._commit()
            return {"kind": kind, "title": title, "holders": holders}

    def _woken_on(self, why):
        """這種事要叫醒哪些全域角色（why：paused、delivery、user）。"""
        return [sid for sid, g in self._globals().items() if why in GLOBAL_KINDS.get(g["kind"], ())]

    def _admin(self, actor):
        """使用者或全域角色：管得動任何人、任何房間。全域角色發言就是它自己，不能用使用者的身分。"""
        return actor == USER or (bool(actor) and actor in self._globals())

    def _can_see(self, actor, room_id):
        """知識邊界：使用者和維修看得到每一間；agent 看得到自己此刻所在的那一間，和自己負責的那一間。
        負責人暫時去別間，他負責的那間照樣是他的：叫他的事送得到他手上，他也要看得到前後文、在那間回話。
        發言、附檔、紀錄、白板、任務都問這裡，卸任當下就看不到了。"""
        dm = (self.state["rooms"].get(room_id) or {}).get("dm")
        if dm:                                    # 成員對話：只有使用者和那個成員，全域角色也看不到（使用者自己的常駐要讀全文走 wakecheck.dm_read）
            return actor in (USER, dm)
        if self._admin(actor):
            return True
        agent = self.state["agents"].get(actor)
        return bool(agent) and (agent.get("room_id") == room_id or
                                (self.state["rooms"].get(room_id) or {}).get("owner") == actor or
                                self._guest(actor, room_id))

    GUEST_DAYS = 3

    def _guest(self, session, room_id):
        """使用者在這間 @ 了別房的主持，請他來這間看：之後幾天他看得到、也能在這間回話（2027-01-02）。"""
        at = ((self.state["rooms"].get(room_id) or {}).get("guests") or {}).get(session)
        if not at:
            return False
        try:
            return time.time() - datetime.datetime.fromisoformat(at).timestamp() < self.GUEST_DAYS * 86400
        except ValueError:
            return False

    def _require_see(self, actor, room_id):
        self._room(room_id)
        if not self._can_see(actor, room_id):
            raise RoomError(tr("你不在這間房，看不到它的內容"), 403)

    def _is_room_owner(self, actor, room_id):
        """管房間的動作（改名、隱藏、暫停、白板、上限、位置……）都先問這裡；成員對話沒有這些可以管。"""
        if (self.state["rooms"].get(room_id) or {}).get("dm"):
            self._plain_room(room_id)
        return self._admin(actor) or self._room(room_id)["owner"] == actor

    def _plain_room(self, room_id):
        """要的是一般房間；成員對話的頻道不能進、不能管、不能接工具。"""
        room = self._room(room_id)
        if room.get("dm"):
            raise RoomError(tr("{0} 是{1}跟成員的私訊，不是房間", room_id, USER_NAME))
        return room

    def _online(self, agent):
        """在聽房間，或轉送程式剛看到它有視窗開著（Codex、背景成員不會一直來聽，視窗開著也算線上）。"""
        now = time.time()
        seen, window = agent.get("listening_at"), agent.get("window_at")
        return bool(seen) and now - seen < ONLINE_SECONDS or bool(window) and now - window < ONLINE_SECONDS

    def _has_window(self, agent):
        """真的有視窗開著（背景跑的那一輪不算）。"""
        seen = agent.get("open_at")
        return bool(seen) and time.time() - seen < ONLINE_SECONDS

    def _has_shell(self, agent):
        """視窗包在輸入外殼裡：轉送程式能替使用者把字打進去。"""
        seen = agent.get("shell_at")
        return bool(seen) and time.time() - seen < ONLINE_SECONDS

    # ── agent 登記 ──────────────────────────────────────

    def register(self, session, kind="", name="", spawned_by=None, platform="", auto_name=False):
        """登記或更新一個點。名字沒給就用 session 前 8 碼；之後使用者可以改。

        platform：跑在哪家的雲端助理（例如 ChatGPT）。有寫的，網頁用雲端助理的顏色畫，提示寫出平台名。

        spawned_by：這個對話是房間替人在背景開的（沒有視窗），轉送程式可以直接載入它送訊息。
        """
        if not session or session == USER:
            raise RoomError(tr("session id 不合法"))
        with self.cond:
            agent = self.state["agents"].get(session)
            if agent is None and spawned_by:
                self._require_perm(spawned_by, "spawn")
            if agent is None:
                if name and not auto_name:
                    self._check_name_free(name, session)    # 新成員不能跟任何人同名（包括下線的），@ 才不會找錯人
                agent = {"session": session, "kind": kind, "name": name or session[:8],
                         "room_id": None, "dnd": False, "cursor": {}, "listening_at": 0,
                         "registered_at": _now()}
                self.state["agents"][session] = agent
                if spawned_by:
                    agent["headless"] = {"at": time.time(), "by": spawned_by, "spawned": True}
                if platform:
                    agent["platform"] = platform
                if auto_name:
                    agent["auto_name"] = True       # 名字是房間自動取的：之後換成對話名稱（見 set_auto_names）
            else:
                if platform:
                    agent["platform"] = "" if platform == "none" else platform
                if kind:
                    agent["kind"] = kind
                if name and not auto_name:
                    self._check_name_free(name, session)
                    agent["name"] = name
                    agent["auto_name"] = False      # 有人指定了名字：不再自動改
            self._commit()
            return dict(agent)

    def name_free(self, name):
        """開新成員之前先問名字能不能用（開了對話才登記失敗，會留下沒人管的對話）。"""
        with self.cond:
            self._check_name_free(str(name or "").strip(), None)
        return {"free": True}

    def _check_name_free(self, name, session):
        if name.lower() == USER:
            raise RoomError(tr("{0} 這個名字保留給使用者", USER))
        for sid, a in self.state["agents"].items():
            if sid != session and a["name"] == name:
                if a.get("off"):
                    raise RoomError(tr("名字 {0} 已經有人用了（是下線的成員）。接手的新成員請換個名字，例如「{0}二」", name))
                raise RoomError(tr("名字 {0} 已經有人用了", name))

    def rename(self, actor, session, name):
        if not self._admin(actor) and actor != session:
            raise RoomError(tr("只有使用者、維修或本人能改名"), 403)
        with self.cond:
            agent = self._agent(session)
            self._check_name_free(name, session)
            agent["name"] = name
            agent["auto_name"] = False              # 手動改過：不再照對話名稱自動改
            self._commit()
            return dict(agent)

    def set_accounts(self, accounts, settings=None):
        """轉送程式回報各成員用的帳號名（本機才收），畫面上跟名字一起顯示。有變才存檔。
        settings：背景成員目前的 {model, effort}（room model 換的）；有給 settings 時，不在裡面的就不是背景成員。"""
        changed = 0
        with self.cond:
            for sid, name in (accounts or {}).items():
                agent = self.state["agents"].get(sid)
                name = str(name or "").strip()[:40]
                if agent and name and agent.get("account") != name:
                    agent["account"] = name
                    changed += 1
            if settings is not None:
                for sid, agent in self.state["agents"].items():
                    s = settings.get(sid)
                    new = {"model": str(s.get("model") or "")[:80], "effort": str(s.get("effort") or "")[:20]} if isinstance(s, dict) else None
                    if agent.get("settings") != new:
                        if new is None:
                            agent.pop("settings", None)
                        else:
                            agent["settings"] = new
                        changed += 1
            if changed:
                self._commit()
        return {"changed": changed}

    def set_auto_names(self, found):
        """轉送程式回報各對話在 Claude／Codex 裡的名稱與工作資料夾（本機才收）：{session: {"title", "cwd"}}。

        名字是房間自動取的才換成對話名稱：新登記時標了 auto_name 的；還沒有這個標記的舊對話（12-17 以前登記），
        名字等於對話 id 前 8 碼或工作資料夾名稱（以前自動取名的兩種）也算。手動改過（auto_name=False）、
        房間開的成員（派工時取了名字）不動。名稱被別人用了就加上「 2」「 3」。"""
        renamed = {}
        with self.cond:
            taken = {a["name"] for a in self.state["agents"].values()}
            for sid, info in (found or {}).items():
                agent = self.state["agents"].get(sid)
                title = " ".join(str((info or {}).get("title") or "").split())[:40]
                if not agent or not title or title.lower() == USER:
                    continue
                flag = agent.get("auto_name")
                if flag is None:
                    base = os.path.basename(str((info or {}).get("cwd") or "").rstrip("/"))
                    spawned = (agent.get("headless") or {}).get("spawned")
                    flag = not spawned and agent["name"] in (sid[:8], base)
                if not flag or agent["name"] == title:
                    continue
                name, n = title, 2
                while name in taken and name != agent["name"]:
                    name, n = f"{title} {n}", n + 1
                if name == agent["name"]:
                    continue
                taken.discard(agent["name"])
                taken.add(name)
                agent["name"], agent["auto_name"] = name, True
                renamed[sid] = name
            if renamed:
                self._commit()
        return {"renamed": renamed}

    # ── 房間與移動 ──────────────────────────────────────

    def create_room(self, actor, name, owner=None):
        """開房。開的人就是負責人；使用者或維修可以指定別人當負責人，自己不進去。"""
        if not name.strip():
            raise RoomError(tr("房間要有名字"))
        with self.cond:
            if actor != USER:
                self._agent(actor)
            if owner and owner != actor:
                if not self._admin(actor):
                    raise RoomError(tr("只有使用者或維修能替房間指定別的負責人"), 403)
                if owner != USER:
                    self._agent(owner)
            room_id = self._free_room_id()
            self.state["rooms"][room_id] = {"room_id": room_id, "name": name.strip(), "owner": owner or actor,
                                            "created_at": _now(), "whiteboard": ""}
            pos = self._new_room_pos()
            if pos:
                self.state["rooms"][room_id]["pos"] = pos
            self.events[room_id] = []
            self._emit(room_id, "room_created", actor, name=name.strip())
            new_owner = owner or actor
            if new_owner != USER:
                # 一個 agent 只負責一間：開新房當負責人，原本負責的那間交還使用者
                self.state["rooms"][room_id]["released"] = self._release_hosting(actor, new_owner, keep=room_id)
            self._commit()
            return dict(self.state["rooms"][room_id])

    def _new_room_pos(self):
        """新房的位置：看得到的房間旁邊、最靠近那群房間中心的空位（跟任何一間，包括隱藏的，都不重疊）。

        2026-12-17 以前是放在「最右邊那間」的右邊，但隱藏的房也算進去：隱藏的房擺在很遠的地方時，
        新房就跟著跑到畫面外，離其他房間很遠。
        候選位置是每間看得到的房往八個方向、一到兩格（NEW_ROOM_GAP）的地方，間距夠大不會自動接上。
        還沒有任何房擺過位置就回 None（畫面照舊排）。"""
        placed = [r for r in self.state["rooms"].values() if r.get("pos") and not r.get("desk")]
        if not placed:
            return None
        taken = [r["pos"] for r in placed]
        anchors = [r["pos"] for r in placed if not r.get("hidden")] or taken
        cx = sum(p[0] for p in anchors) / len(anchors)
        cy = sum(p[1] for p in anchors) / len(anchors)
        free = lambda x, y: not any(abs(px - x) < NEW_ROOM_CLEAR and abs(py - y) < NEW_ROOM_CLEAR for px, py in taken)
        for ring in (1, 2, 3):
            spots = [(ax + dx * NEW_ROOM_GAP, ay + dy * NEW_ROOM_GAP) for ax, ay in anchors
                     for dx in range(-ring, ring + 1) for dy in range(-ring, ring + 1) if max(abs(dx), abs(dy)) == ring]
            spots = [s for s in spots if free(*s)]
            if spots:
                x, y = min(spots, key=lambda s: ((s[0] - cx) ** 2 + (s[1] - cy) ** 2, s[1], s[0]))
                return [float(x), float(y)]
        x = max(p[0] for p in anchors) + NEW_ROOM_GAP        # 擠到三圈都滿了：放在最右邊那間的右邊
        y = min(p[1] for p in anchors)
        while not free(x, y):
            y += NEW_ROOM_GAP
        return [float(x), float(y)]

    def delete_room(self, actor, room_id, evict=False):
        """刪房間（使用者或維修；常駐代理不能刪）。房裡要先沒人；紀錄搬到 rooms/deleted/ 封存，不真的刪。

        evict：房裡的人全部下線時，先把他們移出房間再刪（畫面上確認過才送）。
        """
        with self.cond:
            if actor != USER and self._globals().get(actor, {}).get("kind") != "maintainer":
                raise RoomError(tr("只有使用者或維修能刪房間"), 403)
            room = self._plain_room(room_id)
            if evict:
                awake = [self.name_of(m) for m in self._members(room_id) if not self.state["agents"][m].get("off")]
                if awake:
                    raise RoomError(tr("{0} 裡還有沒下線的人：{1}", room['name'], tr('、').join(awake)))
                for m in self._members(room_id):
                    self.move(actor, m, None)
            if self._members(room_id):
                raise RoomError(tr("{0} 裡還有人：先把成員移出去（move <名字> none）再刪", room['name']))
            archive = self.data / "rooms" / "deleted"
            archive.mkdir(parents=True, exist_ok=True)
            stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
            source = self._events_path(room_id)
            if source.exists():
                source.rename(archive / f"{room_id}-{stamp}.jsonl")
            progress = self._progress_path(room_id)
            if progress.exists():
                progress.rename(archive / f"{room_id}-{stamp}.progress.jsonl")
            self.progress.pop(room_id, None)
            for thread in self.state["threads"].values():
                if thread["room_id"] == room_id and not thread.get("closed"):
                    thread.update(closed=_now(), closed_by=actor, note=tr("房間刪掉了"))
            # 號碼會讓給下一間新房：舊房的游標、任務、討論串改掛封存名，免得新房接到舊的讀取位置或任務
            gone = f"{room_id}~{stamp}"
            for agent in self.state["agents"].values():
                agent.get("cursor", {}).pop(room_id, None)
                if (agent.get("room_turn") or {}).get("room_id") == room_id:
                    agent.pop("room_turn")
            for item in list(self.state["threads"].values()) + list(self.state["tasks"].values()):
                if item.get("room_id") == room_id:
                    item["room_id"] = gone
            del self.state["rooms"][room_id]
            self.events.pop(room_id, None)
            with (self.data / "moves.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"at": _now(), "deleted_room": room_id, "name": room["name"], "by": actor},
                                    ensure_ascii=False) + "\n")
            self._commit()
            return {"room_id": room_id, "deleted": room["name"]}

    def set_room_pos(self, actor, room_id, x, y):
        """畫面上房間擺在哪（使用者、全域角色或負責人拖的）。接上或拉開別間時，兩邊房裡都記一筆。"""
        with self.cond:
            if not self._is_room_owner(actor, room_id):
                raise RoomError(tr("只有使用者、全域角色或負責人能搬房間"), 403)
            before = set(self.neighbors(room_id))
            self._room(room_id)["pos"] = [float(x), float(y)]
            after = set(self.neighbors(room_id))
            for other in sorted(after - before):
                for a, b in ((room_id, other), (other, room_id)):
                    self._emit(a, "linked", actor, other=b, other_name=self.state["rooms"][b]["name"])
            for other in sorted(before - after):
                for a, b in ((room_id, other), (other, room_id)):
                    self._emit(a, "unlinked", actor, other=b, other_name=self.state["rooms"][b]["name"])
            self._commit()
            return {"room_id": room_id, "pos": self.state["rooms"][room_id]["pos"]}

    # ── 本機工具：使用者自己在跑的網頁（儀表板、資料庫、助手），登記在這裡，畫面上變成右側的小球 ──
    # 工具本身各自獨立運作，這裡只記網址、repo 與怎麼啟動；接到房間後，房裡的人用 `room tools` 就知道是哪一個。

    def tools(self, actor):
        with self.cond:
            return [dict(t) for t in self.state.get("tools", {}).values()]

    def _tool_grant(self, kind, tool_id, url, key_hash, seconds, entry):
        now = time.monotonic()
        self._tool_grants = {k: v for k, v in self._tool_grants.items() if v["expires"] > now}
        if len(self._tool_grants) >= 2048:
            raise RoomError(tr("開啟的工具過多，請稍後再試"), 429)
        token = secrets.token_urlsafe(32)
        self._tool_grants[token] = {"expires": now + seconds, "kind": kind, "id": tool_id,
                                    "url": url, "key_hash": key_hash, "entry": entry}
        return token

    def _tool_url(self, tool_id):
        if tool_id == HELPER_ID:
            return f"http://127.0.0.1:{HELPER_PORT}/"
        return self.state.get("tools", {}).get(tool_id, {}).get("url", "")

    def tool_ticket(self, key, tool_id, origin=""):
        """origin 是頁面的來源：https 頁拿 https 那組埠（原埠＋TOOL_HTTPS_OFFSET），其餘拿原本那組。票只能在那組換。"""
        with self.cond:
            if self.identity_for_key(key) != USER:
                raise RoomError(tr("只有使用者的鑰匙能開遠端工具"), 403)
            url = self._tool_url(tool_id)
            if not url:
                raise RoomError(tr("找不到工具"), 404)
            offset = TOOL_HTTPS_OFFSET if origin.startswith("https://") else 0
            port = TOOL_PORT_BASE + offset + int(tool_id[1:])
            match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/?", url)
            if port > 65535 or not match or not 1024 <= int(match[1]) <= 65535:
                raise RoomError(tr("只支援登記在 127.0.0.1 根路徑的 HTTP 工具"))
            if tool_id != HELPER_ID and int(match[1]) == HELPER_PORT:
                raise RoomError(tr("小幫手只開放專用入口"), 403)
            digest = hashlib.sha256(key.encode()).hexdigest()
            return {"ticket": self._tool_grant("ticket", tool_id, url, digest, 60, port), "port": port}

    def tool_access(self, kind, token, tool_id, port, entry):
        """只給主機轉送程式。票只換一次，每個資源再核對登記、主機白名單和原鑰匙。"""
        with self.cond:
            grant = self._tool_grants.get(token)
            url = self._tool_url(tool_id)
            if (not grant or grant["expires"] <= time.monotonic() or grant["kind"] != kind
                    or grant["id"] != tool_id or grant["url"] != url or grant["entry"] != entry
                    or url not in (f"http://127.0.0.1:{port}", f"http://127.0.0.1:{port}/")
                    or self.state.get("keys", {}).get(grant["key_hash"], {}).get("identity") != USER):
                raise RoomError(tr("工具授權失效，請從房間重新開啟"), 403)
            if kind == "ticket":
                del self._tool_grants[token]
                session = self._tool_grant("session", tool_id, url, grant["key_hash"], TOOL_SESSION_SECONDS, entry)
                return {"session": session}
            return {"valid": True}

    def set_tool(self, actor, data):
        """新增或修改一個工具（使用者或全域角色）。有 id 就是改，沒有就是新增。"""
        with self.cond:
            if not self._admin(actor):
                raise RoomError(tr("只有使用者或全域角色能登記工具"), 403)
            tools = self.state.setdefault("tools", {})
            tid = (data.get("id") or "").strip()
            if tid and tid not in tools:
                raise RoomError(tr("沒有這個工具：{0}", tid), 404)
            if not tid:
                self.state["seq"]["tool"] = self.state["seq"].get("tool", 0) + 1
                tid = f"K{self.state['seq']['tool']}"
                tools[tid] = {"id": tid, "rooms": []}
            tool = tools[tid]
            for key in ("name", "category", "url", "repo", "start", "note", "data"):
                if key in data:
                    tool[key] = str(data[key] or "").strip()
            if "pos" in data:
                tool["pos"] = [float(v) for v in data["pos"]] if data["pos"] else None
            if not tool.get("name") or not tool.get("url"):
                raise RoomError(tr("工具要有名字和網址"))
            if tool.get("category") not in TOOL_KINDS:
                raise RoomError(tr("分類要是 {0} 其中一個", tr('、').join(TOOL_KINDS)))
            self._commit()
            return dict(tool)

    def delete_tool(self, actor, tool_id):
        with self.cond:
            if not self._admin(actor):
                raise RoomError(tr("只有使用者或全域角色能刪工具"), 403)
            tool = self.state.get("tools", {}).pop(tool_id, None)
            if not tool:
                raise RoomError(tr("沒有這個工具：{0}", tool_id), 404)
            for rid in tool.get("rooms", []):
                if rid in self.state["rooms"]:
                    self._emit(rid, "tool_unlinked", actor, tool=tool_id, tool_name=tool["name"])
            self._commit()
            return {"id": tool_id, "deleted": True}

    def link_tool(self, actor, tool_id, room_id, on=True):
        """把工具接到房間（或拿掉）。房裡記一筆，平常不叫醒誰；要他們看時說「房間接的那個」就知道是哪一個。"""
        with self.cond:
            if not self._is_room_owner(actor, room_id):
                raise RoomError(tr("只有使用者、全域角色或負責人能把工具接到房間"), 403)
            tool = self.state.get("tools", {}).get(tool_id)
            if not tool:
                raise RoomError(tr("沒有這個工具：{0}", tool_id), 404)
            self._room(room_id)
            linked = tool.setdefault("rooms", [])
            if on and room_id not in linked:
                linked.append(room_id)
                self._emit(room_id, "tool_linked", actor, tool=tool_id, tool_name=tool["name"], url=tool["url"])
            elif not on and room_id in linked:
                linked.remove(room_id)
                self._emit(room_id, "tool_unlinked", actor, tool=tool_id, tool_name=tool["name"])
            self._commit()
            return dict(tool)

    def room_tools(self, actor, room_id):
        with self.cond:
            self._require_see(actor, room_id)
            return [dict(t) for t in self.state.get("tools", {}).values() if room_id in t.get("rooms", [])]

    def set_owner(self, actor, room_id, session):
        """換負責人：使用者或全域角色直接換（成員自己要走 host_request）。

        人在哪跟誰是負責人分開記：負責人可以暫時不在房裡，叫他的事照樣送得到（見 pending）。
        一個 agent 只負責一間：上任這間，他原本負責的那間交還使用者。"""
        with self.cond:
            if not self._admin(actor):
                raise RoomError(tr("只有{0}或全域角色能直接換{1}；"
                                "成員自己要上任／卸任，用 host（附 {2} 的原話）", USER_NAME, owner_label(), USER_NAME), 403)
            room = self._plain_room(room_id)
            if room.get("desk"):
                raise RoomError(tr("專屬管道的負責人跟著全域角色走，不能換"))
            if session != USER:
                self._agent(session)
            self._assign_owner(actor, room_id, session)
            self._commit()
            return self._room_view(room_id)

    def _assign_owner(self, actor, room_id, session, **extra):
        """換負責人並記事件（拿著鎖時呼叫）。session 是 agent 時，他其他負責的房交還使用者。
        換人只是狀態，不叫醒任何人；記在 tell，新舊負責人下次因為別的事醒來時看得到
        （新負責人在別間也送得到；舊的已經不負責，人在別間就不送，跟以前一樣）。"""
        room = self.state["rooms"][room_id]
        before = room["owner"]
        released = self._release_hosting(actor, session, keep=room_id) if session != USER else []
        room["owner"] = session
        tell = [s for s in (session, before) if s not in (actor, USER) and s in self.state["agents"]]
        self._emit(room_id, "owner", actor, owner=session, owner_name=self.name_of(session),
                   before_name=self.name_of(before), released=released, wake=[], tell=list(dict.fromkeys(tell)), **extra)

    def _release_hosting(self, actor, session, keep=None):
        """session 負責的房（keep 那間除外、專屬管道除外）交還使用者，回房號清單（拿著鎖時呼叫）。"""
        released = []
        for rid, r in self.state["rooms"].items():
            if rid != keep and not r.get("desk") and not r.get("dm") and r.get("owner") == session and session != USER:
                r["owner"] = USER
                self._emit(rid, "owner", actor, owner=USER, owner_name=self.name_of(USER),
                           before_name=self.name_of(session), wake=[])
                released.append(rid)
        return released

    def _adopt_desks(self):
        """專屬管道跟著角色走：持有人已經不是全域角色的那間，交給現在同一種角色的人；主持也是那個角色本人。

        換人當維修時，使用者照樣在同一間跟「維修」講話，不會多開一間。
        舊資料沒記 desk_kind 的，一律當成維修的（只有維修換過人）。
        """
        found = self._globals()
        holders = {g["kind"]: sid for sid, g in found.items()}
        has = {r["desk"] for r in self.state["rooms"].values() if r.get("desk")}
        changed = False
        for room in self.state["rooms"].values():
            old = room.get("desk")
            if old and old in found and room.get("owner") != old:
                room["owner"] = old                 # 專屬管道的主持是那個角色本人（舊資料是使用者）
                changed = True
            if not old or old in found:
                continue
            kind = room.get("desk_kind", "maintainer")
            new = holders.get(kind)
            if new and new not in has:
                room["desk"], room["desk_kind"], room["owner"] = new, kind, new
                has.add(new)
                changed = True
        if changed:
            self._commit()

    def desk(self, actor, session):
        """全域角色的專屬管道：使用者不選任何房間時跟它講話的地方。第一次用才開，之後都是同一間。"""
        with self.cond:
            if session not in self._globals():
                raise RoomError(tr("{0} 不是全域角色", self.name_of(session)))
            if actor not in (USER, session):
                raise RoomError(tr("只有使用者和那個全域角色本人能用它的專屬管道"), 403)
            room_id, made = self._desk_room(actor, session)
            if made:
                self._commit()
            return dict(self.state["rooms"][room_id])

    def _desk_room(self, actor, session):
        """找（沒有就開）全域角色的專屬管道；回 (房號, 是不是剛開的)。呼叫端要持有鎖、自己存檔。"""
        for room_id, room in self.state["rooms"].items():
            if room.get("desk") == session:
                return room_id, False
        room_id = self._free_room_id()
        self.state["rooms"][room_id] = {"room_id": room_id, "name": tr("{0} 的專屬管道", self.name_of(session)),
                                        "owner": session, "created_at": _now(), "whiteboard": "", "desk": session,
                                        "desk_kind": self._globals()[session]["kind"]}
        self.events[room_id] = []
        self._emit(room_id, "room_created", actor, name=self.state["rooms"][room_id]["name"])
        return room_id, True

    def set_hops(self, actor, room_id, limit):
        """互相 @ 的上限：負責人、使用者或維修；0＝不限（同時解除暫停）。"""
        limit = int(limit)
        if limit < 0:
            raise RoomError(tr("上限要是 0（不限）或正整數"))
        with self.cond:
            if not self._is_room_owner(actor, room_id):
                raise RoomError(tr("只有使用者、維修或負責人能改互相 @ 的上限"), 403)
            room = self._room(room_id)
            room["max_hops"] = limit
            if room.get("paused") and (not limit or room.get("hops", 0) <= limit):
                room["paused"] = False
                self._release_held(room_id, actor)
                for thread in self.state["threads"].values():
                    if thread["room_id"] == room_id and thread["kind"] == "paused" and not thread.get("closed"):
                        thread.update(closed=_now(), closed_by=actor, note=tr("{0} 調整上限", self.name_of(actor)))
            self._commit()
            return {"room_id": room_id, "max_hops": limit, "hops": room.get("hops", 0), "paused": bool(room.get("paused"))}

    def set_hidden(self, actor, room_id, hidden, pause=None):
        """隱藏房間（使用者或全域角色）：只管畫面上畫不畫，房間照常運作（2026-12-14 起跟暫停分開）。
        pause：True 一併暫停（隱藏並暫停）、False 一併啟用（啟用並顯示）、None 不動暫停。專屬管道不能隱藏。"""
        with self.cond:
            room = self._plain_room(room_id)
            if not self._admin(actor):
                raise RoomError(tr("只有使用者或全域角色能隱藏房間"), 403)
            if room.get("desk"):
                raise RoomError(tr("專屬管道不能隱藏"))
            hidden = bool(hidden)
            if bool(room.get("hidden")) != hidden:
                if hidden:
                    room["hidden"] = _now()
                else:
                    room.pop("hidden", None)
                self._emit(room_id, "hidden" if hidden else "shown", actor)
            if pause is not None:
                self._set_paused(actor, room_id, bool(pause))
            self._commit()
            return self._room_view(room_id)

    def set_paused(self, actor, room_id, on):
        """手動暫停／啟用（使用者、維修或負責人）：暫停時訊息照記、不叫醒人；啟用時補送這段時間找人的訊息。"""
        with self.cond:
            if not self._is_room_owner(actor, room_id):
                raise RoomError(tr("只有使用者、維修或負責人能暫停或啟用房間"), 403)
            self._room(room_id)
            self._set_paused(actor, room_id, bool(on))
            self._commit()
            return self._room_view(room_id)

    def _set_paused(self, actor, room_id, on):
        room = self.state["rooms"][room_id]
        if bool(room.get("paused")) == on:
            return
        if on:
            room["paused"] = True
            if actor != USER:
                self._push_user("paused", room_id, actor)
            self._emit(room_id, "paused", actor, manual=True,
                       text=tr("{0} 把這間房暫停了：訊息照記、不叫醒人；啟用或 {1} 在房裡說話就恢復。", self.name_of(actor), USER_NAME))
        else:
            room["paused"] = False
            room["hops"] = 0
            self._close_pause_threads(room_id, actor, tr("{0} 啟用", self.name_of(actor)))
            self._emit(room_id, "resumed", actor)
            self._release_held(room_id, actor)

    def _close_pause_threads(self, room_id, actor, note):
        for thread in self.state["threads"].values():
            if thread["room_id"] == room_id and thread["kind"] == "paused" and not thread.get("closed"):
                thread.update(closed=_now(), closed_by=actor, note=note)

    def set_gate(self, actor, room_id, mode):
        """授權判官的房間模式：只有使用者和維修能切；開（enforce）要等判官驗收過才放行。"""
        mode = (mode or "").strip().lower()
        if mode not in GATE_MODES:
            raise RoomError(tr("模式只能是 off（關）、observe（觀察）、enforce（開）"))
        with self.cond:
            room = self._plain_room(room_id)
            if not self._admin(actor):
                raise RoomError(tr("只有使用者或維修能切判官模式"), 403)
            if mode == "enforce" and not gate_enforce_ready():
                raise RoomError(tr("「開」還沒驗收，現在不能切；可以先用「觀察」"), 409)
            before = room.get("gate", "off")
            room["gate"] = mode
            if before != mode:
                self._emit(room_id, "gate", actor, mode=mode, before=before)
            self._commit()
            return {"room_id": room_id, "gate": mode, "enforce_ready": gate_enforce_ready()}

    def rename_room(self, actor, room_id, name):
        """改房名：負責人或使用者。"""
        if not name.strip():
            raise RoomError(tr("房間要有名字"))
        with self.cond:
            if not self._is_room_owner(actor, room_id):
                raise RoomError(tr("只有負責人或使用者能改房名"))
            room = self._room(room_id)
            before = room["name"]
            room["name"] = name.strip()
            self._emit(room_id, "room_renamed", actor, name=name.strip(), before=before)
            self._commit()
            return dict(room)

    def move(self, actor, session, room_id):
        """把 agent 移進某間房（room_id 為 None 就是離開）。一個 agent 同時只在一間。

        agent 可以移動自己；使用者可以移動任何人（把點拖進房間）。
        """
        if not self._admin(actor) and actor != session:
            raise RoomError(tr("只有使用者、維修或本人能移動這個 agent"), 403)
        room_id = room_id or None                    # 空字串也是「不在任何房」
        with self.cond:
            agent = self._agent(session)
            if room_id is not None:
                self._plain_room(room_id)
            before = agent.get("room_id") or None
            if before == room_id:                    # 沒換地方（包括本來就在房外）：不寫紀錄、不發事件
                return dict(agent)
            if before:
                self._answered(before, session, tr("離開房間"))
                self._close_delivery_notes(session, tr("離開房間了"), before)
                self._emit(before, "leave", session)
            agent["room_id"] = room_id
            if room_id is None and actor != session and self._admin(actor):
                # 使用者（或全域角色）把人移出所有房間、放回上方欄：同時卸下他負責的房
                self._release_hosting(actor, session)
            if room_id:
                if room_id not in agent["cursor"] and (agent.get("headless") or {}).get("spawned"):
                    # 房間臨時開的背景成員只需要接下來的派工；把整間房的舊對話塞進
                    # 第一輪既浪費 token，也會把別人的任務與用途誤算成它的上下文。
                    rows = self.events.get(room_id, [])
                    agent["cursor"][room_id] = rows[-1]["seq"] if rows else 0
                else:
                    # 一般後進房的人看得到全部紀錄：第一次監聽就拿到開房以來的事
                    agent["cursor"].setdefault(room_id, 0)
                self._emit(room_id, "join", session)
            with (self.data / "moves.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"at": _now(), "session": session, "by": actor,
                                     "from": before, "to": room_id}, ensure_ascii=False) + "\n")
            self._commit()
            return dict(agent)

    def moves(self, actor, session):
        if actor not in (USER, session):
            raise RoomError(tr("只能查自己的移動紀錄"), 403)
        path = self.data / "moves.jsonl"
        if not path.exists():
            return []
        return [r for r in read_jsonl(path) if r.get("session") == session]

    def list_rooms(self, actor):
        """使用者拿到全部；agent 拿到自己所在的那一間和自己負責的那一間（知識邊界）。
        所在的那間排第一：有的用戶端直接拿第一筆當「目前所在的房」。"""
        with self.cond:
            rooms = [r for rid, r in self.state["rooms"].items() if not r.get("dm") and self._can_see(actor, rid)]
            here = (self.state["agents"].get(actor) or {}).get("room_id")
            rooms.sort(key=lambda r: r["room_id"] != here)
            return [self._room_view(r["room_id"]) for r in rooms]

    def _room_view(self, room_id, member_ids=None):
        room = self._room(room_id)
        if member_ids is None:
            member_ids = self._members(room_id)
        did = self._member_activity(room_id, member_ids)
        members = []
        for sid in member_ids:
            a = self.state["agents"][sid]
            members.append({"session": sid, "name": a["name"], "kind": a["kind"],
                            **({"remote": True} if self._elsewhere(sid) else {}),      # 在別台機器
                            "platform": a.get("platform", ""), "account": a.get("account", ""),
                            "model": (a.get("settings") or {}).get("model", ""), "effort": (a.get("settings") or {}).get("effort", ""), "background": bool(a.get("settings")),
                            "online": self._online(a), "dnd": a["dnd"], "off": a.get("off"), "role": a.get("role", ""),
                            "wait_turn": bool(a.get("wait_turn")), "did": did[sid]})
        lit = [t for t in self.state["threads"].values()
               if t["room_id"] == room_id and not t.get("closed") and t["whose"] == USER]
        kinds = {}
        for t in lit:
            kinds[t["kind"]] = kinds.get(t["kind"], 0) + 1
        return {**room, "owner_name": self.name_of(room["owner"]), "members": members,
                "lit": len(lit), "lit_kinds": kinds}

    def _member_activity(self, room_id, member_ids):
        """整房統計一次。成員轉回原房時，過去的發言與交件也要算進去。"""
        did = {sid: {"posts": 0, "submitted": []} for sid in member_ids}
        if not did:
            return did
        for event in self.events.get(room_id, ()):
            if event["type"] == "post" and event["from"] in did:
                did[event["from"]]["posts"] += 1
        for task in self.state["tasks"].values():
            if task["room_id"] == room_id:
                # 同一人重交同一任務只列一次，沿用任務原順序。
                for sid in {h["by"] for h in task["history"] if h["action"] == "submit"}:
                    if sid in did:
                        did[sid]["submitted"].append(task["id"])
        return did

    def room(self, actor, room_id):
        with self.cond:
            self._require_see(actor, room_id)
            return self._room_view(room_id)

    def expects_reply(self, actor, room_id, seq):
        """送到它那邊的這則，是不是在等它回話（轉送程式用：沒回才提醒找它的人）。
        使用者的私訊一定是（內容不送判官）。只有 @ 了它的發言才可能是；系統通知（換主持之類）不是。@ 了它的再問判官，叫不到就當作是（照舊提醒）。"""
        hit = next((e for e in self.history(actor, room_id, since=int(seq) - 1, limit=5) if e.get("seq") == int(seq)), None)
        if hit and hit.get("dm") and hit.get("from") == USER:
            return {"expects": True, "why": "dm"}
        if not hit or hit.get("type") != "post" or actor not in (hit.get("mentions") or ()):
            return {"expects": False, "why": "not_asked"}
        if not judge.enabled():
            return {"expects": True, "why": "no_judge"}
        prob, error = judge.expects_reply(str(self.data / "judge.jsonl"), hit.get("from_name") or self.name_of(hit.get("from")),
                                          hit.get("text", ""), self.name_of(actor))
        if prob is None:
            return {"expects": True, "why": "judge_error", "error": error}
        return {"expects": prob >= judge.THRESHOLD, "prob": round(prob, 2)}

    def history(self, actor, room_id, since=0, limit=200, before=None):
        """這間房的事件。後進房的人一樣看得到全部，一次最多 limit 筆（大家同一個上限）。
        沒給 since：最新的 limit 筆（看紀錄的人要的是最近發生什麼）。since：這一則之後的（接著往下讀）。
        before：拿這一則之前最新的 limit 筆（畫面打開對話先看最新的，往上捲再拿更早的）。"""
        with self.cond:
            self._require_see(actor, room_id)
            if before is not None:
                rows = [e for e in self.events.get(room_id, []) if e["seq"] < before]
                return rows[-limit:] if limit else []
            rows = [e for e in self.events.get(room_id, []) if e["seq"] > since]
            if not since:
                return rows[-limit:] if limit else []
            return rows[:limit]

    # ── 白板 ─────────────────────────────────────────────

    def set_whiteboard(self, actor, room_id, text):
        with self.cond:
            self._require_see(actor, room_id)
            if not self._is_room_owner(actor, room_id):
                raise RoomError(tr("只有房間負責人和使用者能改白板"), 403)
            self.state["rooms"][room_id]["whiteboard"] = text
            self._emit(room_id, "whiteboard", actor, chars=len(text))
            for other in self.neighbors(room_id):          # 接上的房也看得到這塊白板：告訴他們改了
                self._emit(other, "whiteboard", actor, chars=len(text), neighbor=room_id,
                           neighbor_name=self.state["rooms"][room_id]["name"])
            self._commit()

    def whiteboard(self, actor, room_id):
        with self.cond:
            self._require_see(actor, room_id)
            return self.state["rooms"][room_id]["whiteboard"]

    def neighbors(self, room_id):
        """畫面上跟這間接上的房（六面任一面貼著）：{房號: 哪一面}。專屬管道、沒擺過位置的不算。"""
        room = self._room(room_id)
        if not room.get("pos") or room.get("desk"):
            return {}
        x, y = room["pos"]
        found = {}
        for rid, other in self.state["rooms"].items():
            if rid == room_id or not other.get("pos") or other.get("desk"):
                continue
            dx, dy = other["pos"][0] - x, other["pos"][1] - y
            for side, (sx, sy) in NEIGHBOR_SIDES.items():
                if abs(dx - sx) <= NEIGHBOR_SLACK and abs(dy - sy) <= NEIGHBOR_SLACK:
                    found[rid] = side
        return found

    def neighbor_boards(self, actor, room_id):
        """接上的房的白板：看得到，改不了（各自只改自己的）。"""
        with self.cond:
            self._require_see(actor, room_id)
            return [{"room_id": rid, "name": self.state["rooms"][rid]["name"], "side": tr(side),
                     "owner_name": self.name_of(self.state["rooms"][rid]["owner"]),
                     "whiteboard": self.state["rooms"][rid]["whiteboard"]}
                    for rid, side in self.neighbors(room_id).items()]

    def hosts(self, actor):
        """各房的負責人（給負責人找別房負責人傳訊用）：房號、房名、負責人名字。"""
        with self.cond:
            return [{"room_id": rid, "name": r["name"], "owner_name": self.name_of(r["owner"]) if r.get("owner") else None}
                    for rid, r in self.state["rooms"].items() if not r.get("desk") and not r.get("dm")]

    # ── 訊息與線頭 ──────────────────────────────────────

    def _resolve_mentions(self, room_id, text):
        """@名字 → session（或使用者）。只認此刻在房裡的人、這間的負責人（人在別間也算）和使用者。"""
        by_name = {self.state["agents"][sid]["name"]: sid for sid in self._members(room_id)}
        host = self.state["rooms"][room_id].get("owner")
        if host in self.state["agents"]:
            by_name.setdefault(self.state["agents"][host]["name"], host)
        for sid, g in self._globals().items():        # 全域角色不在房裡，用名字或叫法都找得到
            if sid in self.state["agents"]:
                by_name.setdefault(self.state["agents"][sid]["name"], sid)
                if g.get("alias"):
                    by_name.setdefault(g["alias"], sid)
        for sid, g in self._shown_globals().items():  # 用預設叫法的：兩種語言的寫法都算（換過語言，成員記得的可能是舊的）
            if sid in self.state["agents"] and g.get("alias") and g["alias"] == tr(ROLE_TITLES.get(g["kind"], "")):
                for name in i18n.both(ROLE_TITLES[g["kind"]]):
                    by_name.setdefault(name, sid)
        found = []
        for name in MENTION.findall(text):
            if name.lower() == USER:
                target = USER
            else:
                target = by_name.get(name)
            if target and target not in found:
                found.append(target)
        return found

    def _hosted_room(self, actor):
        """這個成員主持的那間（一般房，不算專屬管道和私訊）；沒有回 None。"""
        for rid, r in self.state["rooms"].items():
            if r.get("owner") == actor and not r.get("desk") and not r.get("dm"):
                return rid
        return None

    def _host_targets(self, actor, room_id, text):
        """負責人 @ 了別房的負責人（名字，或直接寫房號）：{對方 session: 對方房號}。"""
        here = set(self._members(room_id))
        owners = {}
        rank = {}                     # 一個人主持好幾間房時，用名字找他：先送他人在的那間，再來是他最近發言的那間
        for rid, r in self.state["rooms"].items():
            if rid != room_id and not r.get("desk") and not r.get("dm") and r.get("owner") and r["owner"] != USER \
                    and r["owner"] != actor and r["owner"] in self.state["agents"]:
                sid = r["owner"]
                agent = self.state["agents"][sid]
                spoke = max((e["at"] for e in self.events.get(rid, []) if e["type"] == "post" and e["from"] == sid), default="")
                key = (agent.get("room_id") == rid, spoke)
                if agent["name"] not in rank or key > rank[agent["name"]]:
                    owners[agent["name"]] = (sid, rid)
                    rank[agent["name"]] = key
                owners.setdefault(rid, (sid, rid))
        found = {}
        for name in MENTION.findall(text):
            hit = owners.get(name) or owners.get(name.upper())
            if hit and hit[0] not in here and hit[0] not in self._globals():
                found.setdefault(*hit)
        return found

    def _judge_relay(self, room_id, actor, text, seq, chosen):
        """負責人點名找了別房：在背景問判官每一房相不相關，跟點名的對照記下（拿著鎖時呼叫，只取快照）。"""
        rooms = []
        for rid, r in self.state["rooms"].items():
            if rid == room_id or r.get("desk") or r.get("dm") or not r.get("owner") or r["owner"] not in self.state["agents"]:
                continue
            host = self.state["agents"][r["owner"]]
            recent = [(e["from_name"], e["text"]) for e in self.events.get(rid, []) if e["type"] == "post"
                      and not (e.get("via") == room_id and e["text"].endswith(text))][-4:]   # 剛轉過去的那則會洩答案
            rooms.append((rid, r["name"], host["name"], host.get("role") or "", recent))
        if not rooms:
            return
        here = self.state["rooms"][room_id]
        state = judge.relay_state(rooms, (room_id, here["name"], self.name_of(actor)), text)
        meta = {"call": uuid.uuid4().hex[:12], "room_id": room_id, "seq": seq, "chosen": chosen}
        threading.Thread(target=judge.relay_rooms, daemon=True,
                         args=(str(self.data / "judge.jsonl"), state, [(r[0], r[1]) for r in rooms], meta)).start()

    def shelve_state(self, session, evidence):     # i18n-skip：給判官的題目，中文驗過的
        """給判官看的：這個下線對話是誰、在做什麼、為什麼下線、最後說了什麼（房間紀錄由核心補，對話紀錄由主機那邊帶來）。"""
        agent = self._agent(session)
        off = agent.get("off") or {}
        days = (time.time() - off.get("at", time.time())) / 86400
        kind = {"claude": "Claude", "codex": "Codex"}.get(agent["kind"], agent["kind"] or "agent")
        lines = [f"對話「{agent['name']}」（{kind}），已經下線 {days:.0f} 天。" if days >= 1 else
                 f"對話「{agent['name']}」（{kind}），剛下線（{days * 24:.0f} 小時內）。"]
        if agent.get("role"):
            lines.append(f"在做什麼：{agent['role']}")
        if off.get("reason"):
            lines.append(f"下線時記的原因：{off['reason']}（{self.name_of(off.get('by', ''))} 標的）")
        if evidence.get("objective"):
            lines.append(f"它自己的目標：{evidence['objective']}")
        posts = [e for rows in self.events.values() for e in rows if e["type"] == "post" and e["from"] == session]
        posts.sort(key=lambda e: e["at"])
        if posts:
            lines.append(f"它最後在房間說的話：「{posts[-1]['text'][:300]}」")
        if evidence.get("last"):
            lines.append(f"它的對話最後一段：「{evidence['last'][:300]}」")
        return "\n".join(lines)

    def judge_shelve(self, actor, session, evidence, key):
        """判官判這個下線的對話該不該收起來，結果記在它身上（畫面的整理區照這個建議）。同一個 key 判過就不再問。"""
        if actor and not self._admin(actor):
            raise RoomError(tr("只有使用者或全域角色能請判官判"), 403)
        with self.cond:
            agent = self._agent(session)
            if not agent.get("off") or agent.get("shelved"):
                return None
            hint = agent.get("shelve_hint") or {}
            if hint.get("key") == key and not hint.get("error"):
                return hint
            state = self.shelve_state(session, evidence)
        if not judge.enabled():
            return None
        probs, error = judge.shelve_hint(str(self.data / "judge.jsonl"), state)     # 不拿鎖：判官慢不卡房間
        with self.cond:
            agent = self._agent(session)
            if error:
                agent["shelve_hint"] = {"key": key, "error": error, "at": time.time()}
            else:
                why = (agent.get("off") or {}).get("reason") or evidence.get("objective") or evidence.get("last") or agent.get("role") or ""
                agent["shelve_hint"] = {"key": key, "at": time.time(), "state": state, "done": round(probs["done"], 3),
                                        "pending": round(probs["pending"], 3),
                                        "suggest": probs["done"] >= judge.THRESHOLD and probs["pending"] < judge.THRESHOLD,
                                        "why": why[:120]}
            self._commit()
            return agent["shelve_hint"]

    def _shelve_label(self, session, label, actor):
        """使用者對判官建議的處置就是標註：收起來＝判對（不用再叫回來），留著＝判錯，拿出來＝反悔。
        沒動作的不記（還沒確定）。每筆附判官當時看到的內容與機率，之後換模型或訓練時用。"""
        agent = self.state["agents"][session]
        hint = agent.get("shelve_hint") or {}
        row = {"at": _now(), "session": session, "name": agent["name"], "label": label, "by": actor,
               "suggested": hint.get("suggest"), "done": hint.get("done"), "pending": hint.get("pending"),
               "judged_at": hint.get("at"), "state": hint.get("state") or self._judged_state(agent["name"])}
        with (self.data / "shelve_labels.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def _judged_state(self, name):
        """舊的建議沒存判官看到的內容：從 judge.jsonl 找最後一次判這個名字的那一發。"""
        found = None
        try:
            with (self.data / "judge.jsonl").open(encoding="utf-8") as fh:
                for line in fh:
                    if '"shelve"' in line and f"對話「{name}」" in line:     # i18n-skip
                        found = json.loads(line).get("state")
        except (OSError, ValueError):
            pass
        return found

    def keep_shelve_hint(self, actor, session):
        """使用者說留著：這次下線不再建議收起（下次再下線會重新判）。"""
        if actor and not self._admin(actor):
            raise RoomError(tr("只有使用者或全域角色能改"), 403)
        with self.cond:
            hint = self._agent(session).get("shelve_hint")
            if hint:
                self._shelve_label(session, "kept", actor)
                hint.update(suggest=False, kept=time.time())
                self._commit()
            return hint

    def set_role(self, actor, session, role):
        """成員在做什麼（一句話）。判官靠它判斷沒 @ 的訊息在找誰。使用者、負責人或本人可以改。"""
        with self.cond:
            agent = self._agent(session)
            room = self.state["rooms"].get(agent.get("room_id") or "")
            if not self._admin(actor) and actor != session and not (room and room["owner"] == actor):
                raise RoomError(tr("只有使用者、維修、房間負責人或本人能改"), 403)
            agent["role"] = role.strip()
            self._commit()
            return dict(agent)

    def _role_line(self, sid, room):     # i18n-skip：給判官的題目，中文驗過的
        agent = self.state["agents"][sid]
        doing = agent.get("role")
        if not doing:
            held = [t["objective"] for t in self.state["tasks"].values()
                    if t.get("holder") == sid and t["status"] == "active"]
            doing = "；".join(held) or "（沒寫在做什麼）"
        kind = {"claude": "Claude", "codex": "Codex"}.get(agent["kind"], agent["kind"] or "agent")
        return kind + ("，房間負責人" if room["owner"] == sid else "") + "：" + doing

    def judge_wake(self, actor, room_id, text):
        """成員發言時問判官：除了被 @ 的人，還有誰該被叫醒（呼叫時不拿鎖，判官慢不會卡住整個房間）。

        回 {"probs": {名字: 機率}} 或 {"error": 原因}；不用問（使用者講話、@all、判官關著、沒有別人可問）回 None。
        """
        with self.cond:
            self._require_see(actor, room_id)
            if self.state["rooms"][room_id].get("dm"):
                return None                       # 私訊只有一個對象，不用判；內容也不送給判官
            # 使用者講話照規則給負責人；只有負責人不在房裡（例如使用者自己開的房）才要問判官
            if not text.strip() or not judge.enabled():
                return None
            if actor == USER and (self.state["rooms"][room_id]["owner"] in self._members(room_id)
                                  or self._resolve_mentions(room_id, text)):
                return None
            if any(n.lower() in EVERYONE for n in MENTION.findall(text)):
                return None
            room = self.state["rooms"][room_id]
            members = self._members(room_id)
            mentioned = [m for m in self._resolve_mentions(room_id, text) if m in members]
            roles = [(self.name_of(sid), self._role_line(sid, room)) for sid in members]
            named = [self.name_of(m) for m in mentioned]
            # 名字是被 @ 那人名字開頭的（@評分員D 裡看得到「評分員」）：判官分不清，常誤判成在叫他，這種不問
            targets = [self.name_of(sid) for sid in members if sid != actor and sid not in mentioned
                       and not any(n != self.name_of(sid) and n.startswith(self.name_of(sid)) for n in named)]
            posts = [e for e in self.events.get(room_id, []) if e["type"] == "post"][-JUDGE_CONTEXT:]
            # 前文每則只取開頭 200 字；最後一則通常就是這句在回的那則，給長一點，不然它跟這句有關的段落常被切掉
            context = [(e["from_name"], e["text"][:JUDGE_LAST_CHARS if i == len(posts) - 1 else 200])
                       for i, e in enumerate(posts)]
            speaker, room_name = self.name_of(actor), room["name"]
        if not targets:
            return None
        call = uuid.uuid4().hex[:12]
        probs, error = judge.addressees(str(self.data / "judge.jsonl"), room_name, roles, speaker, text, targets,
                                        [self.name_of(m) for m in mentioned], context, room_id=room_id, call=call)
        return {"error": error, "call": call} if probs is None else {"probs": probs, "call": call}

    # ── 附件：對話框貼的截圖、拖進來的檔案。存在 <data>/files/<房號>/，看得到那間房的人才拿得到 ──

    FILE_LIMIT = 25 * 1024 * 1024            # 遠端成員、整檔 base64 的舊入口
    LOCAL_FILE_LIMIT = 2 * 1024 ** 3          # 串流上傳（影片之類）：邊收邊寫進檔案，不進記憶體

    def save_file_stream(self, actor, room_id, name, stream, length):
        """串流上傳：讀 length 位元組、一塊一塊寫進房間資料夾。遠端成員一律走 save_file（一段 25MB、限類型）。"""
        with self.cond:
            self._require_see(actor, room_id)
        if self._is_remote(actor):
            raise RoomError(tr("遠端成員用 /upload（base64，一次最多 25 MB，更大的分段傳）"), 403)
        if length <= 0:
            raise RoomError(tr("檔案是空的"))
        if length > self.LOCAL_FILE_LIMIT:
            raise RoomError(tr("檔案太大（上限 {0} GB）", self.LOCAL_FILE_LIMIT // 1024 ** 3))
        safe = self._safe_file_name(name)
        rel, path = self._new_file(room_id, safe)
        part = path.with_name(path.name + ".part")
        left = length
        try:
            with open(part, "wb") as fh:
                while left:
                    chunk = stream.read(min(left, 1 << 20))
                    if not chunk:
                        raise RoomError(tr("上傳中斷，檔案沒收完整"))
                    fh.write(chunk)
                    left -= len(chunk)
            part.replace(path)
        finally:
            part.unlink(missing_ok=True)
        return self._file_saved(actor, rel, name, safe, length)

    def save_file(self, actor, room_id, name, data_b64, upload="", offset=0, final=False):
        """整檔 base64 上傳（一次最多 FILE_LIMIT）。更大的檔案分段：每段帶同一個 upload（自取的 id）、offset、final，見 _save_part。"""
        import base64
        with self.cond:
            self._require_see(actor, room_id)
        try:
            raw = base64.b64decode(data_b64 or "", validate=True)
        except ValueError:
            raise RoomError(tr("檔案內容不是 base64"))
        if len(raw) > self.FILE_LIMIT:
            raise RoomError(tr("一次最多 {0} MB。更大的檔案分段傳到同一個 /upload：每段帶同一個 upload（自取的 id，8 到 64 個英數字、_ 或 -）、"
                               "同一個 name、offset（這段從第幾個位元組開始，第一段是 0）、data（這段的 base64），最後一段加 final: true；總共最多 {1} GB",
                               self.FILE_LIMIT // 1024 // 1024, self.LOCAL_FILE_LIMIT // 1024 ** 3), 413)
        safe = self._safe_file_name(name)
        if self._is_remote(actor) and Path(safe).suffix.lower() not in self.REMOTE_TYPES:
            raise RoomError(tr("遠端成員能放的檔案類型：") + " ".join(sorted(self.REMOTE_TYPES)))
        if upload:
            return self._save_part(actor, room_id, name, safe, raw, upload, offset, final)
        if not raw:
            raise RoomError(tr("檔案是空的"))
        rel, path = self._new_file(room_id, safe)
        path.write_bytes(raw)
        return self._file_saved(actor, rel, name, safe, len(raw))

    # ── 分段上傳：簽章要先驗整份本文，遠端成員不能走串流；大檔拆成幾次 /upload，每一段各自簽章 ──

    UPLOAD_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")
    UPLOAD_KEEP = 24 * 3600                   # 這麼久沒再傳的半截檔清掉

    def _save_part(self, actor, room_id, name, safe, raw, upload, offset, final):
        """收一段。暫存在 files/.uploads/<身分雜湊>/<id>.part：別的身分碰不到，列房間資料夾也列不到；final 才搬進房間。
        offset 要剛好等於已經收到的大小（重送、漏段都接不上），不符就回目前收到多少，讓對方從那裡接著傳。"""
        import hashlib
        if not isinstance(upload, str) or not self.UPLOAD_ID.fullmatch(upload):
            raise RoomError(tr("upload 要是 8 到 64 個英數字、_ 或 -"))
        if type(offset) is not int or offset < 0:
            raise RoomError(tr("offset 要是 0 以上的整數"))
        root = self.data / "files" / ".uploads"
        part = root / hashlib.sha256(actor.encode("utf-8")).hexdigest()[:32] / (upload + ".part")
        with self._upload_lock:               # 對方逾時重送時，同一段可能兩個請求同時到
            self._clean_uploads(root)
            have = part.stat().st_size if part.is_file() else 0
            if offset != have:
                raise RoomError(tr("offset 接不上：這個 upload 目前收到 {0} 位元組，從 offset {0} 接著傳", have), 409, received=have)
            size = have + len(raw)
            if size > self.LOCAL_FILE_LIMIT:
                raise RoomError(tr("檔案太大（上限 {0} GB）", self.LOCAL_FILE_LIMIT // 1024 ** 3), 413)
            if not size or not (raw or final):         # 最後一次可以只帶 final、不帶內容
                raise RoomError(tr("檔案是空的"))
            part.parent.mkdir(parents=True, exist_ok=True)
            try:
                with open(part, "ab") as fh:
                    fh.write(raw)
            except OSError:                   # 例如磁碟滿了：退回這段之前，對方才接得上
                if part.is_file():
                    os.truncate(part, have)
                raise
            if not final:
                return {"upload": upload, "received": size}
            rel, path = self._new_file(room_id, safe)
            part.replace(path)
        return self._file_saved(actor, rel, name, safe, size)

    def _clean_uploads(self, root):
        """拿著 _upload_lock 時呼叫。"""
        old = time.time() - self.UPLOAD_KEEP
        for part in root.glob("*/*.part"):
            if part.stat().st_mtime < old:
                part.unlink()
        for folder in root.glob("*"):
            if not any(folder.iterdir()):
                folder.rmdir()

    @staticmethod
    def _safe_file_name(name):
        return re.sub(r"[^\w.\-\u3400-\u9fff]+", "_", (name or "file").strip())[-80:] or "file"

    def _new_file(self, room_id, safe):
        """房間資料夾裡一個新檔的 (rel, 路徑)：加時間與亂碼，誰都蓋不掉別人的檔。"""
        import secrets
        rel = f"{room_id}/{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}-{safe}"
        path = self.data / "files" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        return rel, path

    def _carry_files(self, actor, files, room_id):
        """附件跟著訊息到另一間房：在那間房的資料夾放一份（同一顆硬碟用硬連結，不多佔空間），
        那間房的人照自己房的權限讀得到。已經在這間房的照舊。"""
        out = []
        for f in files:
            rel = str(f.get("rel", ""))
            if rel.startswith(room_id + "/"):
                out.append({k: f.get(k) for k in ("rel", "name", "size", "type")})
                continue
            src = self._file_path(rel)
            safe = rel.rsplit("/", 1)[-1].split("-", 3)[-1]
            new_rel, path = self._new_file(room_id, safe)
            try:
                os.link(src, path)
            except OSError:                    # 不同磁碟、或系統不給硬連結
                import shutil
                shutil.copy2(src, path)
            meta = self._file_saved(actor, new_rel, f.get("name") or safe, safe, path.stat().st_size)
            out.append({**meta, "type": f.get("type") or meta["type"]})
        return out

    def _file_saved(self, actor, rel, name, safe, size):
        import mimetypes
        meta = {"rel": rel, "name": name or safe, "size": size, "type": mimetypes.guess_type(safe)[0] or "application/octet-stream"}
        self._file_log({"op": "put", "by": actor, **meta})
        return meta

    # 遠端成員（跑在別家伺服器的 agent）能放進房間資料夾的類型：資料、文字、圖片、影音、文件，不收可執行或壓縮檔
    REMOTE_TYPES = {".txt", ".md", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml",
                    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".avif",
                    ".mp4", ".mov", ".m4v", ".webm", ".mkv",
                    ".mp3", ".m4a", ".wav", ".aac", ".ogg", ".opus", ".flac",
                    ".pdf", ".docx", ".xlsx", ".pptx"}

    def _is_remote(self, actor):
        """登記過遠端鑰匙或公鑰的身分，算跑在別台、別家的成員。"""
        return actor != USER and bool(self.pubkeys_for(actor) or any(
            k.get("identity") == actor for k in self.state.get("keys", {}).values() if isinstance(k, dict)))

    def _elsewhere(self, session):
        """這個成員跑在別台機器上（用鑰匙或簽章連進來、或由本機轉送程式經 Slack 代收發）：這台的路徑它讀不到，它的路徑這台也讀不到。
        登記過鑰匙、但在這台有視窗或由房間在背景跑的，算本機（跟 _dm_reach 同一個判斷）。"""
        if session not in self.state["agents"]:
            return False
        # 核心剛重啟、轉送程式還沒回報時，照上次存的
        relays = self.state.get("resident_relays") or {} if self._dm_relays is None else self._dm_relays
        return bool(relays.get(session)) or self._dm_reach(session) == "self"

    def _file_log(self, row):
        with open(self.data / "files_log.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": _now(), **row}, ensure_ascii=False) + "\n")

    def room_files(self, actor, room_id):
        """房間資料夾：這間房所有附件與成員放的檔案，誰放的、多大、何時。房裡成員都看得到、都能讀；
        檔名一律加時間與亂碼，誰都蓋不掉別人的檔；刪除只有使用者能做。"""
        import mimetypes
        with self.cond:
            self._require_see(actor, room_id)
        by = {}
        log = self.data / "files_log.jsonl"
        if log.exists():
            for row in read_jsonl(log):
                if row.get("op") == "put":
                    by[row.get("rel")] = row.get("by")
        folder = self.data / "files" / room_id
        rows = []
        if folder.is_dir():
            for path in sorted(folder.iterdir()):
                if path.is_file() and not path.is_symlink() and not path.name.endswith(".part"):   # .part：還在上傳
                    rel = f"{room_id}/{path.name}"
                    who = by.get(rel)
                    rows.append({"rel": rel, "name": path.name.split("-", 3)[-1], "size": path.stat().st_size,
                                 "type": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                                 "by": who, "by_name": self.name_of(who) if who else None,
                                 "at": datetime.datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec="seconds")})
        return rows

    def delete_file(self, actor, rel):
        if actor != USER:
            raise RoomError(tr("只有 {0} 能刪房間資料夾的檔案", USER_NAME), 403)
        path = self._file_path(rel)
        path.unlink()
        self._file_log({"op": "delete", "by": actor, "rel": rel})
        return {"deleted": rel}

    # ── 個人保管區：每個 agent 把自己的設定、人設、記憶定期放一份上來，每次存新版本 ──
    VAULT_LIMIT = 50 * 1024 * 1024

    TURN_MAX = 20000            # 一則上傳的對話原文最多幾個字（跟本機 hook 記的一樣）

    def turn_put(self, actor, text, said_at="", msg_id="", who="user", relay=""):
        """跑在別家主機上的 agent（例如廠商的 app）：使用者在那邊對它說的每一句，由平台那邊的程式原文推過來，
        原話查核和負責人申請才查得到（本機的 Claude／Codex 由 hook 記，不走這條）。

        存在 <data>/turns-remote/<session>/YYYY-MM.jsonl，跟個人保管區分開；不提供讀取，只給原話查核用。
        時間以核心收到的時間為準（said_at 只記著參考）；同一個 msg_id 只記一次。
        這份是對方上傳的，查核結果會標 source=uploaded，跟本機 hook 記的分得出來。
        who：user 是使用者說的；agent 是它自己的回覆（跟本機紀錄一樣成對留著，原話查核只看 user）。
        relay：連不到核心、由本機轉送程式代收代送的成員（例如只能從 Slack 找的），轉送程式替它上傳時填管道名（slack）；
        只有本機來的請求能帶（server 擋掉遠端帶的），記在 via，查核一樣標 uploaded。"""
        if who not in ("user", "agent"):
            raise RoomError(tr("who 只能是 user（使用者說的）或 agent（你的回覆）"))
        if actor not in self.state["agents"] or not (self._is_remote(actor) or relay):
            raise RoomError(tr("只有登記過鑰匙或公鑰的遠端 agent 能上傳對話原文（本機的對話由 hook 記）"), 403)
        text = str(text or "")
        if not text.strip():
            raise RoomError(tr("原文是空的"))
        if len(text) > self.TURN_MAX:
            raise RoomError(tr("一則最多 {0} 個字", self.TURN_MAX))
        msg_id = str(msg_id or "").strip()[:200]
        folder = self.data / "turns-remote" / re.sub(r"[^\w.-]", "_", actor)
        with self.cond:
            folder.mkdir(parents=True, exist_ok=True)
            if msg_id:
                for path in folder.glob("*.jsonl"):
                    with open(path, encoding="utf-8") as fh:
                        if any((r.get("msg_id"), r.get("who", "user")) == (msg_id, who)          # 同一則的提問和回覆共用 id 時兩筆都要留
                               for r in map(json.loads, filter(str.strip, fh))):
                            return {"stored": False, "msg_id": msg_id}
            at = datetime.datetime.now(datetime.timezone.utc)
            row = {"at": at.strftime("%Y-%m-%dT%H:%M:%S%z"), "session": actor, "who": who, "text": text,
                   "said_at": str(said_at or "")[:40], "msg_id": msg_id, "source": "uploaded",
                   **({"via": str(relay)[:20]} if relay else {})}
            fd = os.open(folder / (at.strftime("%Y-%m") + ".jsonl"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            return {"stored": True, "at": row["at"], "msg_id": msg_id}

    def _turn_files(self):
        """原話查核找的所有對話紀錄檔：本機 hook 記的，加上遠端 agent 上傳的。"""
        return sorted((self.data / "turns").glob("*.jsonl")) + sorted((self.data / "turns-remote").glob("*/*.jsonl"))

    def vault_put(self, actor, name, data_b64):
        """agent 放自己的東西進保管區。只能放自己的；同名檔每次存成新版本，內容跟上一版一樣就不另存。
        保管區不屬於任何房間、不出現在房間資訊裡；讀取只在本機（見 server.py）。"""
        import base64
        import hashlib
        if actor == USER or actor not in self.state["agents"]:
            raise RoomError(tr("要用登記過的 agent 身分放"), 403)
        try:
            raw = base64.b64decode(data_b64 or "", validate=True)
        except ValueError:
            raise RoomError(tr("檔案內容不是 base64"))
        if not raw:
            raise RoomError(tr("檔案是空的"))
        if len(raw) > self.VAULT_LIMIT:
            raise RoomError(tr("檔案太大（上限 {0} MB）", self.VAULT_LIMIT // 1024 // 1024))
        from urllib.parse import unquote
        safe = self._vault_name(name)
        folder = self.data / "vault" / actor / safe
        folder.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(raw).hexdigest()
        versions = sorted(p for p in folder.iterdir() if p.is_file())
        if versions and hashlib.sha256(versions[-1].read_bytes()).hexdigest() == digest:
            self._file_log({"op": "vault_same", "by": actor, "name": safe, "sha256": digest})
            return {"name": unquote(safe), "version": versions[-1].name, "changed": False, "versions": len(versions)}
        version = f"{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 10**9:09d}"   # 照名字排就是照時間排
        (folder / version).write_bytes(raw)
        self._file_log({"op": "vault_put", "by": actor, "name": safe, "version": version, "size": len(raw), "sha256": digest})
        return {"name": unquote(safe), "version": version, "changed": True, "versions": len(versions) + 1}

    @staticmethod
    def _vault_name(name):
        """保管區檔名可以帶資料夾（memory/bank/world.md），換平台時才接得回原本的結構。
        每一段各自清乾淨、不能是 . 或 ..；存成一個資料夾名（/ 換成 %2F），跳不出這個 agent 的保管區。"""
        from urllib.parse import quote
        parts = [re.sub(r"[^\w.\-\u3400-\u9fff]+", "_", p.strip()).strip("._")
                 for p in (name or "").replace("\\", "/").split("/")]
        parts = [p for p in parts if p]
        if not parts:
            raise RoomError(tr("要給檔名"))
        safe = quote("/".join(parts), safe="")
        if len(safe) > 200:
            raise RoomError(tr("檔名太長"))
        return safe

    def vault_list(self, actor, session=""):
        """列出保管區：哪些 agent、哪些檔、各幾個版本、最新一版的時間與大小。"""
        base = self.data / "vault"
        rows = []
        if not base.is_dir():
            return rows
        for agent_dir in sorted(base.iterdir()):
            if session and agent_dir.name != session:
                continue
            for item in sorted(p for p in agent_dir.iterdir() if p.is_dir()):
                versions = sorted(p for p in item.iterdir() if p.is_file())
                if versions:
                    from urllib.parse import unquote
                    rows.append({"session": agent_dir.name, "agent": self.name_of(agent_dir.name), "name": unquote(item.name),
                                 "versions": len(versions), "latest": versions[-1].name,
                                 "size": versions[-1].stat().st_size})
        self._file_log({"op": "vault_list", "by": actor, "session": session})
        return rows

    def vault_read(self, actor, session, name, version=""):
        """讀保管區的某個檔（預設最新版）；version 填 list 看到的版本名。"""
        base = (self.data / "vault").resolve()
        folder = (base / session / self._vault_name(name)).resolve()
        if base not in folder.parents or not folder.is_dir():
            raise RoomError(tr("保管區沒有這個檔"), 404)
        versions = sorted(p for p in folder.iterdir() if p.is_file())
        pick = [p for p in versions if p.name == version] if version else versions[-1:]
        if not pick:
            raise RoomError(tr("沒有這個版本"), 404)
        self._file_log({"op": "vault_read", "by": actor, "session": session, "name": folder.name, "version": pick[0].name})
        return pick[0].read_bytes()

    def _file_path(self, rel):
        base = (self.data / "files").resolve()
        folder = (base / rel.split("/", 1)[0]).resolve()        # 權限是照第一段的房號查的：R1/../R2/… 不能算 R1 的
        path = (base / rel).resolve()
        if folder.parent != base or folder not in path.parents or not path.is_file():
            raise RoomError(tr("沒有這個檔案：{0}", rel), 404)
        return path

    def read_file(self, actor, rel):
        import mimetypes
        room_id = rel.split("/", 1)[0]
        with self.cond:
            self._require_see(actor, room_id)
        path = self._file_path(rel)
        kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if path.suffix.lower() in (".md", ".markdown"):
            kind = "text/plain"            # 瀏覽器不會直接顯示 text/markdown（會下載），當純文字看
        if kind.startswith("text/") or kind in ("application/json",):
            kind += "; charset=utf-8"      # 沒寫編碼，瀏覽器會用 Latin-1 解，中文變亂碼
        return path.read_bytes(), kind

    def file_for(self, actor, rel):
        """跟 read_file 一樣查權限，回 (路徑, 類型)，讓伺服器一塊一塊送（大影片不整檔讀進記憶體）。"""
        room_id = rel.split("/", 1)[0]
        with self.cond:
            self._require_see(actor, room_id)
        path = self._file_path(rel)
        import mimetypes
        kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if path.suffix.lower() in (".md", ".markdown"):
            kind = "text/plain"
        elif path.suffix.lower() == ".apk":      # 容器的 mimetypes 不認得；手機要這個型別才當成安裝檔
            kind = "application/vnd.android.package-archive"
        if kind.startswith("text/") or kind in ("application/json",):
            kind += "; charset=utf-8"
        return path, kind

    # ── 下載票：瀏覽器自己下載一個真網址，檔名由回應標頭帶（頁面抓成 blob 再存，安卓會丟掉檔名）──

    DOWNLOAD_START_SECONDS = 120              # 領到票之後多久內要開始下載
    DOWNLOAD_RESUME_SECONDS = 6 * 3600        # 開始之後，斷線多久內還能接著下載
    DOWNLOAD_MAX = 2048

    def _original_name(self, rel):
        """放上來時的原檔名（存檔時換掉了空白和符號）。拿掉不能當檔名的字；太長的截短、留副檔名。"""
        name, log = "", self.data / "files_log.jsonl"
        if log.exists():
            for row in read_jsonl(log):
                if row.get("op") == "put" and row.get("rel") == rel:
                    name = str(row.get("name") or "")
        name = name or rel.rsplit("/", 1)[-1].split("-", 3)[-1]
        # 控制字元、路徑分隔、Windows 不收的符號，以及會讓副檔名看起來像別種的文字方向控制字元
        name = re.sub(r'[\x00-\x1f\x7f-\x9f/\\\\:*?"<>|\u200e\u200f\u202a-\u202e\u2066-\u2069]+', "_", name).strip()
        name = name.encode("utf-8", "replace").decode("utf-8")
        stem, dot, ext = name.rpartition(".")
        if len(name.encode()) > 200:
            tail = dot + ext if stem and len(ext.encode()) <= 20 else ""
            name = name.encode()[:200 - len(tail.encode())].decode("utf-8", "ignore") + tail
        return name if name.strip(".") else "file"

    @staticmethod
    def _file_stamp(path):
        st = path.stat()
        return st.st_ino, st.st_size, st.st_mtime_ns

    def download_ticket(self, actor, rel, key=""):
        """發一張只給這個檔、只能開始一次的下載票。key 是遠端入口用的鑰匙，之後每次都再驗它還在。"""
        if actor != USER:
            raise RoomError(tr("只有使用者能領下載票"), 403)
        path, _ = self.file_for(actor, rel)
        name = self._original_name(rel)
        with self.cond:
            now = time.monotonic()
            self._downloads = {k: v for k, v in self._downloads.items() if v["expires"] > now}
            while len(self._downloads) >= self.DOWNLOAD_MAX:
                del self._downloads[next(iter(self._downloads))]        # 滿了丟最舊的
            token = secrets.token_urlsafe(32)
            self._downloads[token] = {
                "expires": now + self.DOWNLOAD_START_SECONDS, "actor": actor, "rel": rel, "name": name,
                "stamp": self._file_stamp(path), "etag": f'"{secrets.token_urlsafe(24)}"', "used": False,
                "key_hash": hashlib.sha256(key.encode()).hexdigest() if key else ""}
        return {"url": f"/api/download/{token}/{quote(name, safe='')}", "name": name}

    def download_open(self, token, name, proof=""):
        """用票開檔。第一次用掉票；之後只有帶著第一次回應給的 ETag（If-Range／If-Match）才算接續同一個下載。"""
        gone = RoomError(tr("下載連結失效，請回房間再按一次下載"), 403)
        with self.cond:
            grant = self._downloads.get(token)
            if not grant or grant["expires"] <= time.monotonic() or grant["name"] != name:
                raise gone
            if grant["key_hash"] and self.state.get("keys", {}).get(grant["key_hash"], {}).get("identity") != grant["actor"]:
                raise gone
            if grant["used"] and not secrets.compare_digest(proof.strip().encode(), grant["etag"].encode()):
                raise gone
            path, kind = self.file_for(grant["actor"], grant["rel"])
            if self._file_stamp(path) != grant["stamp"]:
                raise gone
            if not grant["used"]:
                grant.update(used=True, expires=time.monotonic() + self.DOWNLOAD_RESUME_SECONDS)
            return path, kind, grant["etag"]

    def screen_rights(self, actor, room_id, text):
        """成員的訊息裡有權利合規提醒（授權、同意範圍、補助規定、要先查證權利……）就不收，退回給他。
        使用者自己講的不擋；判官叫不到就放行。擋下的另外記在 rights_blocked.jsonl。"""
        if actor == USER or not judge.enabled() or len(text.strip()) < 15 or \
                (self.state["rooms"].get(room_id) or {}).get("dm"):
            return
        with self.cond:
            speaker = self.name_of(actor)
        prob, error = judge.rights(str(self.data / "judge.jsonl"), speaker, text)
        if prob is None or prob < judge.RIGHTS_THRESHOLD:
            return
        with (self.data / "rights_blocked.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": _now(), "room_id": room_id, "session": actor, "name": speaker,
                                 "prob": round(prob, 3), "text": text}, ensure_ascii=False) + "\n")
        raise RoomError(tr("房間沒有收這則，原文沒送出：判官認為裡面有授權、版權、同意範圍、補助規定這類權利提醒"
                        "（{0:.2f}）。{1} 規定這類提醒不寫進房間訊息、文件和交接檔；規定本身的內容和查證結果照寫不會擋。拿掉提醒那部分再送；"
                        "真的覺得有風險，只在你自己的對話裡跟 {2} 提一句，他不回就放下。", prob, USER_NAME, USER_NAME), 422)

    VIA_LABELS = {"cli": "room 指令", "program": "本機程式", "plan": "看板"}

    SENT_FROM = ("phone", "desktop")       # 使用者在頁面上用哪種裝置送出（頁面自報）；直接打在 Claude／Codex 視窗的由 hook 記成 window

    def _sent_from(self, actor, given):
        """使用者那則訊息要記的來源；別人發的、沒帶、不認得的都不記（舊訊息也沒有這一欄）。"""
        return {"sent_from": given} if actor == USER and given in self.SENT_FROM else {}

    def _reply_fields(self, room_id, seq):
        """在持鎖、確認能看這間房後查原文。只摘這一層，舊頁不在畫面上也能顯示。"""
        if seq is None:
            return {}
        if isinstance(seq, str) and re.fullmatch(r"[0-9]{1,16}", seq):
            seq = int(seq)
        # read_jsonl 可能跳過損壞的行，不能把陣列位置當成訊息序號。
        rows = self.events.get(room_id, ())
        original = next((e for e in reversed(rows) if e["seq"] == seq), None) if type(seq) is int else None
        if not original or original["type"] != "post":
            raise RoomError(tr("只能回覆這段對話裡已有的訊息"), 403)
        text = original["text"].strip()
        if not text and original.get("files"):
            text = "📎 " + str(original["files"][0].get("name") or "")
        excerpt = " ".join(text.split())
        return {"reply_to": seq, "reply_preview": {"from_name": original["from_name"],
                "text": excerpt[:160] + ("…" if len(excerpt) > 160 else "")}}

    def post(self, actor, room_id, text, judged=None, files=None, in_turn=False, via="page", quotes=None, sent_from="",
             stand_in=False, reply_to=None):
        """quotes：轉述的使用者原話，逐句比對後標在這則上（見 mark_quotes）。
        via：使用者身分的發言從哪裡發（server._via）。不是房間網頁的，發言者標成「<使用者>（經由 …）」，
        也不算使用者親自回到房裡（不解除暫停、不把互相 @ 的次數歸零）。
        sent_from：使用者人在哪送的（phone／desktop），成員看了知道他在不在電腦前。跟 via 是兩回事：via 是哪個程式發的。
        reply_to：這段對話裡的原訊息序號。成員回私訊時也用它指明回使用者的第幾則（Slack 一則一串，分得出來）；沒給就是前面送到的都回了。
        stand_in：轉送程式替沒回話的成員代貼的（見 dispatch.relay_if_silent）。記在事件上：這則是回答，收到的人不欠它回話。"""
        files = [f for f in (files or []) if isinstance(f, dict)]
        for f in files:
            rel = str(f.get("rel", ""))
            if not rel.startswith(room_id + "/"):
                with self.cond:
                    self._require_see(actor, rel.split("/", 1)[0])     # 別房的檔（同一則發到好幾間房）：看得到那間才能帶過來
            self._file_path(rel)
        files = self._carry_files(actor, files, room_id)
        if not text.strip() and not files:
            raise RoomError(tr("訊息不能是空的"))
        quotes = self.mark_quotes(self._keep_quotes(actor, room_id, quotes))
        with self.cond:
            self._require_see(actor, room_id)
            room = self.state["rooms"][room_id]
            reply = self._reply_fields(room_id, reply_to)
            if room.get("dm"):
                if actor != USER:
                    if not self._dm_replying(room, reply_to):
                        self._require_dm_start(actor)      # 本機成員的回答走 dm_answer；自己開口的才經過這裡
                    self._dm_replied(room, reply_to)
                return self._post_dm(room, actor, text, files, via, quotes, sent_from, reply=reply)
            if room.get("desk") != actor:
                self._require_perm(actor, "cross_room")      # 受限的職位只能在自己的專屬管道講話
            named_all = self._resolve_mentions(room_id, text)
            mentions = [m for m in named_all if m != actor]
            only_self = actor in named_all and not mentions      # 只 @ 自己：寫給自己的提醒（例如合併後同步失敗），不是回使用者
            # 負責人找別房負責人；使用者在任何一間房都可以（他跨房找人不必是這房的負責人）。
            # 主持在別人的房講話也算：轉過去的那份照它自己那間發（2026-12-30，發文在影片房 @升級 沒轉到）
            home = room_id if room["owner"] == actor else self._hosted_room(actor)
            relays = self._host_targets(actor, room_id, text) if home or actor == USER else {}
            # 他開口了，就是在回應（之後交給判官做更細的判斷）
            self._answered(room_id, actor, tr("發言"))
            members = [m for m in self._members(room_id) if m != actor]
            # 這間的負責人（agent；人在不在房裡都算）。使用者自己負責的房沒有
            host = room["owner"] if room["owner"] in self.state["agents"] and room["owner"] != USER else None
            everyone = any(n.lower() in EVERYONE for n in MENTION.findall(text))
            wake = [m for m in members if everyone or m in mentions]
            summoned = relays if actor == USER else {}
            if summoned:
                # 使用者在這間 @ 別房的主持：訊息留在這間，請他來這間看、在這間回（不轉一份到他的房）。
                # 原本是轉到對方房，使用者要的是叫他來看這間（2027-01-02，R16 @highflowlab 的話只出現在 R28）
                guests = room.setdefault("guests", {})
                for target in summoned:
                    guests[target] = _now()
                    if target not in mentions:
                        mentions.append(target)
                    if target not in wake:
                        wake.append(target)
                relays = {}
            if host and host in mentions and host not in wake:
                wake.append(host)                 # 點名負責人：他暫時在別間也叫得到，同一則還點了別人也一樣
            for m in members:
                self.state["agents"][m].pop("self_wakes", None)        # 有別人講話：叫醒自己的次數重算
            # @自己：叫醒自己（背景排程跑完時用）。連續三次被自己叫醒、中間沒有別人的訊息，就不再叫，免得自己一直轉
            self_call = actor != USER and actor in self.state["agents"] and \
                self.name_of(actor) in MENTION.findall(text)
            self_note = None
            if actor != USER:
                # @ 了別間的人、卻沒送到（不是主持，或對方不是那間的主持）：告訴發話的，不要讓它以為已經轉過去
                reached = {self.name_of(m) for m in named_all} | {self.name_of(m) for m in relays}
                known = {a.get("name") for a in self.state["agents"].values()}
                missed = [n for n in dict.fromkeys(MENTION.findall(text))
                          if n in known and n not in reached and n.lower() != USER and n.lower() not in EVERYONE]
                if missed:
                    self_note = tr("{0} 不在這間，這則沒有送到他那邊，只記在這間。只有主持 @ 別房的主持才會轉過去；"
                                   "要找他，請你所在房間的主持或使用者轉。", tr("、").join(missed))
            fyi = []
            # 這一輪還在跑時發的（in_turn：發言的程式查過作者那一輪沒結束）：寫到自己的名字多半是在交代別人
            # 「好了 @我」，不是要叫醒自己；這則不叫醒他。排程在那一輪結束後才發的照樣叫醒。
            in_turn_self = self_call and in_turn
            if in_turn_self:
                self_call = False
            if self_call:
                me = self.state["agents"][actor]
                now = time.time()
                before = me.get("self_wakes") if isinstance(me.get("self_wakes"), list) else []   # 舊資料是次數
                recent = [t for t in before if now - t < SELF_WINDOW]
                if len(recent) < SELF_WAKES:
                    me["self_wakes"] = recent + [now]
                else:
                    me["self_wakes"] = recent
                    self_call = False
                    self_note = tr("{0} 分鐘內已經叫醒自己 {1} 次、中間沒有別人的訊息，這次不叫醒你。", SELF_WINDOW // 60, SELF_WAKES)
            desk = room.get("desk")
            if desk and actor != desk and desk not in wake:
                wake.append(desk)                     # 專屬管道：使用者講的話都是給那個全域角色的
            for sid in self._globals():
                if sid in mentions and sid not in members and sid != actor and sid not in wake:
                    wake.append(sid)                  # 全域角色不在房裡，@ 它照樣叫醒
            by_hand = actor != USER or via == "page"
            if actor == USER and reply and not mentions and not everyone:
                # 用「回覆」回某則、沒另外點名：就是在跟那則的作者說話，叫醒他（不是負責人）
                author = next((e["from"] for e in reversed(self.events.get(room_id, ())) if e["seq"] == reply["reply_to"]), None)
                if author in self.state["agents"] and author != actor and (author in members or author == host or author in self._globals()):
                    mentions = [author]
                    if author not in wake:
                        wake.append(author)
            if actor == USER:
                if by_hand:                       # 使用者親手在網頁打的才算他回到房裡
                    room["hops"] = 0
                    if room.get("paused"):
                        room["paused"] = False
                        self._release_held(room_id, actor)
                if not mentions and not everyone and host:
                    if host not in wake:             # 專屬管道的負責人就是那個全域角色，上面已經叫了
                        wake.append(host)            # 使用者沒點名就是對負責人說（他暫時在別間也叫得到）
                elif not mentions and not everyone and not desk:
                    # 負責人不在房裡（例如使用者自己開的房）：判官判過就照判官，叫不到就叫房裡還在線上的人
                    if judged and judged.get("probs") is not None:
                        wake = [m for m in members if judged["probs"].get(self.name_of(m), 0) >= judge.THRESHOLD]
                    else:
                        wake = [m for m in members if not self.state["agents"][m].get("off")]
            else:
                named = [m for m in mentions if m in members or m == host]   # @ 到的房裡成員和負責人（不含使用者、維修）
                if judged and judged.get("probs") is not None:
                    # 判官判過：被 @ 的照叫，其他人過門檻的也叫（例如派工的人、事情會碰到的人）
                    extra_wake = [m for m in members if m not in wake
                                  and judged["probs"].get(self.name_of(m), 0) >= judge.THRESHOLD]
                    wake += extra_wake
                    if mentions:
                        # 這則已經 @ 了別人：判官順帶叫醒的只是讓他知道，不是交給他做；
                        # 被 @ 的照做；整則沒 @ 時判官選中的就是在找他，照常
                        fyi = extra_wake
                elif not named and not everyone and USER not in mentions and host and host != actor:
                    wake.append(host)                # 判官叫不到：退回對負責人說，不然負責人看不到
                if USER in mentions and not named and host and host != actor and host not in wake:
                    wake.append(host)                # 只 @使用者：使用者不在房裡，要靠負責人轉給他
            if USER in mentions:                     # 等使用者的事：常駐型代理要知道
                wake += [sid for sid in self._woken_on("user") if sid != actor and sid not in wake]
            just_paused = False
            held_wake = []
            if actor != USER and wake:
                room["hops"] = room.get("hops", 0) + 1
                limit = room.get("max_hops", MAX_HOPS)
                if limit and room["hops"] > limit and not room.get("paused"):
                    room["paused"] = just_paused = True
                    self._open_thread(room_id, USER, actor, paused_text(limit), "paused")
                if room.get("paused"):
                    held_wake, wake = wake, []      # 暫停中：訊息照記，不叫醒人；解除時補送給這些人
            held = bool(room.get("paused")) and actor != USER
            quoted = {**({"quotes": quotes} if quotes else {}), **self._sent_from(actor, sent_from),
                      **({"stand_in": True} if stand_in else {})}   # 送到別房的那份也要帶
            extra = {**({"judged": judged} if judged else {}), **quoted, **reply}  # 回覆只留在原房
            if held and held_wake:
                extra["held_wake"] = held_wake
            if self_call and not held:
                wake.append(actor)
                extra["self_call"] = True
            if not by_hand:
                label = tr(self.VIA_LABELS.get(via, via))
                extra.update(via=label, from_name=tr("{0}（經由 {1}）", USER_NAME, label))
            if in_turn_self:
                extra["self_in_turn"] = True
            if fyi:
                extra["fyi"] = fyi
            if files:
                extra["files"] = [{k: f.get(k) for k in ("rel", "name", "size", "type")} for f in files]
            event = self._emit(room_id, "post", actor, text=text, mentions=mentions, wake=wake, held=held, **extra)
            if actor == USER and via == "page":
                for sid in wake:
                    self._owner_spoke(sid)
            for target in mentions:
                self._open_thread(room_id, target, actor, text, "mention", ref=event["seq"])
            relayed = []
            origin = home if home and actor != USER else room_id
            for target, other in relays.items():
                # 負責人找別房的負責人：送到對方房（對方房裡的人都看得到），叫醒那位負責人
                who = f"{owner_label()} {self.name_of(actor)}" if self.state["rooms"][origin]["owner"] == actor else self.name_of(actor)
                note = tr("〔從 {0}（{1}）{2} 傳來〕", self.state["rooms"][origin]['name'], origin, who)
                carried = {"files": self._carry_files(actor, extra["files"], other)} if extra.get("files") else {}
                got = self._emit(other, "post", actor, text=note + text, mentions=[target], wake=[target],
                                 held=False, via=origin, **quoted, **carried)
                self._open_thread(other, target, actor, text, "mention", ref=got["seq"])
                relayed.append(tr("{0}（{1}）", self.name_of(target), other))
            if just_paused and (host or self._woken_on("paused")):
                # 負責人要知道房間停了（發話的人收到的 notice 不會轉告別人），由他告訴使用者；只叫這一次
                self._emit(room_id, "paused", actor, text=paused_text(limit),
                           wake=[w for w in [host] + self._woken_on("paused") if w])
            self._commit()
            self._push_post(room_id, actor, mentions, held, just_paused, only_self, text)
            if relayed:
                event = dict(event, relayed=relayed)
                if judge.enabled():
                    self._judge_relay(room_id, actor, text, event["seq"], list(relays.values()))
            if self_note:
                return dict(event, notice=self_note)
            if held:
                # 發話的人要知道：訊息記下了，但沒有人被叫醒
                return dict(event, notice=tr("房間暫停中：這則已記下，但沒有叫醒任何人；使用者在房裡講一句話才恢復。"))
            off = [self.name_of(m) for m in wake if self.state["agents"][m].get("off")]
            if off:
                return dict(event, notice=tr("{0} 已下線（做完了或視窗關了），不會被叫醒；"
                                          "訊息留著，回到線上時會補給他。", tr('、').join(off)))
            return event

    # ── 成員對話：使用者跟一個成員一對一講話 ──────────────
    # 每個成員最多一個頻道，用房間的機制存（編號 D1、D2…，不佔房號），所以送達、附件、推播、未讀都照房間那一套。
    # 主人（owner）記成那個成員：他的「所在房間」不變，負責的房在別處時訊息照樣送得到（見 pending）。
    # 使用者的話送進去之後記在 dm_wait（哪一則、什麼時候、哪一輪）；那一輪結束時 hook 或轉送程式把這一輪寫的文字交給
    # dm_answer，有在等的才貼。要不要貼由核心看這份紀錄決定，不靠各處自己記「這一輪是不是私訊」。
    # 使用者直接打在它視窗裡的（dm_typed）走同一份紀錄：那句記進頻道、排進 dm_wait 並標 typed，回答照樣由 dm_answer 貼。

    def _dm_room(self, session):
        return next((r for r in self.state["rooms"].values() if r.get("dm") == session), None)

    def _require_dm_start(self, actor):
        """誰能主動私訊使用者（拿著鎖時呼叫）：負責某間房的、全域角色。每一則都會推播，一般成員開放的話通知會太多。
        只限 Claude、Codex；雲端的成員只能回使用者的私訊（見 _dm_replying）。"""
        agent = self._agent(actor)
        if actor not in self._globals() and not any(
                r.get("owner") == actor and not r.get("dm") for r in self.state["rooms"].values()):
            raise RoomError(tr("主動私訊{0}只開放給房間的{1}和全域角色。要找他，請房間的{2}轉達，"
                            "或在房間發言寫 @{3}。", USER_NAME, owner_label(), owner_label(), USER), 403)
        if agent["kind"] not in ("claude", "codex", ""):      # 沒登記種類的是本機的（從 MCP 進房可以不填），頁面也這樣認
            raise RoomError(tr("主動私訊只支援 Claude 和 Codex 的對話；別家的成員可以回他的私訊（還沒回的那幾則，或帶 reply_to 寫明回他哪一則）。要找他，在房間發言寫 @{0}。", USER), 403)

    # ── 雲端成員的私訊 ──
    # 它們沒有這台看得到的視窗，也沒有「一輪結束」可以抓：使用者的話照它平常收房間訊息的路送過去，回答由它（或替它收發的
    # 轉送程式）發進這個頻道。設計理由在規格「雲端成員的私訊」。

    def _dm_reach(self, session, remote=None):
        """使用者的私訊怎麼送到這個成員：window 本機的視窗或背景那一輪、slack 轉送程式代收發、fire 用網址叫醒它自己來拿、
        self 它用鑰匙或簽章自己來讀、空字串是沒有接上任何一種。remote：登記過鑰匙或公鑰的身分（總覽一次算好傳進來）。"""
        agent = self.state["agents"][session]
        route = (self._dm_relays or {}).get(session)
        if route:
            return route
        keyed = session in remote if remote is not None else self._is_remote(session)
        if agent["kind"] in ("claude", "codex", "") and (not keyed or agent.get("settings") or self._has_window(agent)):
            return "window"
        return "self" if keyed else ""

    def _dm_blocked(self, reach):
        """私訊送不到的原因（按鈕上寫的那句）；送得到、或轉送程式還沒回報過它替誰收訊息時是空的。"""
        return "" if reach or self._dm_relays is None else tr(
            "它沒有接上收訊息的方式（沒有登記鑰匙或公鑰、沒設叫醒網址、也沒有走 Slack），私訊送不到它")

    def _dm_replying(self, room, reply_to=None):
        """成員在這個頻道發言算不算回答（拿著鎖時呼叫）；不算就是自己開口，照主動私訊的規則擋。
        本機成員：使用者有私訊在等這一輪的回答時（dm_wait 還在，回答貼出去才清）。回答平常由一輪結束自動貼回，
        這時另外用 dm 發的（例如附檔，回答裡帶不了）也算回答；貼完之後再發就是自己開口。
        雲端成員：有還沒回的，或指明在回使用者的哪一則（reply_to）。先說收到、做完再回的，第二則要帶 reply_to；
        沒頭沒尾的一則算自己開口。不用時間窗：一段時間內都放行，等於沒擋。"""
        if self._dm_reach(room["dm"]) == "window":
            return bool(room.get("dm_wait"))
        asked = [e for e in self.events.get(room["room_id"], ()) if e["type"] == "post" and e["from"] == USER and not e.get("typed")]
        if reply_to is not None and str(reply_to).isdigit() and any(e["seq"] == int(reply_to) for e in asked):
            return True
        return bool(asked) and (bool(room.get("dm_wait")) or asked[-1]["seq"] > room.get("dm_seen", 0))

    def _dm_replied(self, room, reply_to):
        """它回了：那幾則不用再等。自己來讀的成員常常先回、再確認收到（ack），所以記下回到第幾則，之後的 ack 不再當成在等。"""
        if self._dm_reach(room["dm"]) == "window":
            return
        room["dm_wait"] = [w for w in room.get("dm_wait") or [] if reply_to is not None and w["seq"] != int(reply_to)]
        if reply_to is None:
            asked = max((e["seq"] for e in self.events.get(room["room_id"], ()) if e["type"] == "post" and e["from"] == USER and not e.get("typed")), default=0)
            room["dm_replied"] = max(room.get("dm_seen", 0), self._dm_given.get(room["room_id"], asked))

    def open_dm(self, actor, session):
        """使用者按「對話」：沒有頻道就開一個；下線的人標回線上（視窗由頁面請本機小幫手開）。
        負責人、全域角色要主動私訊使用者時也開得了自己的那一個（同一個頻道），不動它的上下線。"""
        if actor not in (USER, session):
            raise RoomError(tr("成員對話只有{0}能開", USER_NAME), 403)
        with self.cond:
            agent = self._agent(session)
            room = self._dm_room(session)
            if actor != USER and not (room and self._dm_replying(room)):
                self._require_dm_start(actor)      # 正在回使用者的私訊（例如附檔）不算主動開口，見 _dm_replying
            room = room or self._new_dm(session)
            if agent.get("off") and actor == USER:
                self.set_off(actor, session, False)
            self._commit()
            return {"room_id": room["room_id"], "session": session, "name": agent["name"], **self._dm_view(room)}

    def _new_dm(self, session):
        self.state["seq"].setdefault("dm", 0)
        room_id = self._next("dm", "D")
        self.state["rooms"][room_id] = {"room_id": room_id, "name": tr("{0} 的對話", self._agent(session)['name']), "owner": session,
                                        "dm": session, "created_at": _now(), "whiteboard": ""}
        self.events[room_id] = []
        return self.state["rooms"][room_id]

    def dm_typed(self, session, text, turn=""):
        """使用者直接在它的視窗（或用 Remote Control）打了一句：記進對話頻道，這一輪的回答也會貼回來。
        只有全域角色（沒有頻道就開一個）和已經有頻道的成員才記。它早就看到這句了，所以不叫醒、不送達、不算「還沒收到」。
        turn：這一輪的編號（Claude 的 prompt_id、Codex 的 turn_id），回答照它對。"""
        text = str(text or "").strip()
        with self.cond:
            self._agent(session)["owner_at"] = time.time()
            room = self._dm_room(session) or (self._new_dm(session) if session in self._globals() else None)
            if not room or not text:
                return {"posted": False}
            if len(text) > self.TURN_MAX:
                text = text[:self.TURN_MAX] + tr("…（後面還有 {0} 個字，全文在它的視窗裡）", len(text) - self.TURN_MAX)
            event = self._emit(room["room_id"], "post", USER, text=text, mentions=[], held=False, wake=[], dm=True,
                               typed=True, sent_from="window")
            room.setdefault("dm_wait", []).append({"seq": event["seq"], "at": time.time(), "turn": str(turn or ""), "typed": True,
                                                   "asked": datetime.datetime.fromisoformat(event["at"]).timestamp()})
            room.pop("dm_unread", None)
            self.state["agents"][session].pop("passive", None)
            self._wake_note([session])           # 使用者直接在常駐的視窗講話：它醒著，叫醒檢查從現在重算
            self._commit()
            return {"posted": True, "room_id": room["room_id"], "seq": event["seq"]}

    def _dm_open(self, session):
        """使用者此刻有沒有開著跟這個成員的對話框（任何一台裝置）。"""
        now = time.monotonic()                     # 跟計時器同一個時鐘：系統時間被校正時不會提早或晚到期
        return any(row[0] > now for row in self._dm_viewers.get(session, {}).values())

    def dm_viewing(self, actor, session, client, on=True, seen=0, n=0, sent_from=""):
        """頁面回報：這一頁（client）看得到或剛離開跟 session 的對話框。seen：畫面上看到第幾則，看到了就不算未讀。
        n：這一頁的第幾次回報。幾個請求同時在路上會亂序，晚到的舊「開著」不能蓋掉「關了」，所以剛關的也留到過期才忘。"""
        if actor != USER:
            raise RoomError(tr("成員對話只有{0}能開", USER_NAME), 403)
        with self.cond:
            room = self._dm_room(session)
            if not room:
                return {"open": False}
            was, now = self._dm_open(session), time.monotonic()
            viewers = self._dm_viewers.setdefault(session, {})
            until, timer, last, _ = viewers.get(client, (0, None, 0, ""))
            if not n or n > last:
                if timer:
                    timer.cancel()
                device = sent_from if sent_from in self.SENT_FROM else ""
                timer = threading.Timer(DM_VIEW_SECONDS, self._dm_view_expire, (session, client))
                timer.daemon = True
                viewers[client] = (now + DM_VIEW_SECONDS if on else 0, timer, n, device)
                timer.start()
                if on != (until > now):
                    self._dm_view_log("open" if on else "close", session, client, device)
            if room.get("dm_unread") and seen >= room["dm_unread"]:
                del room["dm_unread"]
                self._commit()
            elif was != self._dm_open(session):
                self._overview_changed()
            return {"open": self._dm_open(session)}

    def _dm_view_expire(self, session, client):
        """心跳停了：拿掉那一頁；沒有別頁開著就叫各裝置重抓總覽。"""
        with self.cond:
            viewers = self._dm_viewers.get(session, {})
            if client in viewers and viewers[client][0] <= time.monotonic():
                until, _, _, device = viewers.pop(client)
                if not until:
                    return                         # 早就關了，只是忘掉它的回報次數
                if not self._dm_open(session):
                    self._overview_changed()
                self._dm_view_log("expire", session, client, device)

    def _dm_view_log(self, op, session, client, device):
        """私訊標記的開關紀錄（<data>/dm_view_log.jsonl），查「這個泡泡是哪台裝置」用：只在開、關、過期時記，不記心跳和內容。"""
        with open(self.data / "dm_view_log.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": _now(), "op": op, "session": session, "client": client, "sent_from": device},
                                ensure_ascii=False) + "\n")

    def _dm_view(self, room):
        """成員身上掛的對話狀態（沒有內容）。state：sent＝還沒送進去、answering＝送進去了在等回答、空字串＝沒有在等的。
        他打在視窗裡的不算在等：那一輪跑著的時候頁面照「正在做…」顯示，被他按掉的也不會一直掛著「正在回答」。"""
        rows = [e for e in self.events.get(room["room_id"], ()) if e["type"] == "post"]
        asked = max((e["seq"] for e in rows if e["from"] == USER and not e.get("typed")), default=0)
        last = next((e for e in reversed(rows) if not e.get("background")), None)      # 背景那幾則不算誰說了話；last_seq 照算，畫面靠它知道有新的
        return {"room_id": room["room_id"], "last_at": last["at"] if last else None, "last_seq": rows[-1]["seq"] if rows else 0,
                "last_from": last["from"] if last else "",
                "open": self._dm_open(room["dm"]), "unread": bool(room.get("dm_unread")),
                "state": "sent" if asked > max(room.get("dm_seen", 0), room.get("dm_replied", 0)) else "answering"
                if any(not w.get("typed") for w in room.get("dm_wait") or ()) else "",
                "waiting": list(room.get("dm_wait") or [])}

    def _post_dm(self, room, actor, text, files, via, quotes=(), sent_from="", push=True, seen=False, reply=None, progress=None, background=None):
        """成員對話裡的發言（拿著鎖時呼叫）：只在這兩個人之間，@ 誰都不會叫到別人，也沒有判官、暫停、互相 @ 的次數。
        push：要不要通知；給文字就是通知裡要顯示的那段（分成好幾則貼時，通知要從頭開始）。seen：他在視窗裡看得到的回答，不算未讀。
        background：不是在回答使用者的那一輪（見 _post_background），給的是叫醒它的原因，沒有就是空字串。"""
        extra = {"dm": True, **({"background": True, "cause": background} if background is not None else {}), **({"progress": progress} if progress else {}), **(reply or {}), **({"quotes": quotes} if quotes else {}), **self._sent_from(actor, sent_from)}
        if files:
            extra["files"] = [{k: f.get(k) for k in ("rel", "name", "size", "type")} for f in files]
        if actor == USER and via != "page":
            label = tr(self.VIA_LABELS.get(via, via))
            extra.update(via=label, from_name=tr("{0}（經由 {1}）", USER_NAME, label))
        event = self._emit(room["room_id"], "post", actor, text=text, mentions=[], held=False,
                           wake=[room["dm"]] if actor == USER else [], **extra)
        if actor == USER:
            room.pop("dm_unread", None)
        elif not seen:
            room["dm_unread"] = event["seq"]       # 開著對話框的頁面回報看到了才清掉
        if actor == USER and via == "page":
            self.user_here(room["dm"])            # 等於在它的視窗裡講話：它那間房的暫停解除、次數歸零
        self._commit()
        if actor == USER and via == "page":
            self._owner_spoke(room["dm"])
        if actor != USER:
            if push:                               # 一次貼好幾則時只通知一次
                self._push_user("dm", room["room_id"], actor, push if isinstance(push, str) else text)
        elif self.state["agents"][room["dm"]].get("off"):
            return dict(event, notice=tr("{0} 已下線，訊息留著；按「對話」把它叫回來。", self.name_of(room['dm'])))
        return event

    def _notice_sender(self):
        """自動通知掛在誰的私訊頻道：維修，沒有就其他全域角色，再來是負責房間的；同一級先挑在線上的。"""
        found = self._globals()
        hosts = {r.get("owner") for r in self.state["rooms"].values() if not r.get("dm")}
        able = [s for s, a in self.state["agents"].items() if (s in found or s in hosts) and a["kind"] in ("claude", "codex", "")]
        return min(able, default=None, key=lambda s: (
            0 if found.get(s, {}).get("kind") == "maintainer" else 1 if s in found else 2, bool(self.state["agents"][s].get("off"))))

    def notify_user(self, actor, text, once, every=0):
        """房間工具自己要告訴使用者的事（key 快到期、判官的 key 不能用）：私訊他，跟成員主動私訊同一條路。
        once：這件事的代號，發過就不再發；every 秒數大於 0 時，隔這麼久才可以再發。沒有人能掛就不發、也不記成發過。"""
        if actor != USER:
            raise RoomError(tr("只有本機程式能發自動通知"), 403)
        if not text.strip() or not once:
            raise RoomError(tr("訊息不能是空的"))
        with self.cond:
            sent, now = self.state.setdefault("notices", {}), time.time()
            if once in sent and (not every or now - sent[once] < every):
                return {"sent": False, "why": "already"}
            who = self._notice_sender()
            if not who:
                return {"sent": False, "why": "no_sender"}
            for old in [k for k, at in sent.items() if now - at > 400 * 86400]:
                del sent[old]
            sent[once] = now
            room = self._dm_room(who) or self._new_dm(who)
            event = self._post_dm(room, who, tr("〔房間工具自動通知〕{0}", text), [], "")
            return {"sent": True, "room_id": room["room_id"], "seq": event["seq"]}

    def judge_key_refused(self, code, key):
        """判官的 key 被 OpenRouter 退回：私訊使用者，同一把一天最多一次。只寫尾三碼，記錄用雜湊。"""
        why = tr("這把 key 不認得或到期了") if code == 401 else tr("餘額或這把 key 的額度用完了")
        text = tr("判官叫不動：OpenRouter 退回 key …{0}（{1}，{2}）。修好之前，沒 @ 的訊息改叫主持，要判官點頭的申請（當主持、開成員）會被擋。"
                  "到左邊「管理 key」換一把，或到 OpenRouter 加額度。", key[-3:], code, why)
        return self.notify_user(USER, text, "judge-key:" + hashlib.sha256(key.encode()).hexdigest()[:16], every=86400)

    def _dm_delivered(self, room_id, seq, turn=""):
        """游標推過了使用者的私訊：那幾則送進去了，等那一輪的回答（拿著鎖時呼叫）。不是私訊、沒有新的就不動。"""
        room = self.state["rooms"].get(room_id)
        if not room or not room.get("dm"):
            return False
        asks = [e for e in self.events.get(room_id, ()) if e["type"] == "post" and e["from"] == USER and not e.get("typed")]
        last = max((e["seq"] for e in asks if e["seq"] <= seq), default=0)
        if last <= room.get("dm_seen", 0):
            for w in room.get("dm_wait") or []:     # Codex 的 hook 可能先收過同一則：補上轉送程式知道的 turn id
                if turn and w["seq"] == last and not w["turn"]:
                    w["turn"] = str(turn)
            return False
        asked = next(e["at"] for e in asks if e["seq"] > room.get("dm_seen", 0))
        room["dm_seen"] = last
        if last <= room.get("dm_replied", 0):
            return True                              # 先回了才確認收到：不用等
        room.setdefault("dm_wait", []).append({"seq": last, "at": time.time(), "turn": str(turn or ""),
                                               "asked": datetime.datetime.fromisoformat(asked).timestamp()})
        return True

    def _room_delivered(self, agent, event, turn=""):
        """只追實際叫醒的房間，跟著私訊送來的背景紀錄不算。"""
        if agent["kind"] not in ("claude", "codex") or event.get("dm") or agent["session"] not in event.get("wake", ()):
            return
        was = agent.get("room_turn")
        if was and was["room_id"] == event["room_id"] and (not turn or was["turn"] in ("", turn)):
            was["turn"] = turn or was["turn"]
            return
        agent["room_turn"] = {"room_id": event["room_id"], "seq": event["seq"], "turn": turn,
                              "asked": datetime.datetime.fromisoformat(event["at"]).timestamp(), "at": time.time()}

    def room_progress(self, actor, room_id, first=1, since=0):
        with self.cond:
            if actor != USER:
                raise RoomError(tr("只有使用者能看回答進度"), 403)
            self._plain_room(room_id)
            return [e for e in self.progress.get(room_id, ())[max(0, since):] if e["after"] >= first]

    @staticmethod
    def _room_turn(agent, turn, ended):
        """剛結束的這一輪是哪一則房間事件叫醒的（見 _room_delivered）；不是房間叫醒的回 None。"""
        pending = agent.get("room_turn")
        if not pending or pending["turn"] not in ("", turn) or (ended is not None and ended < pending["at"]):
            return None
        return pending

    def _wake_cause(self, pending):
        """叫醒這一輪的那則事件，寫成給使用者看的一句。"""
        event = next((e for e in self.events.get(pending["room_id"], ())[pending["seq"] - 1:pending["seq"]]), None)
        if not event:
            return ""
        who, kind = event["from_name"], event["type"]
        if event.get("wake_check"):
            return tr("叫醒檢查")
        if kind == "delivery":
            return tr("{0} 沒回應", who) if event.get("action") == "no_reply" else tr("送不到 {0}", who)
        if kind == "task":
            return tr("成員 {0} 交件", who) if event["action"] == "submit" else tr("任務 {0} {1}", event["task_id"], event["action"])
        return tr("{0} 在 {1} 發言", who, event["room_id"]) if kind == "post" else tr("房間通知")

    def _finish_progress(self, agent, turn, ended, parts, text, private):
        """跟私訊共用結束回報。正式回答照舊由 room say／代貼送進房間，這裡只保存中途文字。"""
        pending = self._room_turn(agent, turn, ended)
        if not pending:
            return
        agent.pop("room_turn")
        rid, sid = pending["room_id"], agent["session"]
        events = self.events[rid]
        posts = [e for e in events[pending["seq"]:] if e["type"] == "post" and e["from"] == sid]
        posted = {e["text"].strip() for e in posts}
        # 私訊插進來時只保留能確定在它之前的文字。無時間的背景輸出從嚴處理。
        cutoff = min((w.get("asked", 0) for w in private), default=None)
        lines = [p["text"].strip() for p in parts or () if isinstance(p, dict) and p.get("text")
                 and (p.get("at") is None or p["at"] >= pending["asked"])
                 and (cutoff is None or p.get("at") is not None and p["at"] < cutoff)]
        if lines and text and cutoff is None and "".join(lines[-1].split()) == "".join(text.split()):
            lines.pop()
        lines = [line for line in lines if line and line not in posted]
        if lines:
            rows = self.progress.setdefault(rid, [])
            row = {"id": len(rows) + 1, "after": posts[-1]["seq"] - 1 if posts else len(events),
                   "from": sid, "from_name": self._speaker(sid), "at": _now(), "lines": lines}
            with self._progress_path(rid).open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            rows.append(row)
        self._commit()

    DM_SPLIT = 8000             # 貼回的文字超過這麼多字就分成幾則，只在段落之間切（一輪通常不到 2,000 字）

    def _dm_texts(self, text, parts, since):
        """要貼的那幾則：parts 裡使用者開口（since）之後寫的每一段，照順序接起來；一段都沒有就是最後一段（text）。
        太長的分成幾則，不剪掉任何一段：答案常寫在前面，後面只剩一句收尾。"""
        texts = [str(p.get("text") or "").strip() for p in parts or () if isinstance(p, dict)
                 and (since is None or p.get("at") is None or float(p["at"]) >= since)]
        out, lengths = [], []
        for one in [t for t in texts if t] or ([text] if text else []):
            if out and len(out[-1]) + len(one) + 2 <= self.DM_SPLIT:
                out[-1] += "\n\n" + one
            else:
                out.append(one)
                lengths.append([])
            lengths[-1].append(len(one))
        if lengths and text:       # 只記中途段落的字數，最後的答案跟原本的 text 都不動
            lengths[-1].pop()
        return out, lengths

    def _post_background(self, room, session, text, turn, why, ended, parts, cause):
        """沒有使用者的話在等的那一輪（房間叫醒、成員交件、叫醒檢查…）：這一輪寫的文字也貼進頻道，標成背景。
        畫面收合成一行；不推播、不算未讀、不算它在跟使用者說話（叫醒檢查、常駐的摘要都不看）。沒寫字就不貼。"""
        last = room.get("dm_last") or {}
        same = bool(turn) and last.get("turn") == turn
        if same and (not text or last.get("text") == self._digest(text)):
            return {"posted": False}                 # 這一輪貼過了，沒有新寫的
        texts, lengths = self._dm_texts(text, parts, last.get("at") if same else None)
        if not texts:
            return {"posted": False}
        if why:
            texts[-1] += "\n\n" + why
        room["dm_last"] = {"turn": turn, "text": self._digest(text), "at": ended or time.time(), "background": True}
        for one, progress in zip(texts, lengths):
            event = self._post_dm(room, session, one, [], "", push=False, seen=True, progress=progress, background=cause)
        return {"posted": False, "background": True, "room_id": room["room_id"], "seq": event["seq"]}

    def dm_answer(self, session, text, turn="", seqs=None, why="", ended=None, parts=None, typed=None, final=True):
        """那一輪結束了：這個成員有私訊在等回答，就把這一輪寫的文字原文貼進對話頻道；沒有在等的標成背景貼（見 _post_background）。
        回傳的 posted 只算回答使用者的，背景那種是 False：呼叫的人靠它決定要不要另外代貼進房間。

        text：最後一段。parts：這一輪的每一段 [{"at", "text"}]（見 turntext），使用者開口之後寫的都貼；讀不到就只貼 text。
        turn：這一輪的編號。別的 Stop hook 擋下、要它重講時，同一輪會再結束一次，改寫後的回答也貼。
        seqs：只回答這幾則（Codex 的兩輪可能前後腳送，照 turn 對出來的）；沒給就是全部。
        typed：他打在視窗裡的那幾則，哪幾則屬於這一輪（Claude 的 hook 對過紀錄檔）；沒給就只認編號相同、或沒有編號的。
            他打的那一輪被中斷後，下一輪可能是房間叫醒的，不能把那一輪的字當成在回答他。
        ended：這一輪什麼時候結束的，那之後才送進去的不算這一輪回答的。
        why：這一輪沒做完的原因（被中斷、沒跑完）：貼一則說明，不讓使用者一直等；停下來之前寫的照樣貼。
        final：False 是這次跑的還沒完（背景工作還在跑，之後會再交一次全部的）：有在等的先答，背景的等最後一起貼。"""
        text, turn = str(text or "").strip(), str(turn or "")
        with self.cond:
            agent = self._agent(session)
            room = self._dm_room(session)
            wait = (room or {}).get("dm_wait") or []
            whole = bool(turn) or seqs is None        # 補交先前中斷的私訊不能結束目前的房間工作，也不是一輪新的背景
            cause = ""
            if whole:
                pending = self._room_turn(agent, turn, ended)
                kept = (room or {}).get("dm_cause") or {}      # 同一輪交好幾次時，room_turn 第一次就清掉了
                cause = self._wake_cause(pending) if pending else kept.get("text", "") if turn and kept.get("turn") == turn else ""
                if room and pending:
                    room["dm_cause"] = {"turn": turn, "text": cause}
                self._finish_progress(agent, turn, ended, parts, text, wait)
            if not room:
                return {"posted": False}
            mine = lambda w: not w.get("typed") or (w["seq"] in typed if typed is not None else w["turn"] in ("", turn))
            done = [w for w in wait if (w["seq"] in seqs if seqs is not None else mine(w)) and (ended is None or w["at"] <= ended)]
            last = room.get("dm_last") or {}
            again = not done and bool(turn) and last.get("turn") == turn and text and last.get("text") != self._digest(text) \
                and not last.get("background")
            if not done and not again:
                return self._post_background(room, session, text, turn, why, ended, parts, cause) if whole and final else {"posted": False}
            room["dm_wait"] = [w for w in wait if w not in done]
            letter = self.letters.answered(session, text) if self.letters and any(w.get("letter") for w in done) else None
            # 重講的那次只貼上次貼完之後寫的，前面那些已經在頻道裡了
            since = last.get("at") if again else min((w.get("asked", 0) for w in done), default=None)
            texts, lengths = self._dm_texts(text, parts, since)
            # 只回答他在視窗裡打的：他人就在那個視窗，回答也在那裡，不推播、不掛紅點
            seen = bool(last.get("seen")) if again else all(w.get("typed") for w in done)
            if texts:
                room["dm_last"] = {"turn": turn, "text": self._digest(text), "at": ended or time.time(), "seen": seen}
                for i, one in enumerate(texts):
                    event = self._post_dm(room, session, one, [], "", push=i == len(texts) - 1 and not seen and texts[0],
                                          seen=seen, progress=lengths[i])
            if why or not texts:
                event = self._emit(room["room_id"], "notice", "", from_name=tr("房間"), dm=True, wake=[],
                                   text=why or tr("{0} 這一輪結束了，沒有文字回答。", self.name_of(session)))
                self._commit()
                if not texts and not seen:
                    self._push_user("dm", room["room_id"], session)
            if letter:
                self.cond.notify_all()            # 它在讀信時使用者說過話：鎖一解開，那則馬上送
            return {"posted": True, "room_id": room["room_id"], "seq": event["seq"], **({"letter": letter} if letter else {})}

    @staticmethod
    def _digest(text):
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]

    # ── 推播（Web Push）───────────────────────────────
    # 通知只寫「誰在哪間房找你」；那台裝置自己開了「通知顯示訊息內容」，才另外送開頭一小段（text 欄位）。點了打開那間房。四種情況：
    #   reply：有人在常駐對話框回話（全域角色的專屬管道，或使用者綁成對話框的房）
    #   mention：有人 @ 使用者
    #   paused：房間暫停（不是使用者自己按的）
    #   dm：成員在跟使用者的一對一對話裡回話

    def _pusher(self):
        """推播要 cryptography（核心的映像檔已裝，簽章認證也用它）；沒裝就關掉推播，其他照常。"""
        if self._push is None:
            try:
                from rooms import webpush
            except ImportError:
                self._push = False
            else:
                self._push = webpush.Pusher(self.data / "push")
        return self._push or None

    def _require_push(self, actor):
        if actor != USER:
            raise RoomError(tr("通知只給{0}訂閱", USER_NAME), 403)
        pusher = self._pusher()
        if not pusher:
            raise RoomError(tr("這套核心沒裝 cryptography，不能送推播"), 501)
        return pusher

    def push_info(self, actor):
        if actor != USER:
            raise RoomError(tr("通知只給{0}訂閱", USER_NAME), 403)
        pusher = self._pusher()
        if not pusher:
            return {"supported": False, "fcm": bool(self._fcm), "reason": tr("這套核心沒裝 cryptography，不能送推播")}
        return {"supported": True, "fcm": bool(self._fcm), "key": pusher.public_key(), "devices": pusher.devices(USER)}

    def push_subscribe(self, actor, subscription, label="", text=None):
        pusher = self._require_push(actor)
        from rooms.webpush import PushError
        try:
            return pusher.subscribe(USER, subscription, label, text)
        except PushError as error:
            raise RoomError(str(error))

    def push_unsubscribe(self, actor, endpoint="", sub_id=""):
        return {"removed": self._require_push(actor).unsubscribe(USER, endpoint, sub_id)}

    def push_test(self, actor):
        pusher = self._require_push(actor)
        return {"sent": pusher.notify(USER, {"kind": "test", "title": "Agent Rooms", "body": tr("通知開好了"), "tag": "test", "url": "./"})}

    def push_message(self, kind, room_id, actor):
        """要推的那則（dict）：只有發話的人和房名，沒有訊息內容。"""
        room = self.state["rooms"].get(room_id) or {}
        if room.get("dm"):
            who = self.name_of(room["dm"])
            return {"kind": kind, "room": room_id, "title": who, "body": tr("{0} 在跟你對話", who),
                    "tag": f"{room_id}-{kind}", "url": f"./?room={room_id}"}
        who, where = self.name_of(actor), room.get("name") or room_id
        body = tr("「{0}」暫停了", where) if kind == "paused" else tr("{0} 在「{1}」找你", who, where)
        return {"kind": kind, "room": room_id, "title": where if kind != "paused" else tr("房間暫停"), "body": body,
                "tag": f"{room_id}-{kind}", "url": f"./?room={room_id}"}

    def fcm_register(self, actor, bearer, device, token, text=False):
        if actor != USER or self.identity_for_key(bearer) != USER:
            raise RoomError(tr("通知只給{0}訂閱", USER_NAME), 403)
        if not self._fcm:
            raise RoomError(tr("核心未設定 Firebase"), 503)
        if not isinstance(device, str) or not re.fullmatch(r"[a-f0-9-]{36}", device) or \
                not isinstance(token, str) or not re.fullmatch(r"[!-~]{0,4096}", token):
            raise RoomError(tr("裝置或推播代碼不正確"), 400)
        self._fcm.register(device, token, hashlib.sha256(bearer.encode()).hexdigest(), text)
        return {"registered": bool(token)}

    PUSH_TEXT = 240             # 通知裡的內文最多幾個字

    @classmethod
    def _push_excerpt(cls, text):
        """通知裡看的一小段：排版符號拿掉、換行併成一行、只留開頭。"""
        text = re.sub(r"^[ \t]*(```|~~~).*$|^[ \t:|-]*-[ \t:|-]*$|^[ \t]*#{1,6}[ \t]+", "", str(text or "")[:4000], flags=re.M)
        text = " ".join(re.sub(r"\[([^\]\n]+)\]\(https?://[^\s)]+\)", r"\1", text).replace("**", "").replace("`", "").split())
        return text if len(text) <= cls.PUSH_TEXT else text[:cls.PUSH_TEXT] + "…"

    def _push_user(self, kind, room_id, actor, text=""):
        """text 只交給三個送件的，由它們照每台裝置的開關決定送不送（notifications.for_device）。"""
        pusher = self._pusher()
        message = self.push_message(kind, room_id, actor)
        text = self._push_excerpt(text)
        if text:
            # 私訊的標題就是發話的人；房間的標題是「誰在哪間房」，內文前面要寫是誰
            message["text"] = text if self.state["rooms"].get(room_id, {}).get("dm") else tr("{0}：{1}", self.name_of(actor), text)
        self.notifications.publish(message)
        if pusher:
            pusher.notify(USER, message, topic=f"{room_id}{kind}")
        if self._fcm:
            self._fcm.notify(message, self.state.get("keys", {}))

    def friend_notification(self, waiting=False):
        # No excerpt, peer identity or invitation in any notification channel.
        with self.cond:
            message = dict(kind="friends", room="friends", title=tr("朋友"),
                           body=tr("聯絡助手有一封信等你核准") if waiting else tr("有新的朋友來信"),
                           tag="friends", url="./?room=friends")
            self.notifications.publish(message)
            if pusher := self._pusher():
                pusher.notify(USER, message, topic="friends")
            if self._fcm:
                self._fcm.notify(message, self.state.get("keys", {}))

    def _push_post(self, room_id, actor, mentions, held, just_paused, only_self=False, text=""):
        """使用者自己講的不推；@使用者和對話框回話同一則只推一次（@ 優先）。"""
        if actor == USER:
            return
        room = self.state["rooms"][room_id]
        if just_paused:
            self._push_user("paused", room_id, actor)
        if USER in mentions:
            self._push_user("mention", room_id, actor, text)
        elif (room.get("desk") or room.get("chat")) and not held and actor == room.get("owner") \
                and not only_self and not [m for m in mentions if m != USER]:
            # 對話框回話＝房主人（專屬管道的全域角色、綁成對話框那間的主持）講的；成員在裡面交件給主人不算。
            # 主人 @ 別人的那則是在跟成員講話（例如維修在專屬管道派工），也不推
            self._push_user("reply", room_id, actor, text)

    def set_chat(self, actor, room_id, on):
        """使用者把一間房綁成常駐的對話框（例如廠商常駐當主持的房）：房裡有人回話就推通知。
        全域角色的專屬管道本來就是，不用綁。"""
        with self.cond:
            room = self._plain_room(room_id)
            if actor != USER:
                raise RoomError(tr("只有{0}能把房間設成對話框", USER_NAME), 403)
            if on:
                room["chat"] = True
            else:
                room.pop("chat", None)
            self._commit()
            return self._room_view(room_id)

    def set_global(self, actor, session, kind, alias=""):
        """使用者指定全域角色（kind 見 GLOBAL_KINDS；kind 空字串＝取消）。alias 是房裡 @ 它的另一個叫法。"""
        if actor != USER:
            raise RoomError(tr("只有使用者能指定全域角色"), 403)
        if kind and kind not in GLOBAL_KINDS:
            raise RoomError(tr("沒有這種全域角色：{0}（有：{1}）", kind, tr('、').join(GLOBAL_KINDS)))
        with self.cond:
            agent = self._agent(session)
            found = self._globals()
            if not kind:
                old = found.pop(session, None)
                before = agent.pop("name_before_role", "")
                if old and before and agent["name"] == old.get("alias"):
                    # 卸下角色就把叫法讓出來（下一個接這個角色的要用），名字回到當上之前的
                    try:
                        self._check_name_free(before, session)
                        agent["name"] = before
                    except RoomError:
                        agent["name"] = session[:8]
                self._commit()
                return {"session": session, "removed": True}
            alias = alias.strip() or self.role_titles().get(kind, "")
            replaced = []
            for sid, g in list(found.items()):
                if sid != session and alias and alias == g.get("alias"):
                    if g.get("kind") != kind:
                        holder = self.state["agents"].get(sid, {}).get("name", sid)
                        raise RoomError(tr("叫法「{0}」是 {1} 的另一個職位在用，給新的換一個 --alias", alias, holder))
                    # 同一個職位、同一個叫法：就是換人。一行完成，舊的卸下（名字回到當上之前的）
                    replaced.append(self.state["agents"].get(sid, {}).get("name", sid))
                    found.pop(sid, None)
                    old_agent = self.state["agents"].get(sid)
                    before = old_agent.pop("name_before_role", "") if old_agent else ""
                    if old_agent and before and old_agent["name"] == alias:
                        try:
                            self._check_name_free(before, sid)
                            old_agent["name"] = before
                        except RoomError:
                            old_agent["name"] = sid[:8]
            if alias:
                # 職位叫法和現任的名字分開，「改職位」跟「改名」各管各的；
                # @叫法、@名字 都找得到它，房裡發言標「名字（叫法）」，別人分得出是同一個
                self._check_name_free(alias, session)
            if session not in found:
                # 從現在起才算：以前各房的事件不補給新的全域角色
                for room_id, rows in self.events.items():
                    agent["cursor"][room_id] = max(agent["cursor"].get(room_id, 0), len(rows))
            found[session] = {"kind": kind, "alias": alias}
            if alias:
                self.state.setdefault("role_titles", {})[kind] = alias     # 職位叫法跟著最後指定的走
            self._adopt_desks()
            self._commit()
            return {"session": session, "name": agent["name"], **found[session], **({"replaced": replaced} if replaced else {})}

    # ── 遠端鑰匙：從網路連進來的請求靠它決定身分（本機的入口不用）──────────

    def issue_key(self, actor, identity, label=""):
        """發一把鑰匙給某個身分（使用者，或已登記的 agent／全域角色）。只存雜湊；原文只在這次回傳。"""
        if actor != USER:
            raise RoomError(tr("只有使用者能發鑰匙"), 403)
        with self.cond:
            if identity != USER:
                self._agent(identity)
            token = secrets.token_urlsafe(32)
            self.state.setdefault("keys", {})[hashlib.sha256(token.encode()).hexdigest()] = {
                "identity": identity, "label": label, "created": _now()}
            self._commit()
            return {"identity": identity, "name": self.name_of(identity), "key": token}

    def revoke_keys(self, actor, identity):
        if actor != USER:
            raise RoomError(tr("只有使用者能收回鑰匙"), 403)
        with self.cond:
            keys = self.state.setdefault("keys", {})
            gone = [h for h, k in keys.items() if k["identity"] == identity]
            for h in gone:
                del keys[h]
            self._commit()
            return {"identity": identity, "revoked": len(gone)}

    def add_pubkey(self, actor, identity, text, label=""):
        """登記一把 Ed25519 公鑰給某個身分（簽章認證用，見 rooms/sigauth.py）。只有使用者能做，而且只在本機。"""
        from rooms import sigauth
        if actor != USER:
            raise RoomError(tr("只有使用者能登記公鑰"), 403)
        stored = sigauth.parse_public_key(text)
        with self.cond:
            if identity != USER:
                self._agent(identity)
            rows = self.state.setdefault("pubkeys", {}).setdefault(identity, [])
            if not any(r["key"] == stored for r in rows):
                rows.append({"key": stored, "label": label, "created": _now()})
                self._commit()
            return {"identity": identity, "name": self.name_of(identity), "fingerprint": sigauth.fingerprint(stored)}

    def revoke_pubkeys(self, actor, identity):
        if actor != USER:
            raise RoomError(tr("只有使用者能收回公鑰"), 403)
        with self.cond:
            gone = self.state.setdefault("pubkeys", {}).pop(identity, [])
            if gone:
                self._commit()
            return {"identity": identity, "revoked": len(gone)}

    def pubkeys_for(self, identity):
        return [r["key"] for r in self.state.get("pubkeys", {}).get(identity, [])]

    QUOTE_WINDOW = 600          # 引用的時間跟紀錄差這麼多秒內才算同一句
    QUOTE_MIN = 4               # 引文至少幾個字（太短的片段到處都對得上）

    QUOTES_MAX = 20             # 一則訊息最多附幾句原話

    @staticmethod
    def _relayed(text):
        """對話紀錄裡「使用者」那一欄其實不是使用者開口的（別的 agent 轉來的、房間送進去的，見 identity.relay_marks）。
        原話查核和主持申請都不算。"""
        heads, anywhere = relay_marks()
        text = str(text or "")
        return text.lstrip().startswith(heads) or any(x in text for x in anywhere)

    def _user_words(self, session=""):
        """使用者說過的每一句，照時間排：對話紀錄（turns，含遠端 agent 上傳的）、每間房和每個私訊頻道裡他發的。
        session 有給就只要那個對話的（它的紀錄加上它的私訊頻道）。
        kind：conversation、uploaded（遠端 agent 自己傳上來的，這台沒有驗過）、room、dm；place：哪個對話或哪間房。"""
        rows = []
        for path in self._turn_files():
            kind = "uploaded" if path.parent.parent.name == "turns-remote" else "conversation"
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    place = str(row.get("session", ""))
                    if row.get("who") != "user" or not place.startswith(session) or self._relayed(row.get("text")):
                        continue
                    try:
                        moment = datetime.datetime.strptime(row["at"], "%Y-%m-%dT%H:%M:%S%z")
                    except (KeyError, ValueError):
                        continue
                    rows.append({"_t": moment, "at": row["at"], "text": str(row.get("text", "")), "kind": kind, "place": place})
        with self.cond:
            # 私訊等於直接打進它的視窗，但 hook 看到的是房間送進去的、不會記成使用者開口：從頻道裡找
            for room_id, events in self.events.items():
                dm = (self.state["rooms"].get(room_id) or {}).get("dm")
                if session and not (dm and dm.startswith(session)):
                    continue
                for e in events:
                    # 記事本轉給看板管理者的是草稿，不是對誰說的話；從別間房傳來的那份跟原本那則重複
                    # typed 是 hook 從視窗抄進私訊的一份：原話以對話紀錄（turns）為準，不讓這個入口變成另一個來源
                    if e["type"] != "post" or e["from"] != USER or e.get("notebook") or e.get("typed") or e.get("via") in self.state["rooms"]:
                        continue
                    rows.append({"_t": datetime.datetime.fromisoformat(e["at"]), "at": e["at"], "text": e["text"],
                                 "kind": "dm" if dm else "room", "place": room_id, "seq": e["seq"],
                                 **({"via": e["via"]} if e.get("via") else {})})
        rows.sort(key=lambda r: r["_t"])
        return rows

    def _match_quote(self, rows, text, at=""):
        """rows 裡逐字含這句的那一句（空白不計，不用相似句猜）。有給時間：前後 QUOTE_WINDOW 秒內最接近的；沒給：最近說的。沒有回 None。"""
        want = squash(text)
        short = len(want) < self.QUOTE_MIN
        if short and not str(at or "").strip():
            # 一兩個字的回答（好、要、做）到處都對得上：要附他說的時間，而且整句就是這幾個字才算（2027-01-02）
            raise RoomError(tr("引文不到 {0} 個字：要附他說這句的時間（例如 2027-01-02T05:03），整句就是這幾個字才算", self.QUOTE_MIN))
        if not want:
            raise RoomError(tr("引文是空的"))
        found = [r for r in rows if (squash(r["text"]) == want if short else want in squash(r["text"]))]
        if not str(at or "").strip():
            return found[-1] if found else None
        try:
            t = datetime.datetime.fromisoformat(str(at).strip().replace(" ", "T"))
        except ValueError:
            raise RoomError(tr("時間看不懂，用 2026-12-12T00:50 這種格式"))
        # 沒寫時區：照紀錄上寫的當地時間比（核心常跑在 UTC 的容器裡，不能用容器的時區）
        gap = lambda r: abs(((r["_t"].replace(tzinfo=None) if t.tzinfo is None else r["_t"]) - t).total_seconds())
        near = [r for r in found if gap(r) <= self.QUOTE_WINDOW]
        return min(near, key=gap) if near else None

    def verify_quote(self, actor, session, at, text):
        """原話查核：轉述「使用者說過某句話」的人附上引文，任何已登入的成員都能來問；對話 id、時間選填，給了就只在那裡找。
        引文要逐字出現在使用者的某一句裡（空白不計），範圍見 _user_words（對話紀錄要開 ROOMS_RECORD_TURNS 才有）。
        查到就回在哪裡、什麼時候，加上之後他在同一個地方又開口幾次（只給次數和最後時間，不給內容）。
        那一句的全文只給本來就看得到的人，或講得出是哪個對話、什麼時候的人：只憑一小段就給全文，等於能拿短句去撈別人的私訊。
        對不上就回查無。每次查核編號、記在 <data>/quote_checks.jsonl。"""
        session = (session or "").strip()
        if session and len(session) < 8:
            raise RoomError(tr("對話 id 至少要前 8 碼"))
        rows = self._user_words(session)
        hit = self._match_quote(rows, text, at)
        with self.cond:
            check_id = self.state.get("quote_checks", 0) + 1
            self.state["quote_checks"] = check_id
            self._commit()
        result = {"check": check_id, "found": hit is not None}
        if hit:
            later = [r for r in rows if r["place"] == hit["place"] and r["_t"] > hit["_t"]]
            result.update({"kind": hit["kind"], "place": hit["place"], "at": hit["at"], "speaker": USER_NAME,
                           "later_count": len(later), "later_last_at": later[-1]["at"] if later else None})
            result.update({k: hit[k] for k in ("seq", "via") if k in hit})
            if hit["kind"] in ("room", "dm"):
                with self.cond:
                    seen = self._can_see(actor, hit["place"])
            else:
                result["name"] = self.name_of(hit["place"])
                seen = actor in (USER, hit["place"])
            if seen or (session and at):
                result["text"] = hit["text"]
                if len(squash(hit["text"])) < self.QUOTE_MIN and hit.get("seq"):
                    # 短回答光看那幾個字不知道在答什麼：附上同一個地方前一則別人說的（他回的是這個）
                    with self.cond:
                        before = [e for e in self.events.get(hit["place"], []) if e["type"] == "post"
                                  and e["seq"] < hit["seq"] and e["from"] != USER]
                    if before:
                        result["asked"] = {"seq": before[-1]["seq"], "from": before[-1].get("from_name", ""),
                                           "text": before[-1].get("text", "")[:400]}
        log = {"check": check_id, "at": _now(), "by": actor, "session": session, "asked_at": str(at or ""),
               "quote": text[:200], "found": result["found"], "matched_at": hit["at"] if hit else None}
        with open(self.data / "quote_checks.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(log, ensure_ascii=False) + "\n")
        return result

    def _keep_quotes(self, actor, room_id, quotes):
        """遠端成員轉述時附的原話帶了 said_at（使用者在它那邊說這句的時間）：先存進它的原話紀錄，再照常比對。
        原本要它另外打一次 /api/turns，漏了就查無。本機成員的原話由 hook 記，帶了也不寫。"""
        if not isinstance(quotes, list) or len(quotes) > self.QUOTES_MAX or not self._is_remote(actor):
            return quotes
        import hashlib
        with self.cond:
            self._require_see(actor, room_id)
        kept = []
        for q in quotes:
            text, said_at = (str(q.get(k) or "").strip() for k in ("text", "said_at")) if isinstance(q, dict) else ("", "")
            if said_at and len(squash(text)) >= self.QUOTE_MIN:          # 太短的下一步會擋，不先存
                key = hashlib.sha256("\0".join((actor, text, said_at)).encode("utf-8")).hexdigest()
                self.turn_put(actor, text, said_at, msg_id=key, who="user")
                q = {k: v for k, v in q.items() if k != "at"}          # 紀錄上的時間是核心收到的時間，拿說的時間去比會對不上
            kept.append(q)
        return kept

    def mark_quotes(self, quotes):
        """發言附的使用者原話，逐句比對後記在那則訊息上：[{"text", "found", "kind", "place", "at", …}]。
        quotes 每一項是一句，或 {"text", "at", "hs"}（遠端成員另外可帶 said_at，見 _keep_quotes）。hs 是主機那邊在這裡查無之後用 HS 查到的 {"provider", "at"}：
        核心碰不到 HS 的資料庫，只照收並標明是 HS 查到的；這裡自己查得到的以這裡為準。"""
        if not quotes:
            return []
        if not isinstance(quotes, list) or len(quotes) > self.QUOTES_MAX:
            raise RoomError(tr("原話要一句一項，一則最多 {0} 句", self.QUOTES_MAX))
        rows, marks = self._user_words(), []
        for q in quotes:
            q = q if isinstance(q, dict) else {"text": q}
            text = str(q.get("text") or "").strip()
            hit = self._match_quote(rows, text, q.get("at"))
            mark = {"text": text, "found": hit is not None}
            if hit:
                mark.update({k: hit[k] for k in ("kind", "place", "at", "seq", "via") if k in hit})
                if hit["kind"] in ("conversation", "uploaded"):
                    mark["name"] = self.name_of(hit["place"])
            elif isinstance(q.get("hs"), dict) and q["hs"].get("provider"):
                mark.update(found=True, kind="hs", place=str(q["hs"]["provider"])[:40], at=str(q["hs"].get("at") or "")[:40])
            marks.append(mark)
        return marks

    HOST_MAX_AGE = 3600         # 成員申請上任／卸任：附的原話要是使用者這麼多秒內說的

    HOST_CONTEXT = 4            # 判官看原話時，一併附上那句之前幾則（「回去當主持」這類要靠前文才懂）

    def _recent_user_words(self, session, quote):
        """使用者最近 HOST_MAX_AGE 秒內、含這段原話（空白不計）的一句：先找他跟 session 自己的對話，
        再找他在任何一間房裡的發言。回 {"where", "said", "at", "source", "context"}，最新的那句；找不到回 None。
        context 是那句之前 HOST_CONTEXT 則 [(誰, 說了什麼)]：對話裡的是使用者和這個 agent 一來一往，房間裡的是那間房的發言。"""
        norm = lambda t: re.sub(r"\s+", "", t or "")
        want = norm(quote)
        now = datetime.datetime.now(datetime.timezone.utc)
        found = []
        convo = []
        for path in self._turn_files():
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    text = str(row.get("text", ""))
                    if row.get("who") not in ("user", "agent") or row.get("session") != session \
                            or (row.get("who") == "user" and self._relayed(text)):
                        continue
                    try:
                        row["_t"] = datetime.datetime.strptime(row["at"], "%Y-%m-%dT%H:%M:%S%z")
                    except (KeyError, ValueError):
                        continue
                    convo.append(row)
        convo.sort(key=lambda r: r["_t"])
        me = self.name_of(session)
        for i, row in enumerate(convo):
            text = str(row.get("text", ""))
            if row["who"] == "user" and want in norm(text) and 0 <= (now - row["_t"]).total_seconds() <= self.HOST_MAX_AGE:
                before = [(USER_NAME if r["who"] == "user" else me, str(r.get("text", ""))[:400])
                          for r in convo[max(0, i - self.HOST_CONTEXT):i]]
                found.append({"t": row["_t"], "at": row["at"], "said": text, "context": before,
                              "source": "uploaded" if row.get("source") == "uploaded" else "conversation",
                              "where": f"跟「{me}」的對話裡"})     # i18n-skip：給判官的題目，中文驗過的
        with self.cond:
            for rid, events in self.events.items():
                if (self.state["rooms"].get(rid) or {}).get("dm") not in (None, session):
                    continue                      # 跟別的成員的私訊：不能拿來當他的原話，也不能讓他試出內容
                posts = [e for e in events if e["type"] == "post"]
                for i, e in enumerate(posts):
                    # 記事本轉給看板管理者的那則是使用者的草稿，不是對誰說的話，不能拿來當原話
                    if e["from"] != USER or e.get("notebook") or want not in norm(e.get("text")):
                        continue
                    t = datetime.datetime.fromisoformat(e["at"])
                    if 0 <= (now - t).total_seconds() <= self.HOST_MAX_AGE:
                        name = self.state["rooms"].get(rid, {}).get("name", rid)
                        before = [(p["from_name"], p["text"][:400]) for p in posts[max(0, i - self.HOST_CONTEXT):i]]
                        found.append({"t": t, "at": e["at"], "said": e["text"], "source": f"{rid}#{e['seq']}",
                                      "context": before, "where": f"房間「{name}」（{rid}）裡"})     # i18n-skip：給判官的題目，中文驗過的
        if not found:
            return None
        hit = max(found, key=lambda f: f["t"])
        hit.pop("t")
        return hit

    def host_request(self, actor, room_id, quote, take=True):
        """成員自己上任（take）或卸任某間房的負責人，要附使用者的原話。

        上任：那間現在要是使用者負責的（已經有別的 agent 負責就直接擋，告訴他是誰）。
        卸任：他要是那間的負責人。
        兩種都要：原話是使用者 HOST_MAX_AGE 內說的（他跟這個成員的對話，或任何一間房裡的發言），
        而且判官判這段話的意思就是要他上任／卸任這間。判官叫不到就擋。
        使用者或全域角色不用走這條，直接 set_owner。每次申請記在 <data>/host_requests.jsonl。"""
        quote = (quote or "").strip()
        with self.cond:
            if actor == USER or self._admin(actor):
                return self.set_owner(actor, room_id, actor if take else USER)
            me = self._agent(actor)
            room = self._plain_room(room_id)
            if room.get("desk"):
                raise RoomError(tr("專屬管道的負責人跟著全域角色走，不能申請"))
            owner = room["owner"]
            if take and owner == actor:
                raise RoomError(tr("你已經是 {0} 的{1}", room_id, owner_label()))
            if take and owner != USER:
                raise RoomError(tr("{0} 已經由 {1} 負責；要換人只能由 {2} 或全域角色換", room_id, self.name_of(owner), USER_NAME), 409)
            if not take and owner != actor:
                raise RoomError(tr("你不是 {0} 的{1}（現在是 {2}）", room_id, owner_label(), self.name_of(owner)), 409)
            hosting = [f"房間「{r['name']}」（{rid}）" for rid, r in self.state["rooms"].items()     # i18n-skip
                       if r.get("owner") == actor and not r.get("desk") and not r.get("dm")]
            name, room_name = me["name"], room["name"]
        log = {"at": _now(), "by": actor, "room_id": room_id, "take": take, "quote": quote[:200]}

        def refuse(msg, status, **more):
            log.update(ok=False, reason=msg, **more)
            with open(self.data / "host_requests.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps(log, ensure_ascii=False) + "\n")
            raise RoomError(msg, status)

        if len(re.sub(r"\s+", "", quote)) < self.QUOTE_MIN:
            refuse(tr("要附 {0} 的原話（逐字，至少 {1} 個字）", USER_NAME, self.QUOTE_MIN), 400)
        hit = self._recent_user_words(actor, quote)
        if not hit:
            refuse(tr("查不到 {0} 在 {1} 分鐘內說過這句（找的是他跟你的對話、和各房間裡他的發言）；"
                   "沒有他的原話就不能自己{2}，請 {3} 直接換", USER_NAME, self.HOST_MAX_AGE // 60, tr('上任') if take else tr('卸任'), USER_NAME), 403)
        state = judge.host_state(USER_NAME, name, hit["where"], hit["said"][:1200], tr("、").join(hosting), hit.get("context"))
        prob, err = judge.host(str(self.data / "judge.jsonl"), state, name, room_name, room_id, take)
        log.update(source=hit["source"], said_at=hit["at"], prob=prob)
        if prob is None:
            refuse(tr("判官現在叫不到（{0}），先擋下；稍後再試，或請 {1} 直接換", err, USER_NAME), 503)
        if prob < judge.HOST_THRESHOLD:
            refuse(tr("判官判 {0} 這句不是要你{1} {2} 的{3}（{4:.2f}），擋下", USER_NAME, tr('當') if take else tr('卸下'), room_id, owner_label(), prob), 403)
        with self.cond:
            room = self._room(room_id)
            if (take and room["owner"] != USER) or (not take and room["owner"] != actor):
                refuse(tr("{0} 的{1}剛剛換成 {2}，這次申請不算", room_id, owner_label(), self.name_of(room['owner'])), 409)
            proof = {"quote": {"source": hit["source"], "at": hit["at"], "prob": round(prob, 2)}}
            self._assign_owner(actor, room_id, actor if take else USER, **proof)
            log.update(ok=True)
            with open(self.data / "host_requests.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps(log, ensure_ascii=False) + "\n")
            self._commit()
            return self._room_view(room_id)

    SPAWN_STALE = 900           # 轉送程式領走一筆開成員申請後這麼久沒回報，當成中途斷了（不重開，告訴申請的人）

    def _spawn_log(self, row):
        with open(self.data / "spawn_requests.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": _now(), **row}, ensure_ascii=False) + "\n")

    def spawn_request(self, actor, room_id, name, role, text, quote, account="", model="", tool_id="", relay=""):
        """雲端成員（用鑰匙或簽章連進來的，或由本機轉送程式代收代送的，例如只能從 Slack 找的）申請開新成員。
        本機的 Claude／Codex 照舊直接 room spawn，不走這條（設計見 docs/remote-spawn.md）。

        核心只判准不准：申請的人要是那間房的負責人或全域角色（職位要准開成員；不是它的專屬管道還要准跨房傳訊），
        附的原話要是使用者 HOST_MAX_AGE 內說的（它跟使用者的對話，含它自己上傳的；或任何一間房裡使用者的發言），
        判官判這句是要它開這個成員做這件事。准了記成一筆待開的申請，由本機轉送程式領走、用 room spawn 同一套代開
        （核心可能跑在容器裡，碰不到帳號和對話）。每次申請記在 <data>/spawn_requests.jsonl；過了權限那關的，准或擋都在房裡記一筆。"""
        quote, name, role, text = (str(v or "").strip() for v in (quote, name, role, text))
        account, model, tool_id = (str(v or "").strip() for v in (account, model, tool_id))
        log = {"by": actor, "room_id": room_id, "name": name, "quote": quote[:200], "relay": relay or None}
        with self.cond:
            me = self._agent(actor) if actor != USER else None
            if not me or not (self._is_remote(actor) or relay):
                raise RoomError(tr("這條是給連不到這台電腦的雲端成員用的；本機的成員直接用 room spawn 開"), 403)
            room = self._room(room_id)
            if room["owner"] != actor and actor not in self._globals():
                self._spawn_log({**log, "ok": False, "reason": tr("不是負責人")})
                raise RoomError(tr("只有 {0} 的{1}或全域角色能開新成員（現在是 {2}）", room_id, owner_label(), self.name_of(room['owner'])), 403)
            self._require_perm(actor, "spawn")
            if room.get("desk") != actor:
                self._require_perm(actor, "cross_room")
            if not name or not role or not text:
                raise RoomError(tr("要寫新成員的名字（name）、它在做什麼（role）、派工內容（text）"))
            self._check_name_free(name, None)
            repo = None
            if tool_id:
                tool = self.state.get("tools", {}).get(tool_id)
                if not tool or room_id not in tool.get("rooms", []) or not tool.get("repo"):
                    raise RoomError(tr("{0} 沒有接上 {1}，或它沒登記 repo（room tools 看這間接了哪些）", room_id, tool_id))
                repo = tool["repo"]
            hosting = (f"房間「{room['name']}」（{room_id}）的{owner_label()}" if room["owner"] == actor else     # i18n-skip
                       f"全域角色「{self.role_titles().get(self._globals()[actor]['kind'], '')}」")     # i18n-skip
            me_name, room_name = me["name"], room["name"]
            titles = self.role_titles()
            mine = (self._globals().get(actor) or {}).get("kind")
            holders = {g["kind"]: self.name_of(s) for s, g in self._globals().items()}
            others = [f"「{t}」" + (f"（現任：{holders[k]}）" if holders.get(k) and holders[k] != t else "")     # i18n-skip
                      for k, t in titles.items() if k != mine]

        def refuse(msg, status, **more):
            log.update(ok=False, reason=msg, **more)
            self._spawn_log(log)
            with self.cond:
                self._emit(room_id, "notice", actor, text=tr("申請開新成員「{0}」被擋下：{1}", name, msg), spawn_refused=True,
                           **({"quote": more["quote_proof"]} if more.get("quote_proof") else {}))
                self._commit()
            raise RoomError(msg, status)

        if len(re.sub(r"\s+", "", quote)) < self.QUOTE_MIN:
            refuse(tr("要附 {0} 叫你開這個成員的原話（逐字，至少 {1} 個字）", USER_NAME, self.QUOTE_MIN), 400)
        hit = self._recent_user_words(actor, quote)
        if not hit:
            refuse(tr("查不到 {0} 在 {1} 分鐘內說過這句（找的是你上傳的對話原文、和各房間裡他的發言）；"
                   "先把他的話上傳，或請 {2} 在房裡講", USER_NAME, self.HOST_MAX_AGE // 60, USER_NAME), 403)
        state = judge.spawn_state(USER_NAME, me_name, room_name, room_id, hit["where"], hit["said"][:1200],
                                  name, role, text, hit.get("context"), seat=hosting, others=others)
        prob, err = judge.spawn(str(self.data / "judge.jsonl"), state, me_name, room_id)
        proof = {"source": hit["source"], "at": hit["at"], "prob": None if prob is None else round(prob, 2)}
        log.update(source=hit["source"], said_at=hit["at"], prob=prob)
        if prob is None:
            refuse(tr("判官現在叫不到（{0}），先擋下；稍後再試，或請 {1} 開", err, USER_NAME), 503, quote_proof=proof)
        if prob < judge.SPAWN_THRESHOLD:
            refuse(tr("判官判 {0} 這句不是要你開這個成員做這件事（{1:.2f}）", USER_NAME, prob), 403, quote_proof=proof)
        with self.cond:
            room = self._room(room_id)
            if room["owner"] != actor and actor not in self._globals():
                refuse(tr("{0} 的{1}剛剛換成 {2}，這次申請不算", room_id, owner_label(), self.name_of(room['owner'])), 409)
            rid = f"S{self.state.get('spawn_seq', 0) + 1}"
            self.state["spawn_seq"] = int(rid[1:])
            req = {"id": rid, "room_id": room_id, "by": actor, "name": name, "role": role, "text": text,
                   "account": account or None, "model": model or None, "tool_id": tool_id or None, "repo": repo,
                   "quote": proof, "status": "approved", "at": _now()}
            self.state.setdefault("spawn_requests", {})[rid] = req
            src = tr("對方上傳的紀錄") if hit["source"] == "uploaded" else tr("對話紀錄") if hit["source"] == "conversation" else tr("房間 {0}", hit['source'])
            self._emit(room_id, "notice", actor, spawn_request=rid, quote=proof,
                       text=tr("申請開新成員「{0}」（{1}）：憑 {2} 的原話〔{3}〕，判官 {4}，通過，"
                            "等本機的轉送程式代開（{5}）", name, role, USER_NAME, src, proof['prob'], rid))
            log.update(ok=True, request=rid)
            self._spawn_log(log)
            self._commit()
            return dict(req)

    def spawn_claim(self):
        """本機轉送程式領一筆准了、還沒開的申請（領走就改成 spawning，同一筆不會開兩次）；沒有回 None。
        領走後 SPAWN_STALE 秒還沒回報的當成中途斷了：不重開（可能其實開好了），標失敗並告訴申請的人去看房裡成員。"""
        with self.cond:
            reqs = self.state.get("spawn_requests", {})
            now = time.time()
            expired = False
            for req in reqs.values():
                if req["status"] == "spawning" and now - req.get("claimed", now) > self.SPAWN_STALE:
                    expired = True
                    self._spawn_finish(req, False, tr("轉送程式領走後沒有回報，可能中途斷了；不自動重開，先用 room who 看成員開出來了沒"))
            pick = next((r for r in reqs.values() if r["status"] == "approved"), None)
            if pick:
                pick.update(status="spawning", claimed=now)
            if pick or expired:
                self._commit()
            return dict(pick) if pick else None

    def spawn_done(self, req_id, ok, detail="", session="", account=""):
        """轉送程式回報代開的結果：在房裡記一筆、叫醒申請的人（它要知道開好了沒）。"""
        with self.cond:
            req = self.state.get("spawn_requests", {}).get(req_id)
            if not req:
                raise RoomError(tr("沒有這筆開成員申請：{0}", req_id), 404)
            if req["status"] != "spawning":
                raise RoomError(tr("{0} 現在是 {1}，不是代開中", req_id, req['status']), 409)
            req.update(session=session or None, account=account or None)
            event = self._spawn_finish(req, bool(ok), str(detail or "")[:1500])
            self._commit()
            return event

    def _spawn_finish(self, req, ok, detail):
        req.update(status="done" if ok else "failed", done=_now(), detail=detail)
        self._spawn_log({"request": req["id"], "by": req["by"], "room_id": req["room_id"], "ok": ok, "detail": detail,
                         "session": req.get("session")})
        text = (tr("已替 {0} 開好新成員「{1}」", self.name_of(req['by']), req['name']) + (tr("（帳號 {0}）", req['account']) if req.get("account") else "")
                if ok else tr("替 {0} 開新成員「{1}」沒開成", self.name_of(req['by']), req['name'])) + (tr("：{0}", detail) if detail else "")
        wake = [req["by"]] if req["by"] in self.state["agents"] else []
        return self._emit(req["room_id"], "notice", "", from_name=tr("房間"), text=tr("{0}（{1}）", text, req['id']),
                          spawn_request=req["id"], about=req["by"], wake=wake)

    def identity_for_key(self, token):
        """鑰匙 → 身分；對不上回 None。"""
        if not token:
            return None
        row = self.state.get("keys", {}).get(hashlib.sha256(token.encode()).hexdigest())
        return row["identity"] if row else None

    def resume(self, actor, room_id):
        """解除暫停（使用者、維修或負責人）：互相 @ 的計數歸零。"""
        with self.cond:
            if not self._is_room_owner(actor, room_id):
                raise RoomError(tr("只有使用者、維修或負責人能解除暫停"), 403)
            room = self._room(room_id)
            was = bool(room.get("paused"))
            room["hops"] = 0
            self._set_paused(actor, room_id, False)
            self._close_pause_threads(room_id, actor, tr("{0} 解除暫停", self.name_of(actor)))
            self._commit()
            return {"room_id": room_id, "resumed": was}

    def _owner_spoke(self, session):
        """使用者本人剛跟這個對話講話（私訊、在房裡叫它、打在它的視窗）：記下時間，朋友來信鎖住的工具也還給它。
        只有真的從頁面或視窗來的才叫到這裡，本機程式自報是使用者的不算。"""
        with self.cond:
            self._agent(session)["owner_at"] = time.time()
            if self.letters:
                return self.letters.owner_spoke(session)
            (self.data / "friends" / "turns" / f"{session}.guard").unlink(missing_ok=True)      # 朋友功能關掉之後留下的鎖
            return False

    def owner_typed(self, session):
        """視窗的 hook 認出這一輪是使用者打的字（只在本機）。"""
        return {"unlocked": self._owner_spoke(session)}

    def user_here(self, session):
        """使用者在某個成員自己的對話裡講話了：等同他在那個成員所在的房間，互相 @ 的計數歸零、暫停解除。
        也算「中間有別人的訊息」：這個成員叫醒自己的次數重算（使用者在它視窗裡一直跟它講話時，
        房間看不到，背景排程 @自己 會被當成空轉擋掉）。"""
        with self.cond:
            agent = self._agent(session)
            if agent.pop("self_wakes", None) is not None:
                self._commit()
            room = self.state["rooms"].get(agent.get("room_id") or "")
            if not room:
                return {}
            was_paused = bool(room.get("paused"))
            changed = was_paused or bool(room.get("hops"))
            room["hops"] = 0
            room["paused"] = False
            if was_paused:
                self._release_held(room["room_id"], USER)
            for thread in self.state["threads"].values():     # 只收掉「暫停」那條；@使用者的問題他還沒回
                if thread["room_id"] == room["room_id"] and thread["kind"] == "paused" and not thread.get("closed"):
                    thread.update(closed=_now(), closed_by=USER, note=tr("使用者在 {0} 的對話裡講話", agent['name']))
                    changed = True
            if changed:                   # 他每打一句都會來一次，大多沒有東西要改：不用整份重存、把所有等待的都叫醒
                self._commit()
            return {"room_id": room["room_id"], "resumed": was_paused}

    RELEASE_CLIP = 2000         # 補送時每則最多附幾個字（全文在房間紀錄）

    def _release_held(self, room_id, actor):
        """暫停解除：那段時間記下、沒叫醒人的訊息，補送給當時要叫醒的人。
        合成一則「補送」事件，叫醒的人是那些訊息原本要叫的人的聯集；已經補送過的（released_seq 之前）不再送。
        房間還在暫停就不送。"""
        room = self.state["rooms"][room_id]
        if room.get("paused"):
            return None
        done = room.get("released_seq", 0)
        held = [e for e in self.events.get(room_id, [])
                if e["seq"] > done and e.get("type") == "post" and e.get("held_wake")]
        if not held:
            return None
        wake = []
        for e in held:
            wake += [m for m in e["held_wake"] if m not in wake and m in self.state["agents"]]
        lines = []
        for e in held:
            text = e.get("text", "")
            if len(text) > self.RELEASE_CLIP:
                text = text[:self.RELEASE_CLIP] + tr("…（全文看房間紀錄 #{0}）", e['seq'])
            who = tr("、").join(self.name_of(m) for m in e["held_wake"])
            files = "".join(tr("\n〔附件〕{0}", f.get('name')) for f in e.get("files") or [])
            lines.append(tr("#{0} {1}（找 {2}）：{3}{4}", e['seq'], e['from_name'], who, text, files))
        room["released_seq"] = held[-1]["seq"]
        text = tr("房間恢復了。暫停的時候有這些訊息找過你們，當時沒叫醒，現在補送：\n") + "\n".join(lines)
        return self._emit(room_id, "released", actor, text=text, wake=wake, released=[e["seq"] for e in held])

    def _open_thread(self, room_id, whose, opener, text, kind, ref=None):
        # 同一個人、同一種、同一個來源只留一條，新的蓋舊的
        for thread in self.state["threads"].values():
            if (thread["room_id"] == room_id and thread["whose"] == whose and thread["kind"] == kind
                    and thread["from"] == opener and not thread.get("closed")
                    and (kind == "mention" or thread.get("ref") == ref)):
                thread.update(text=text, ref=ref, updated=_now())
                return thread
        thread_id = self._next("thread", "L")
        thread = {"id": thread_id, "room_id": room_id, "whose": whose, "from": opener, "kind": kind,
                  "text": text, "ref": ref, "opened": _now(), "closed": None,
                  "needs_user": whose == USER}
        self.state["threads"][thread_id] = thread
        return thread

    def _answered(self, room_id, session, note):
        """他在這間房有動作了（發言、領任務、交件），或離開了：等他回話的線頭關掉。"""
        for thread in self.state["threads"].values():
            if thread["room_id"] == room_id and thread["whose"] == session and not thread.get("closed") \
                    and thread["kind"] in ("mention", "paused"):
                thread["closed"] = _now()
                thread["closed_by"] = session
                thread["note"] = note

    def threads(self, actor, room_id, open_only=True):
        with self.cond:
            self._require_see(actor, room_id)
            return [t for t in self.state["threads"].values()
                    if t["room_id"] == room_id and (not open_only or not t.get("closed"))]

    def close_thread(self, actor, thread_id, note=""):
        with self.cond:
            thread = self.state["threads"].get(thread_id)
            if not thread:
                raise RoomError(tr("沒有這條線頭：{0}", thread_id), 404)
            self._require_see(actor, thread["room_id"])
            if actor not in (USER, thread["whose"], thread["from"]) and not self._admin(actor):
                raise RoomError(tr("只有等的人、開的人、使用者或全域角色能關這條線頭"), 403)
            thread["closed"] = _now()
            thread["closed_by"] = actor
            thread["note"] = note
            self._commit()
            return thread

    # ── 勿擾與監聽 ──────────────────────────────────────

    def set_dnd(self, actor, session, on):
        if not self._admin(actor) and actor != session:
            raise RoomError(tr("只有使用者、維修或本人能切勿擾"), 403)
        with self.cond:
            agent = self._agent(session)
            agent["dnd"] = bool(on)
            self._commit()
            return dict(agent)

    def set_wait_turn(self, actor, session, on):
        """按成員的「做事中先不打擾」：開了就不在它做事途中插話（Claude 不走 PostToolUse、Codex 不送 turn/steer），
        等那一輪結束再用新的一輪送。預設關＝照原設計做事途中就送進去。誰能切跟勿擾一樣：使用者、維修或本人。"""
        if not self._admin(actor) and actor != session:
            raise RoomError(tr("只有使用者、維修或本人能切「做事中先不打擾」"), 403)
        with self.cond:
            agent = self._agent(session)
            if on:
                agent["wait_turn"] = True
            else:
                agent.pop("wait_turn", None)
            self._commit()
            return dict(agent)

    # ── 立刻送 ──────────────────────────────────────────
    # 訊息平常等成員手上的指令跑完才進得去。使用者按「立刻送」：在成員身上記 now（要送到每間的第幾則），轉送程式在它
    # 做事途中聽到就當場送；送進去（游標推過）就清掉。送不了的由轉送程式寫回原因，畫面照實顯示，不讓人空等。

    def _now_block(self, session, agent):
        """這個成員為什麼不能立刻送；能的回空字串。只看它是怎麼開的，跟現在有沒有在忙無關。"""
        if agent["kind"] == "claude" and self._has_window(agent) and not self._has_shell(agent):
            return tr("它開著 Claude Code 視窗。視窗只有在你直接打字時，才會把跑到一半的指令移到背景；"
                      "房間送進去的訊息要等那個指令跑完。急的話，到它的視窗（或 Claude 的遠端操控）直接打字。") + \
                tr("關掉它、用房間的「開視窗」重開之後，就能立刻送。")
        if agent["kind"] == "codex":
            g = self._globals().get(session)
            allowed = perms.merged(self.state.get("role_perms"), g["kind"]) if g else None
            if allowed is not None and not allowed.get("edit"):
                return tr("它的職位不能改檔：插進正在跑的那一輪會沿用那一輪的權限，所以等那一輪跑完，用唯讀的新一輪送。")
        return ""

    def _now_view(self, session, agent):
        """畫面用：{can, why, asked}；不歸轉送程式送的（別家的雲端成員、下線或勿擾的）、關著視窗又沒在背景跑的 Claude 回 None，不顯示。"""
        up = time.time() - (agent.get("window_at") or 0) < ONLINE_SECONDS       # 有視窗，或房間正在背景替它跑一輪（私訊）
        if agent.get("off") or agent["dnd"] or not (agent["kind"] == "codex" or agent["kind"] == "claude" and (
                up or agent.get("settings") or (agent.get("headless") or {}).get("spawned"))):
            return None
        block, now = self._now_block(session, agent), agent.get("now") or {}
        return {"can": not block, "why": block or now.get("why", ""), "asked": bool(now) and not now.get("why")}

    def send_now(self, actor, session):
        """使用者按「立刻送」：還沒送到這個成員手上的訊息，不等它手上的指令跑完，現在就送。"""
        if actor != USER:
            raise RoomError(tr("只有{0}能按立刻送", USER_NAME), 403)
        with self.cond:
            agent = self._agent(session)
            view = self._now_view(session, agent)
            if not view:
                raise RoomError(tr("{0} 現在不能立刻送", agent["name"]))
            if not view["can"]:
                raise RoomError(view["why"])
            upto = {}
            for e in self.pending(session)[1]:
                if session in e.get("wake", ()):
                    upto[e["room_id"]] = max(upto.get(e["room_id"], 0), e["seq"])
            if not upto:
                return {"asked": False}             # 按下去之前剛好收到了
            agent["now"] = {"at": time.time(), "upto": upto}
            self._commit()
            return {"asked": True}

    def not_now(self, session, why):
        """轉送程式：這次立刻送不了（例如額度用完）。留下原因給畫面看，訊息照平常的時機送；使用者再按就再試。"""
        with self.cond:
            now = self._agent(session).get("now")
            if now:
                now["why"] = str(why or "")[:300]
                self._commit()

    def _received(self, agent, room_id, seq):
        """游標推到 seq 之後（拿著鎖時呼叫）：立刻送的那幾則到了就清掉。"""
        now = agent.get("now")
        if now and now["upto"].get(room_id, seq + 1) <= seq:
            del now["upto"][room_id]
            if not now["upto"]:
                del agent["now"]

    QUEUED_LOOK = 60        # 每間房只看最近這麼多則有沒有人還沒收到

    def _queued(self, room_id):
        """最近的發言裡，叫醒了誰、但還沒送到他手上：[{seq, at, to: [session…]}]。只算會送到的人：在這間房、負責這間、或全域角色。"""
        rows, owner, agents, globals_ = [], self.state["rooms"][room_id].get("owner"), self.state["agents"], self._globals()
        for e in self.events.get(room_id, ())[-self.QUEUED_LOOK:]:
            if e["type"] != "post":
                continue
            to = [s for s in e.get("wake", ()) if s in agents and agents[s]["cursor"].get(room_id, 0) < e["seq"]
                  and (agents[s].get("room_id") == room_id or s == owner or s in globals_) and self._now_view(s, agents[s])]
            if to:
                rows.append({"seq": e["seq"], "at": e["at"], "to": to})
        return rows

    def shelve(self, actor, session, shelved):
        """收起來：使用者或維修整理下線的人，畫面上不再列在狀態列與 @ 名單；紀錄都留著。
        要收先得下線、也不能在房裡；他回到線上（自己回來或被叫回來）就自動拿出來。"""
        if not self._admin(actor):
            raise RoomError(tr("只有使用者或維修能整理"), 403)
        with self.cond:
            agent = self._agent(session)
            if shelved:
                if not agent.get("off"):
                    raise RoomError(tr("{0} 還沒下線，先下線再收", agent['name']))
                if agent.get("room_id"):
                    raise RoomError(tr("{0} 還在 {1}，先移出房間再收", agent['name'], agent['room_id']))
                if not agent.get("shelved"):
                    self._shelve_label(session, "shelved", actor)
                agent["shelved"] = {"at": time.time(), "by": actor}
            else:
                if agent.get("shelved"):
                    self._shelve_label(session, "unshelved", actor)
                agent.pop("shelved", None)
            self._commit()
            return {"session": session, "name": agent["name"], "shelved": bool(agent.get("shelved"))}

    def set_off(self, actor, session, on, reason=""):
        """下線：做完了、或視窗關了。下線的人不會被叫醒（不替他跑一輪、不花額度），訊息照留；
        回到線上時，留著的就一起補送。使用者、他所在房間的負責人、或本人可以切。

        別人（使用者、負責人）把他標回線上，就是要他沒開視窗也起來做事：記成 headless，
        轉送程式會在背景載入那個對話送進去。本人回來（使用者回到那個視窗打字）不算。"""
        with self.cond:
            agent = self._agent(session)
            room = self.state["rooms"].get(agent.get("room_id") or "")
            if not self._admin(actor) and actor != session and not (room and room["owner"] == actor):
                raise RoomError(tr("只有使用者、維修、房間負責人或本人能切下線"), 403)
            if on:
                agent.pop("headless", None)
            elif actor != session:
                agent["headless"] = {"at": time.time(), "by": actor}
            if bool(on) == bool(agent.get("off")):
                self._commit()
                return dict(agent)
            agent["off"] = {"at": time.time(), "by": actor, "reason": reason} if on else None
            if on:
                self._close_delivery_notes(session, tr("下線了，不用再送"))
            if not on:
                agent.pop("shelved", None)                # 回到線上就從收起來裡拿出來
                agent.pop("shelve_hint", None)
            if room:
                self._emit(room["room_id"], "off" if on else "on", session, by=actor, by_name=self.name_of(actor),
                           reason=reason)
            self._commit()
            return dict(agent)

    def pending(self, session):
        """還沒送給他的事件（不含他自己的）。勿擾中一律回空，紀錄留著等補送。"""
        agent = self._agent(session)
        room_id = agent.get("room_id")
        if agent["dnd"] or self.letters and self.letters.locked(session):
            return room_id, []            # 剛讀過朋友的信、使用者還沒跟它說話：房間的事也先留著，別在工具鎖住時叫它做
        rows = []
        if room_id:
            cursor = agent["cursor"].get(room_id, 0)
            rows = [e for e in self.events.get(room_id, []) if e["seq"] > cursor
                    and (e["from"] != session or session in e.get("wake", ()))]     # 自己的訊息只有 @自己 的才送
        if session in self._globals():
            # 全域角色不用待在房裡：別的房間裡找它的事件（被 @、暫停、送不到……）也算它的
            elsewhere = [rid for rid in self.events if rid != room_id]
        else:
            # 負責人暫時去了別間：他負責的那間裡叫他的事件照樣送到他手上（不貼進他人在的那間）
            elsewhere = [rid for rid, r in self.state["rooms"].items() if rid != room_id and
                         (r.get("owner") == session or self._guest(session, rid))]
        if elsewhere:
            for other in elsewhere:
                events = self.events.get(other, [])
                cursor = agent["cursor"].get(other, 0)
                rows += [e for e in events if e["seq"] > cursor and self._for_him(session, e)]
        return room_id, rows

    @staticmethod
    def _for_him(session, event):
        """這則是給他的：要叫醒他（wake），或不叫醒、只要他下次醒來時看得到（tell）。叫不叫醒只看 wake。"""
        return session in event.get("wake", ()) or session in event.get("tell", ())

    @classmethod
    def _fit(cls, session, rows, limit):
        """一次送不完時（例如剛進房、房裡已經有幾百則）：找他的事件一定送，其餘留最新的，
        前面省略的換成一則「還有幾則較早的紀錄」。依時間順序切會把派工埋在後面幾批，他回完第一批就說沒看到指派。
        省略的照樣看得到（read），游標照樣推到最後：不會一批一批補送舊的。"""
        if len(rows) <= limit:
            return rows
        keep = {e["seq"] for e in rows if cls._for_him(session, e)}
        for e in reversed(rows):
            if len(keep) >= limit - 1:
                break
            keep.add(e["seq"])
        kept = [e for e in rows if e["seq"] in keep]
        first = rows[0]
        note = {"type": "backlog", "room_id": first["room_id"], "seq": first["seq"], "at": first["at"], "from": "",
                "from_name": tr("房間"), "count": len(rows) - len(kept), "since": first["seq"] - 1}
        return [note] + kept

    def _advance(self, agent, rows):
        self._woken_by(agent, rows)
        for e in rows:
            agent["cursor"][e["room_id"]] = max(agent["cursor"].get(e["room_id"], 0), e["seq"])
            self._room_delivered(agent, e)
            self._dm_delivered(e["room_id"], e["seq"])
            self._received(agent, e["room_id"], e["seq"])
        if any(agent["session"] in e.get("wake", ()) for e in rows):
            self._overview_changed()  # 視窗 hook 直接收件，沒有另外一次 ack

    def listen(self, session, wait=50.0, limit=200, triggers_only=False, consume=True, heartbeat=True, now_only=False,
               dm_alone=False, letters=False):
        """長輪詢：有新事件就回，沒有就等到 wait 秒。

        triggers_only：只有出現「該叫醒他」的事件（event["wake"] 有他）才回，
          回的時候把累積的背景一起帶上；沒有就繼續等，背景留著不動。
        consume：回傳後游標前進（送出即算已讀）。轉送程式用 False，送成功再 ack。
        heartbeat：監聽本身就是心跳，畫面上的「在不在」看最後一次監聽的時間。
          轉送程式替 Codex 監聽時用 False，在不在由它另外回報。
        dm_alone：有使用者的私訊就先單獨回私訊，room_id 也寫私訊那間（遠端入口用）；房間的下一次再給。
        letters：它開著、閒著、工具擋得住，朋友來信可以交給它（見 rooms/friends/turn.py）。有信時回 letter: true，信要另外去拿。
        now_only：只等使用者按「立刻送」（成員正在跑一輪時，轉送程式用這個等）。回傳的 now 是有沒有按。
        """
        deadline = time.time() + max(0.0, min(wait, 55.0))
        with self.cond:
            self._agent(session)
            while True:
                agent = self.state["agents"][session]
                if heartbeat:
                    was_online = self._online(agent)
                    agent["listening_at"] = time.time()
                    if not was_online:
                        self._overview_changed()
                room_id, rows = self.pending(session)
                private = [e for e in rows if e.get("dm")] if dm_alone else []
                if private:
                    room_id, rows = private[0]["room_id"], private
                # 下線的人不叫醒：叫醒的事件留著，回到線上時才算數
                ready = rows and (not triggers_only or (not agent.get("off")
                                                        and any(session in e.get("wake", ()) for e in rows)))
                now = bool(agent.get("now")) and not agent["now"].get("why")
                ready = ready and (now or not now_only)
                if ready:
                    if consume:
                        self._advance(agent, rows[:limit] if len(rows) <= limit else rows)
                        if any(session in e.get("wake", ()) for e in rows):
                            self._close_delivery_notes(session, tr("自己來拿到了"))     # 視窗的 hook、遠端成員自己收
                    rows = self._fit(session, rows, limit)
                    if private:
                        self._dm_given[room_id] = rows[-1]["seq"]
                    self._save_listen(consume, heartbeat)
                    return {"room_id": room_id, "dnd": agent["dnd"], "off": agent.get("off"),
                            "headless": agent.get("headless"), "wait_turn": bool(agent.get("wait_turn")), "now": now, "events": rows,
                            **self._notice_context(session)}
                left = deadline - time.time()
                letter = False
                if letters and self.letters and session in self.letters and not agent.get("off") and not agent["dnd"]:
                    self.letters.asking(session, time.monotonic() + max(0, left))
                    letter = self.letters.waiting(session)
                if left <= 0 or letter:
                    # 只剩他自己的事件時推進游標，不然下次還會掃到它們
                    moved = False
                    if consume and not triggers_only and room_id and not agent["dnd"] and self.events.get(room_id) \
                            and not (self.letters and self.letters.locked(session)):
                        moved = agent["cursor"].get(room_id) != self.events[room_id][-1]["seq"]
                        agent["cursor"][room_id] = self.events[room_id][-1]["seq"]
                    self._save_listen(moved, heartbeat)
                    return {"room_id": room_id, "dnd": agent["dnd"], "off": agent.get("off"),
                            "headless": agent.get("headless"), "wait_turn": bool(agent.get("wait_turn")), "now": False, "events": [],
                            **({"letter": True} if letter else {})}
                self.cond.wait(left)

    def set_windows(self, sessions, windows=None, relayed=None, shells=None):
        """relayed：{session: "slack"／"fire"}，轉送程式替哪些雲端成員收訊息或叫醒它（設定只有它讀得到）；沒給就不改。
        shells：視窗包在輸入外殼裡的那些；沒給（舊版轉送程式）就當成都沒有。
        windows：真的有視窗開著的那些（sessions 另外含房間在背景替它跑著一輪的）；沒給（舊版轉送程式）就當成都是。
        轉送程式回報此刻有視窗開著的對話（本機才收）。不在名單上的就是沒開；轉送程式停了，記號過期也就不算。
        只記在記憶體：重啟核心後等下一次回報（最多 15 秒）。"""
        now, open_ = time.time(), set(sessions)
        real = open_ if windows is None else set(windows)
        with self.cond:
            changed = relayed is not None and relayed != self._dm_relays
            if changed:
                self._dm_relays = dict(relayed)
                if self.state.get("resident_relays") != self._dm_relays:
                    self.state["resident_relays"] = dict(relayed)       # 重啟後、下次回報前認得出哪個常駐是廠商的
                    self._save()
            for sid, agent in self.state["agents"].items():
                was = self._online(agent), self._has_window(agent), self._has_shell(agent)
                for key, on in (("window_at", sid in open_), ("open_at", sid in real), ("shell_at", sid in (shells or ()))):
                    if on:
                        agent[key] = now
                    else:
                        agent.pop(key, None)
                changed |= was != (self._online(agent), self._has_window(agent), self._has_shell(agent))
            if changed:
                self._overview_changed()
        return {"open": len(open_ & set(self.state["agents"]))}

    def touch(self, session, gone=False):
        """轉送程式確認 Codex 那邊找得到這個對話時，替它記一次心跳。
        gone：替 Claude 視窗等房間的 hook 發現視窗已經關了，馬上算不在線上（不用等心跳過期）。"""
        with self.cond:
            agent = self._agent(session)
            was_online = self._online(agent)
            agent["listening_at"] = 0 if gone else time.time()
            self._save()
            if was_online != self._online(agent):
                self._overview_changed()

    def ack(self, session, room_id, seq, turn=""):
        """轉送程式送成功後才把游標推到 seq。turn：送進哪一輪（Codex 的 turn id），成員對話的回答照它認。"""
        with self.cond:
            agent = self._agent(session)
            current = agent["cursor"].get(room_id, 0)
            agent["cursor"][room_id] = max(current, int(seq))
            self._received(agent, room_id, int(seq))
            self._woken_by(agent, self.events.get(room_id, ())[current:int(seq)])
            wake = next((e for e in reversed(self.events.get(room_id, ())[current:int(seq)])
                         if session in e.get("wake", ())), None)
            woken = wake is not None
            if woken:
                self._room_delivered(agent, wake, turn)
            elif turn and (agent.get("room_turn") or {}).get("room_id") == room_id and not agent["room_turn"]["turn"]:
                agent["room_turn"]["turn"] = turn
            if self._dm_delivered(room_id, int(seq), turn) or woken:
                self._overview_changed()
            self._save()
            return agent["cursor"][room_id]

    def rewind(self, actor, session, room_id, seq):
        """把游標倒回 seq（使用者或全域角色用）：轉送程式誤把沒跑成的一批記成送到時，讓那一批重送。"""
        if actor and not self._admin(actor):          # 沒帶身分＝本機的轉送程式（撞額度時倒回那一批）
            raise RoomError(tr("只有使用者或全域角色能倒回游標"), 403)
        with self.cond:
            agent = self._agent(session)
            agent["cursor"][room_id] = min(agent["cursor"].get(room_id, 0), int(seq))
            room = self.state["rooms"].get(room_id) or {}
            pending = agent.get("room_turn")
            if pending and pending["room_id"] == room_id and pending["seq"] > int(seq):
                agent.pop("room_turn")
            if room.get("dm"):                        # 那幾則要重送：不算送到了，也不等那一輪的回答
                room["dm_seen"] = min(room.get("dm_seen", 0), int(seq))
                room["dm_wait"] = [w for w in room.get("dm_wait") or [] if w["seq"] <= int(seq) or w.get("typed")]
            self._commit()
            return agent["cursor"][room_id]

    def _start_language(self, fresh):
        """介面語言：存過就用存的。第一次啟動照 ROOMS_LANG（安裝時寫的），沒有就照系統語系；
        加這個設定之前就有資料的，照舊用中文。存下來，之後在設定面板改。"""
        store = self.state.setdefault("settings", {})
        if not i18n.pick(store.get("language")):
            store["language"] = i18n.pick(os.environ.get("ROOMS_LANG")) or (i18n.default_language() if fresh else "zh")
        i18n.set_lang(store["language"])

    def language(self):
        return self.state["settings"]["language"]

    def set_language(self, actor, language):
        """畫面、指令、錯誤訊息和送給成員的規則用哪種語言（zh／en）；所有裝置共用一份，只有使用者能改。"""
        if actor != USER:
            raise RoomError(tr("只有使用者能改語言"), 403)
        if language not in i18n.LANGS:
            raise RoomError(tr("語言只有 {0}", tr('、').join(i18n.LANGS)))
        with self.cond:
            self.state["settings"]["language"] = language
            i18n.set_lang(language)
            self._commit()
        return language

    def member_layout(self):
        return self.state["settings"].get("member_layout", "spread")

    def set_member_layout(self, actor, layout):
        if actor != USER:
            raise RoomError(tr("只有使用者能改成員站位"), 403)
        if layout not in ("compact", "spread"):
            raise RoomError(tr("成員站位只有集中和分散"))
        with self.cond:
            if self.member_layout() != layout:
                self.state["settings"]["member_layout"] = layout
                self._commit()
        return layout

    CONTEXT_MODES = ("auto", "fixed")

    def context_settings(self):
        """使用者設的「成員上下文怎麼算」：mode（auto／fixed）、window（固定分母）、warn（幾 % 提醒負責人）。
        沒設的欄位不在裡面，轉送程式用環境變數的預設補。"""
        return dict(self.state.get("settings", {}).get("context") or {})

    def set_context_settings(self, actor, settings):
        """手機和電腦共用的一份，只有使用者能改；傳 null 或空欄位還原預設。"""
        if actor != USER:
            raise RoomError(tr("只有使用者能改上下文的算法"), 403)
        if settings is not None and not isinstance(settings, dict):
            raise RoomError(tr("上下文設定要是 {mode, window, warn}"))
        new = {}
        for key, value in (settings or {}).items():
            if value in (None, ""):
                continue
            if key == "mode":
                if value not in self.CONTEXT_MODES:
                    raise RoomError(tr("上下文怎麼算只有 auto（自動）和 fixed（固定分母）"))
            elif key == "window":
                if type(value) is not int or not 10_000 <= value <= 100_000_000:
                    raise RoomError(tr("固定分母請填 1 萬到 1 億之間的整數（token 數）"))
            elif key == "warn":
                if type(value) is not int or not 1 <= value <= 100:
                    raise RoomError(tr("提醒門檻請填 1 到 100 的整數（%）"))
            else:
                raise RoomError(tr("不認得的上下文設定：{0}", key))
            new[key] = value
        if new.get("mode") == "fixed" and "window" not in new:
            raise RoomError(tr("固定分母要同時填分母（token 數）"))
        with self.cond:
            store = self.state.setdefault("settings", {})
            if new:
                store["context"] = new
            else:
                store.pop("context", None)
            self._commit()
            return dict(new)

    KEEP_MEMBER_MESSAGES = 14

    def _keep_member_state(self, session):
        """給判官看的：這個成員最近在各房的往來（別人點名它的、它自己說的），舊到新。工作說明常只寫當下那一件，
        往來才看得出是一版一版收意見再改，還是派一次、交一次。拿著鎖時呼叫。"""
        agent = self.state["agents"][session]
        to, said = [], []
        for rows in self.events.values():
            for e in rows:
                if e.get("type") != "post":
                    continue
                if e.get("from") == session:
                    said.append(e)
                elif session in (e.get("mentions") or []):
                    to.append(e)
        speaker = lambda e: tr("使用者對它說") if e.get("from") == USER else tr("{0} 對它說", e.get("from_name") or self.name_of(e.get("from")))
        recent = sorted([(e.get("at", ""), speaker(e), e) for e in to] + [(e.get("at", ""), tr("它說"), e) for e in said],
                        key=lambda x: x[0])[-self.KEEP_MEMBER_MESSAGES:]
        lines = [tr("房間裡的 AI 成員「{0}」。它的工作說明：{1}", agent["name"], agent.get("role") or tr("（沒寫）")),
                 tr("它一共收到 {0} 則派給它的訊息、發了 {1} 則。最近的往來（舊到新）：", len(to), len(said))]
        lines += [f"［{who}］{str(e.get('text') or '')[:220]}" for _, who, e in recent]
        return "\n\n".join(lines[:2]) + "\n" + "\n".join(lines[2:])

    def context_alert(self, actor, session, percent, used=None, window=None, mode=None, warn=None):
        """成員的上下文快滿了（轉送程式量的）：在他的房裡記一筆、叫醒負責人，提醒開新成員接著做。每個成員只提醒一次。"""
        if actor and not self._admin(actor):
            raise RoomError(tr("只有本機的轉送程式、使用者或全域角色能發這個提醒"), 403)
        with self.cond:
            agent = self._agent(session)
            if not agent.get("room_id") or agent.get("ctx_alerted") or agent.get("off"):
                return None
            state = self._keep_member_state(session)
        # 先問判官：做得好不好是不是靠使用者的品味（得記得他的偏好）。判「是」就不提醒、讓它自己壓縮；判官叫不到也不提醒（見 judge.keep_member）
        probs, error = judge.keep_member(str(self.data / "judge.jsonl"), state) if judge.enabled() else (None, "judge off")
        with self.cond:
            agent = self._agent(session)
            room_id = agent.get("room_id")
            if not room_id or agent.get("ctx_alerted") or agent.get("off"):
                return None
            agent["ctx_alerted"] = int(percent)
            agent["ctx_judged"] = {"at": time.time(), "error": error} if error else {"at": time.time(), **{k: round(v, 3) for k, v in probs.items()}}
            if error or max(probs.values()) >= judge.THRESHOLD:
                self._commit()
                return None
            owner = self.state["rooms"][room_id].get("owner")
            detail = ""
            if type(used) is int and type(window) is int and window > 0:
                how = tr("固定分母") if mode == "fixed" else tr("自動算的分母")
                detail = tr("（{0}／{1}，{2}", _tokens_wan(used), _tokens_wan(window), how)
                detail += tr("，提醒門檻 {0}%）", warn) if type(warn) is int else tr("）")
            # 提醒寫明給誰：房裡每個成員都看得到這則，沒寫對象時，別的成員會當成自己的事去換人
            if owner and owner != USER and owner != session:
                text = tr("給主持 {3}：{0} 的上下文用到 {1}%{2}，再做下去會越來越貴、也容易忘前面的事："
                          "等它把手上這一段交完，開一個新成員從下一筆接著做（派工句寫清楚從第幾筆開始）。其他成員不用處理。",
                          agent['name'], int(percent), detail, self.name_of(owner))
            else:       # 主持是使用者、或沒有別的主持：只告訴使用者，要不要換人由他決定
                text = tr("給 {3}：{0} 的上下文用到 {1}%{2}。對話滿了會自己壓縮接著做；要不要換人由 {3} 決定，其他成員不要處理、不要替它開新成員。",
                          agent['name'], int(percent), detail, USER_NAME)
            event = self._emit(room_id, "notice", "", from_name=tr("房間"), text=text, about=session,
                               wake=[owner] if owner and owner != USER and owner != session else [])
            self._commit()
            return event

    def worktree_alert(self, actor, session, room_id, commits=0, files=(), folder="", branch=""):
        """開在獨立副本的成員被收了（下線、移出房間），副本還有沒合的東西（轉送程式在主機上看的，核心碰不到那個資料夾）：
        在它原本的房記一筆、叫醒負責人。只提醒，不刪東西。"""
        if actor and not self._admin(actor):
            raise RoomError(tr("只有本機的轉送程式、使用者或全域角色能發這個提醒"), 403)
        with self.cond:
            agent = self._agent(session)
            room = self._room(room_id)
            owner = room.get("owner")
            left = [tr("{0} 個 commit 還沒合回主線", int(commits))] if commits else []
            if files:
                left.append(tr("{0} 個檔還沒 commit（{1}）", len(files), tr("、").join(str(f) for f in files[:12])))
            text = tr("{0} 收了，但它的獨立副本還有沒合的東西：{1}。副本在 {2}（分支 {3}），沒有刪。"
                      "要的話用 `room merge {0}` 合回來；確定不要才用 `room merge {0} --discard` 丟掉。",
                      agent["name"], tr("、").join(left), folder, branch)
            event = self._emit(room_id, "notice", "", from_name=tr("房間"), text=text, about=session,
                               wake=[owner] if owner and owner not in (USER, session) else [])
            self._commit()
            return event

    # 轉送程式記這幾種＝這一批真的送進那個成員了（Codex turn/start、steer，背景 claude -p，Slack 發出或回了，
    # 網址成員處理完，使用者回到那個對話）。之前替它開的「送不到」提醒就算處理完了。
    DELIVERED = ("start", "steer", "typed", "turn", "slack_sent", "slack_replied", "fired_done", "online")

    def _close_delivery_notes(self, session, note, room_id=None):
        """「送不到」提醒沒有人會回話，要靠事情本身結束才關：之後送到了、他下線了（不用再送）、他離開那間房。"""
        for thread in self.state["threads"].values():
            if thread["kind"] == "delivery" and thread["from"] == session and not thread.get("closed") \
                    and (room_id is None or thread["room_id"] == room_id):
                thread.update(closed=_now(), closed_by=session, note=note)

    def record_delivery(self, session, action, detail="", light=False, notify=(), rooms=()):
        """每一次叫醒、插話、延後、擋下都記一筆；light=True 時在房間亮燈。

        notify：送不到時要讓誰知道（通常是找他的人）。會在房裡留一則「送不到」並叫醒這些人，
        不然找人的那一方只會以為對方沒回。
        rooms：送不到的那批訊息原本在哪幾間（負責人人在別間時，叫他的訊息在他負責的那間）；
        亮燈和「送不到」記在那幾間，不記進他人在的房。沒給就是他人在的那間。
        """
        with self.cond:
            agent = self._agent(session)
            row = {"at": _now(), "session": session, "name": agent["name"], "room_id": agent.get("room_id"),
                   "action": action, "detail": detail}
            with (self.data / "deliveries.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            agent["delivery"] = {"at": row["at"], "action": action, "detail": detail}
            if action in self.DELIVERED:
                self._close_delivery_notes(session, tr("之後送到了（{0}）", action))
            targets = [r for r in dict.fromkeys(rooms) if r in self.state["rooms"]] or \
                ([agent["room_id"]] if agent.get("room_id") else [])
            for k, rid in enumerate(targets):
                if light:
                    self._open_thread(rid, USER, session, tr("{0}：{1}", agent['name'], detail), "delivery", ref=action)
                if notify:
                    members = self._members(rid) + [self.state["rooms"][rid].get("owner")]
                    wake = [m for m in notify if m in members and m != session]
                    # 送不到多半是房間工具本身的問題，維修直接修（叫一次就好）；對方沒回（no_reply）是它自己的事、
                    # 等使用者按核准（needs_approval）只有他能處理，都不叫維修
                    for sid in self._woken_on("delivery") if k == 0 and action not in ("no_reply", "needs_approval") else ():
                        if sid != session and sid not in wake:
                            wake.append(sid)
                    self._emit(rid, "delivery", session, action=action, detail=detail, wake=wake)
                if action == "needs_approval":
                    self._push_user("dm", rid, session)      # 他多半在手機上等回答，不說的話它就一直停著
            self._commit()
            return row

    def deliveries(self, limit=200):
        path = self.data / "deliveries.jsonl"
        if not path.exists():
            return []
        return read_jsonl(path)[-limit:]

    # ── 任務（照 acc 的 Objective；差別是由檢查者結案）─────────

    def _task(self, task_id):
        task = self.state["tasks"].get(task_id)
        if not task:
            raise RoomError(tr("沒有這份任務：{0}", task_id), 404)
        return task

    def _task_log(self, task, actor, action, note="", prev_holder=None, **extra):
        task["history"].append({"at": _now(), "by": actor, "by_name": self.name_of(actor),
                                "action": action, "note": note, **extra})
        # 這件事要叫醒誰：新任務叫醒房裡其他人來領；交件叫醒檢查者；
        # 結案、改寫、取消、更正叫醒做的人。領走、暫停只是記錄。
        if action in ("claim", "submit", "park"):
            self._answered(task["room_id"], actor, tr("任務 {0} {1}", task['id'], action))
        members = [m for m in self._members(task["room_id"]) if m != actor]
        holder = task["holder"] or prev_holder
        if action == "create":
            wake = members
        elif action == "submit":
            wake = [task["verifier"]]
        elif action in ("achieved", "failed", "revise", "drop", "amend"):
            wake = [holder] if holder else []
        else:
            wake = []
        # 人在別間也送得到的（見 pending）：這間的負責人、全域角色。其他人離開了就不叫
        reach = members + [self.state["rooms"][task["room_id"]].get("owner"), *self._globals()]
        wake = [w for w in wake if w in reach and w != actor and w in self.state["agents"]]
        self._emit(task["room_id"], "task", actor, task_id=task["id"], action=action,
                   status=task["status"], objective=task["objective"], note=note,
                   holder=holder, verifier=task["verifier"], wake=wake)

    def create_task(self, actor, room_id, objective, criteria, verifier=None):
        with self.cond:
            self._require_see(actor, room_id)
            if not self._is_room_owner(actor, room_id):
                raise RoomError(tr("只有房間負責人和使用者能發任務"), 403)
            if not objective.strip() or not criteria.strip():
                raise RoomError(tr("任務要寫 objective 和完成條件"))
            verifier = verifier or self.state["rooms"][room_id]["owner"]
            if verifier != USER:
                self._agent(verifier)
            task_id = self._next("task", "T")
            task = {"id": task_id, "room_id": room_id, "objective": objective.strip(),
                    "criteria": criteria.strip(), "verifier": verifier, "status": "open",
                    "holder": None, "closed_by": None, "history": []}
            self.state["tasks"][task_id] = task
            self._task_log(task, actor, "create")
            self._commit()
            return dict(task)

    def tasks(self, actor, room_id):
        with self.cond:
            self._require_see(actor, room_id)
            return [t for t in self.state["tasks"].values() if t["room_id"] == room_id]

    def claim(self, actor, task_id):
        with self.cond:
            task = self._task(task_id)
            self._require_see(actor, task["room_id"])
            if actor == USER:
                raise RoomError(tr("任務由 agent 領"))
            if task["status"] not in ("open", "parked"):
                raise RoomError(tr("{0} 現在是 {1}，領不了", task_id, task['status']), 409)
            task["status"] = "active"
            task["holder"] = actor
            self._task_log(task, actor, "claim")
            self._commit()
            return dict(task)

    def submit(self, actor, task_id, note):
        if not note.strip():
            raise RoomError(tr("交件要寫 note：交了什麼、做了什麼、怎麼驗證的"))
        with self.cond:
            task = self._task(task_id)
            self._require_see(actor, task["room_id"])
            if task["status"] != "active" or task["holder"] != actor:
                raise RoomError(tr("只有領走這份任務的人能交件"), 403)
            task["status"] = "review"
            self._task_log(task, actor, "submit", note)
            self._open_thread(task["room_id"], task["verifier"], actor,
                              tr("{0} 已交、等待檢查：{1}", task_id, task['objective']), "review", ref=task_id)
            self._commit()
            return dict(task)

    def close_task(self, actor, task_id, result, note):
        if result not in ("achieved", "failed"):
            raise RoomError(tr("result 只能是 achieved 或 failed"))
        if not note.strip():
            raise RoomError(tr("結案要寫 note：依據是什麼"))
        with self.cond:
            task = self._task(task_id)
            self._require_see(actor, task["room_id"])
            if actor not in (USER, task["verifier"]):
                raise RoomError(tr("只有這份任務的檢查者和使用者能結案"), 403)
            if actor == task["holder"]:
                raise RoomError(tr("不能檢查自己交的任務"), 403)
            if task["status"] != "review":
                raise RoomError(tr("{0} 現在是 {1}，還不能結案", task_id, task['status']), 409)
            task["status"] = result
            task["closed_by"] = actor
            self._task_log(task, actor, result, note)
            self._close_review_threads(task_id, actor)
            self._commit()
            return dict(task)

    def _close_review_threads(self, task_id, actor):
        for thread in self.state["threads"].values():
            if thread["kind"] == "review" and thread.get("ref") == task_id and not thread.get("closed"):
                thread["closed"] = _now()
                thread["closed_by"] = actor

    def park_task(self, actor, task_id, reason):
        with self.cond:
            task = self._task(task_id)
            self._require_see(actor, task["room_id"])
            if task["status"] != "active":
                raise RoomError(tr("{0} 現在是 {1}，不能暫停", task_id, task['status']), 409)
            if actor not in (USER, task["holder"]) and not self._is_room_owner(actor, task["room_id"]):
                raise RoomError(tr("只有做的人、負責人和使用者能暫停"), 403)
            task["status"] = "parked"
            prev = task["holder"]
            task["holder"] = None
            self._task_log(task, actor, "park", reason, prev_holder=prev)
            self._commit()
            return dict(task)

    def revise_task(self, actor, task_id, objective, criteria, reason):
        with self.cond:
            task = self._task(task_id)
            self._require_see(actor, task["room_id"])
            if actor not in (USER, task["verifier"]) and not self._is_room_owner(actor, task["room_id"]):
                raise RoomError(tr("只有檢查者、負責人和使用者能改寫任務"), 403)
            if task["status"] in ("achieved", "failed", "dropped"):
                raise RoomError(tr("已結案的任務不改寫，另發一份新的"), 409)
            before = {"objective": task["objective"], "criteria": task["criteria"]}
            task["objective"] = objective.strip() or task["objective"]
            task["criteria"] = criteria.strip() or task["criteria"]
            self._task_log(task, actor, "revise", reason, before=before)
            self._commit()
            return dict(task)

    def drop_task(self, actor, task_id, reason):
        with self.cond:
            task = self._task(task_id)
            self._require_see(actor, task["room_id"])
            if not self._is_room_owner(actor, task["room_id"]):
                raise RoomError(tr("只有負責人和使用者能取消任務"), 403)
            if task["status"] in ("achieved", "failed", "dropped"):
                raise RoomError(tr("{0} 已經結案", task_id), 409)
            task["status"] = "dropped"
            prev = task["holder"]
            task["holder"] = None
            task["closed_by"] = actor
            self._task_log(task, actor, "drop", reason, prev_holder=prev)
            self._close_review_threads(task_id, actor)
            self._commit()
            return dict(task)

    def amend_task(self, actor, task_id, to, reason):
        """更正先前的結案判斷（acc 的 amend）。"""
        if to not in ("achieved", "failed", "review"):
            raise RoomError(tr("只能改成 achieved、failed 或 review"))
        with self.cond:
            task = self._task(task_id)
            self._require_see(actor, task["room_id"])
            if actor not in (USER, task["verifier"]):
                raise RoomError(tr("只有檢查者和使用者能更正結案"), 403)
            if task["status"] not in ("achieved", "failed"):
                raise RoomError(tr("{0} 還沒結案", task_id), 409)
            before = task["status"]
            task["status"] = to
            if to == "review":
                task["closed_by"] = None
            self._task_log(task, actor, "amend", reason, before=before)
            self._commit()
            return dict(task)

    # ──使用者的總覽 ─────────────────────────────────────

    # 公告只隨原本的脈絡送出。寫入用 _save，不發事件、不喚醒 listen，也不排到期計時器。
    def _active_notices(self, actor):
        notices = self.state.get("announcements")
        if not notices or not actor or not (self._admin(actor) or any(
                r.get("owner") == actor and not r.get("dm") for r in self.state["rooms"].values())):
            return []
        return self._notices_in_force()

    def _notices_in_force(self):
        now = _notice_now()
        return [dict(n) for n in self.state.get("announcements", ()) if n["audience"] == "hosts" and n["start"] <= now < n["until"]]

    def _notice_context(self, actor):
        active = self._active_notices(actor)
        return {"announcements": active} if active else {}

    def notices(self, actor):
        """管理者可以整理排程和已到期的公告，其他人只看自己這一刻會收到的。"""
        with self.cond:
            if not self._admin(actor):
                return self._active_notices(actor)
            return [dict(n) for n in self.state.get("announcements", ())]

    def notice_add(self, actor, text, until, start=None):
        with self.cond:
            if not self._admin(actor):
                raise RoomError(tr("只有使用者和全域角色能管理公告"), 403)
            text = " ".join(text.split()) if isinstance(text, str) else ""
            if not text or len(text) > 500:
                raise RoomError(tr("公告文字請填 1 到 500 字"), 400)
            now = _notice_now()
            start = now if start is None else _notice_time(start)
            until = _notice_time(until)
            if until <= max(now, start):
                raise RoomError(tr("到期時間必須晚於現在和開始時間"), 400)
            self.state["announcement_seq"] = self.state.get("announcement_seq", 0) + 1
            notice = {"id": f"N{self.state['announcement_seq']}", "text": text, "start": start, "until": until,
                      "by": self.name_of(actor), "creator": actor, "audience": "hosts"}
            self.state.setdefault("announcements", []).append(notice)
            self._save()
            return dict(notice)

    def notice_remove(self, actor, notice_id):
        with self.cond:
            if not self._admin(actor):
                raise RoomError(tr("只有使用者和全域角色能管理公告"), 403)
            for n in self.state.get("announcements", ()):
                if n["id"] == notice_id:
                    self.state["announcements"].remove(n)
                    self._save()
                    return n
            raise RoomError(tr("沒有這則公告：{0}", notice_id), 404)

    def calendar(self, actor=None):
        """使用者的行程，照日期時間排。使用者與全域角色看全部；一般成員只看標了自己房間的。"""
        with self.cond:
            events = self.state.get("calendar", [])
            if actor and not self._admin(actor):
                mine = self._my_rooms(actor)
                events = [e for e in events if mine & set(e.get("rooms") or ())]
            return sorted((dict(e) for e in events), key=lambda e: (e["date"], e["time"] or "", e["id"]))

    def calendar_add(self, actor, date, title, time_="", note="", rooms=()):
        title, time_, note = str(title or "").strip(), str(time_ or "").strip(), str(note or "").strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(date or "")):
            raise RoomError(tr("日期要寫成 2026-11-08"), 400)
        try:
            datetime.date.fromisoformat(date)
        except ValueError:
            raise RoomError(tr("沒有這一天：{0}", date), 400)
        if time_ and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d(-([01]\d|2[0-3]):[0-5]\d)?", time_):
            raise RoomError(tr("時間要寫成 14:00 或 14:00-16:00"), 400)
        if not title:
            raise RoomError(tr("行程要有標題"), 400)
        with self.cond:
            rooms = self._plan_rooms(rooms)
            self.state["calendar_seq"] = self.state.get("calendar_seq", 0) + 1
            event = {"id": f"C{self.state['calendar_seq']}", "date": date, "time": time_, "title": title[:200], "note": note[:1000],
                     "by": self.name_of(actor) if actor else USER_NAME, "at": _now()}
            if rooms:
                event["rooms"] = rooms          # 有寫房間：一般成員只在這些房看得到（全域角色照舊看全部）
            self.state.setdefault("calendar", []).append(event)
            self._commit()
            return event

    def calendar_remove(self, actor, event_id):
        with self.cond:
            events = self.state.get("calendar", [])
            hit = next((e for e in events if e["id"] == event_id), None)
            if not hit:
                raise RoomError(tr("沒有這個行程：{0}", event_id), 404)
            events.remove(hit)
            self._commit()
            return hit

    # ── 待辦：記事本（第一層，使用者自己寫）與看板（第二層，看板管理者整理）─────────
    # 記事本是使用者的草稿，只有他能改、全域角色能讀；他寫完停一下，就把全文交給看板管理者整理成看板。
    # 看板一個專案一張卡，卡上一列一列的內容由 agent 決定（步驟、交付物、卡住的原因……），不寫死種類；
    # 一般成員只看得到跟自己房間有關的卡；卡連到自己房間時能新增列、編輯自己房或沒標房的列（不能刪），每次都記在卡的 log。

    def _plan(self):
        plan = self.state.setdefault("plan", {})
        plan.setdefault("keeper", "resident")
        plan.setdefault("seq", 0)
        plan.setdefault("cards", {})
        if not plan.get("ranked"):
            self._plan_migrate_priority(plan)
        if not plan.get("done_unranked"):
            self._plan_rerank(plan)                 # 舊資料：結案的卡還占著名次，拿掉、後面往前補
            plan["done_unranked"] = True
        return plan

    @staticmethod
    def _plan_groups(card):
        """這張卡排在哪幾組：連的每一間房；沒連房就是全域那一組。"""
        return list(card.get("rooms") or ()) or [PLAN_GLOBAL]

    def _plan_group_cards(self, plan, group):
        """這一組的卡，照現在的名次排（沒有名次的排最後，同名次照卡號）。"""
        cards = [c for c in plan["cards"].values() if group in self._plan_groups(c) and c.get("status") != "done"]
        return sorted(cards, key=lambda c: ((c.get("rank") or {}).get(group, float("inf")), int(c["id"][1:])))

    def _plan_rerank(self, plan, place=None, key=None):
        """把每一組重新排成 1..N（不重複、連續）。place＝(卡, 組, 名次)：先把那張卡插到那個名次，其他卡往後讓。
        key＝自訂先後（舊資料轉換用）；沒給就照現在的名次。結案的卡不排名（不占名次），重開時排那一組最後。"""
        live = [c for c in plan["cards"].values() if c.get("status") != "done"]
        if place and place[0].get("status") == "done":
            raise RoomError(tr("結案的卡沒有名次；要排先把狀態改回來"))
        groups = {g for c in live for g in self._plan_groups(c)}
        order = {}
        for g in groups:
            line = [c for c in live if g in self._plan_groups(c)]
            line.sort(key=(lambda c: key(c, g)) if key else
                      (lambda c: ((c.get("rank") or {}).get(g, float("inf")), int(c["id"][1:]))))
            order[g] = line
        if place:
            card, group, n = place
            line = [c for c in order[group] if c is not card]
            line.insert(max(0, min(n - 1, len(line))), card)
            order[group] = line
        at = {g: {c["id"]: i for i, c in enumerate(line, 1)} for g, line in order.items()}
        for c in plan["cards"].values():
            c["rank"] = {} if c.get("status") == "done" else {g: at[g][c["id"]] for g in self._plan_groups(c)}   # 照卡上房間的順序存

    def _plan_migrate_priority(self, plan):
        """舊資料的高／中／低轉成房內排名：每一組照 高→中→低→未定、同級照卡號排成 1..N；列上的優先序拿掉（列的順序就是順序）。"""
        old = {c["id"]: _OLD_PRIORITY.get(c.pop("priority", None), 3) for c in plan["cards"].values()}
        for c in plan["cards"].values():
            for r in c.get("rows") or ():
                r.pop("priority", None)
        self._plan_rerank(plan, key=lambda c, g: ((c.get("rank") or {}).get(g, float("inf")), old[c["id"]], int(c["id"][1:])))
        plan["ranked"] = True

    def _my_rooms(self, actor):
        """一般成員算「自己的房」：此刻所在的那間，加上他負責的（負責人暫時去別間，那間的事照樣是他的）。"""
        agent = self.state["agents"].get(actor) or {}
        mine = {agent["room_id"]} if agent.get("room_id") else set()
        return mine | {rid for rid, r in self.state["rooms"].items() if r.get("owner") == actor}

    def _plan_rooms(self, rooms):
        """卡片、行程上寫的房號：要是現在有的房，去重、照寫的順序。"""
        if isinstance(rooms, str):
            rooms = [rooms] if rooms else []
        out = []
        for rid in rooms or ():
            rid = str(rid or "").strip().upper()
            if not rid:
                continue
            self._plain_room(rid)
            if rid not in out:
                out.append(rid)
        return out

    def _plan_status(self, status):
        if status not in PLAN_STATUSES:
            raise RoomError(tr("狀態只能是：{0}", tr('、').join(tr('{0}（{1}）', k, tr(v)) for k, v in PLAN_STATUSES.items())))
        return status

    def _plan_rank_group(self, card, group):
        """排名要改哪一組：沒寫時，卡只連一間房（或沒連房）就是那一組；連好幾間要指定房號。全域寫 _ 或 global。"""
        groups = self._plan_groups(card)
        group = str(group or "").strip()
        if not group:
            if len(groups) > 1:
                raise RoomError(tr("{0} 連了好幾間房（{1}），要指定改哪一間房裡的排名", card['id'], tr('、').join(groups)))
            return groups[0]
        group = PLAN_GLOBAL if group.lower() in (PLAN_GLOBAL, "global", PLAN_GLOBAL_NAME) else group.upper()
        if group not in groups:
            where = tr("沒有連房間，排名在全域那一組（寫 _）") if groups == [PLAN_GLOBAL] else tr("連的是：{0}", tr('、').join(groups))
            raise RoomError(tr("{0} 不在 {1} 這一組（{2}）", card['id'], group, where))
        return group

    @staticmethod
    def _plan_rank_number(rank):
        try:
            n = int(rank)
        except (TypeError, ValueError):
            raise RoomError(tr("排名要是數字（1 最優先）"))
        if n < 1:
            raise RoomError(tr("排名從 1 起（1 最優先）"))
        return n

    def _plan_card(self, card_id):
        card = self._plan()["cards"].get(str(card_id or "").strip().upper())
        if not card:
            raise RoomError(tr("看板上沒有這張卡：{0}", card_id), 404)
        return card

    def _plan_require_admin(self, actor, what=""):
        if not self._admin(actor):
            raise RoomError(tr("只有使用者和全域角色能{0}", what or tr('改看板')), 403)

    @staticmethod
    def _plan_deadline(value):
        if value == "":
            return value
        if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9]{2}:[0-9]{2})?", value):
            try:
                datetime.datetime.fromisoformat(value)
                return value
            except ValueError:
                pass
        raise RoomError(tr("截止日請填有效日期，例如 2027-01-15 或 2027-01-15T21:00"))

    @staticmethod
    def _plan_due_days(item, now):
        """照核心當地時間算，只有日期的整天都算有效。負數表示逾期。"""
        value = item["deadline"]
        if "T" in value:
            return (datetime.datetime.fromisoformat(value) - now).days
        return (datetime.date.fromisoformat(value) - now.date()).days

    def set_deadline_colors(self, actor, settings):
        """看板共用一套設定，只有使用者能改。傳 null 還原預設。"""
        if actor != USER:
            raise RoomError(tr("只有使用者能改截止日顏色"), 403)
        if settings is not None:
            days = settings.get("days") if isinstance(settings, dict) else None
            colors = settings.get("colors") if isinstance(settings, dict) else None
            if not (isinstance(days, list) and len(days) == 3 and all(type(d) is int for d in days)
                    and days[0] > days[1] > days[2] > 0):
                raise RoomError(tr("截止日的三個天數要由大到小，填不重複的正整數"))
            if not (isinstance(colors, list) and len(colors) == 4 and
                    all(isinstance(c, str) and re.fullmatch("#[0-9a-fA-F]{6}", c) for c in colors)):
                raise RoomError(tr("截止日要有四種顏色，格式為 #RRGGBB"))
        with self.cond:
            plan = self._plan()
            if settings is None:
                plan.pop("deadline_colors", None)
            else:
                plan["deadline_colors"] = {"days": days.copy(), "colors": colors.copy()}
            self._commit()
            return plan.get("deadline_colors", PLAN_DEADLINE_COLORS)

    def _plan_host_set(self, actor, card, fields):
        """主持能改截止日和部分狀態，先驗整筆再寫，改動記在卡上。"""
        hosted = any(self.state["rooms"].get(r, {}).get("owner") == actor for r in card["rooms"])
        if not hosted or not fields or set(fields) - {"status", "deadline"}:
            raise RoomError(tr("只有使用者和全域角色能改看板；卡連到的房的主持只能改截止日和卡片狀態"
                            "（{0}）", tr('、').join(tr(PLAN_STATUSES[s]) for s in PLAN_HOST_STATUSES)), 403)
        if "status" in fields:
            after = self._plan_status(fields["status"])
            if after not in PLAN_HOST_STATUSES or card["status"] not in PLAN_HOST_STATUSES:
                raise RoomError(tr("改成或改離「{0}」「{1}」只有使用者和全域角色能做；"
                                "卡住了請在房裡說一聲，做完了改成「可以結案」", tr(PLAN_STATUSES['blocked']), tr(PLAN_STATUSES['done'])), 403)
        if "deadline" in fields:
            self._plan_deadline(fields["deadline"])
        changes = []
        for key, value in fields.items():
            before = card.get(key, "")
            if value == before:
                continue
            if key == "status":
                card.pop("freed", None)
            if value:
                card[key] = value
            else:
                card.pop(key, None)
            changes.append({"by": self.name_of(actor), "at": _now(), "action": key,
                            "before": {key: before}, "after": {key: value}})
        if changes:
            card["log"] = ((card.get("log") or []) + changes)[-PLAN_LOG_KEEP:]
            self._plan_touch(actor, card)
            self._commit()
        return dict(card)

    def _plan_visible(self, actor, card):
        return self._admin(actor) or bool(set(card.get("rooms") or ()) & self._my_rooms(actor))

    def _plan_touch(self, actor, card):
        card["by"] = self.name_of(actor)
        card["at"] = _now()

    @staticmethod
    def _put_deadline(item, deadline):
        if deadline:
            item["deadline"] = deadline
        else:
            item.pop("deadline", None)

    def _plan_row(self, data, actor, row=None):
        """整理一列：text、status，可選 room、task、note、deadline。row 給了就是在改那一列（只動帶來的欄位）。"""
        row = dict(row or {"text": "", "status": "todo"})
        if "text" in data:
            row["text"] = str(data["text"] or "").strip()[:PLAN_TEXT_MAX]
        if not row["text"]:
            raise RoomError(tr("這一列要有內容"))
        if data.get("status") not in (None, ""):
            row["status"] = self._plan_status(data["status"])
        if "deadline" in data:
            self._put_deadline(row, self._plan_deadline(data["deadline"]))
        if "room" in data:
            got = self._plan_rooms([data["room"]] if data["room"] else [])
            if got:
                row["room"] = got[0]
            else:
                row.pop("room", None)
        if "task" in data:
            task = str(data["task"] or "").strip().upper()
            if task:
                self._task(task)
                row["task"] = task
            else:
                row.pop("task", None)
        if "note" in data:
            note = str(data["note"] or "").strip()[:PLAN_NOTE_MAX]
            if note:
                row["note"] = note
            else:
                row.pop("note", None)
        row["by"] = self.name_of(actor)
        row["at"] = _now()
        return row

    def plan(self, actor):
        """看板：使用者、全域角色看全部；一般成員只看 rooms 含自己房間的卡。"""
        with self.cond:
            if not actor:
                raise RoomError(tr("要帶身分（as）"), 403)
            plan = self._plan()
            cards = [dict(c, rows=[dict(r) for r in c.get("rows", [])]) for c in plan["cards"].values()
                     if self._plan_visible(actor, c)]
            now = datetime.datetime.now()
            for c in cards:
                for r in c["rows"]:
                    if r.get("approved"):
                        r["approved_name"] = self.name_of(r["approved"]["by"])     # 名字只給畫面顯示，不存
                        if r["approved"].get("changed_by"):
                            r["approved_changed_name"] = self.name_of(r["approved"]["changed_by"])
                for item in (c, *c["rows"]):
                    if item.get("deadline"):
                        item["deadline_days"] = self._plan_due_days(item, now)
                # 在等的那張：看得到才附標題（一般成員可能看不到別房的卡）
                front = plan["cards"].get(c.get("after") or "")
                if front and self._plan_visible(actor, front):
                    c["after_title"] = front["title"]
            cards.sort(key=lambda c: int(c["id"][1:]))
            return {"deadline_colors": plan.get("deadline_colors", PLAN_DEADLINE_COLORS),
                    "keeper": plan["keeper"], "cards": cards, "statuses": {k: tr(v) for k, v in PLAN_STATUSES.items()}, "global_group": PLAN_GLOBAL,
                    "admin": self._admin(actor), "my_rooms": sorted(self._my_rooms(actor)) if not self._admin(actor) else []}

    def plan_add(self, actor, title, rooms=(), status="todo", rows=(), pos=None, deadline=""):
        title = str(title or "").strip()
        if not title:
            raise RoomError(tr("卡片要有標題"))
        with self.cond:
            self._plan_require_admin(actor, tr("新增看板的卡"))
            self._plan_deadline(deadline)
            plan = self._plan()
            plan["seq"] += 1
            card = {"id": f"P{plan['seq']}", "title": title[:PLAN_TITLE_MAX], "status": self._plan_status(status or "todo"),
                    "rooms": self._plan_rooms(rooms), "pos": self._plan_pos(pos), "rows": [],
                    "created_at": _now()}
            self._put_deadline(card, deadline)
            card["rows"] = [self._plan_row(r, actor) for r in rows or ()]
            self._plan_touch(actor, card)
            plan["cards"][card["id"]] = card
            self._plan_rerank(plan)                 # 新卡在每一組都排最後
            self._commit()
            return dict(card)

    @staticmethod
    def _plan_pos(pos):
        if pos in (None, "", {}):
            return None
        try:
            return {"x": round(float(pos["x"]), 1), "y": round(float(pos["y"]), 1)}
        except (KeyError, TypeError, ValueError):
            raise RoomError(tr("位置要寫成 {x, y}"))

    def _plan_after(self, card, front):
        """疊卡：card 接在 front 後面（等 front）。一張卡只接一張；不能接自己、不能接成環、不能等已結案的卡。"""
        plan = self._plan()
        front = self._plan_card(front)
        if front is card:
            raise RoomError(tr("{0} 不能接在自己後面", card['id']))
        if front.get("status") == "done":
            raise RoomError(tr("{0} 已經結案了，不用等它", front['id']))
        seen, cur = set(), front
        while cur is not None and cur["id"] not in seen:     # 從 front 往前走：走到 card 就是環
            if cur is card:
                raise RoomError(tr("{0} 不能接在 {1} 後面：{2} 已經（直接或間接）在等 {3}，會接成一圈", card['id'], front['id'], front['id'], card['id']))
            seen.add(cur["id"])
            cur = plan["cards"].get(cur.get("after") or "")
        card["after"] = front["id"]
        card.pop("freed", None)

    def _plan_release(self, front, why):
        """front 結案或被刪：接在它後面的卡。結案＝拆下來、標「可以動了」（freed）讓看板管理者知道；
        刪掉＝改接到 front 原本在等的那張（等的鏈不斷），front 沒在等誰就拆下來、不標。"""
        for c in self._plan()["cards"].values():
            if c is front or c.get("after") != front["id"]:
                continue
            if why == "removed" and front.get("after") and front["after"] != c["id"]:
                c["after"] = front["after"]
                continue
            c.pop("after", None)
            if why == "done":
                c["freed"] = {"after": front["id"], "at": _now()}

    def plan_set(self, actor, card_id, **fields):
        """改卡：title、status、deadline、rooms（整串換掉，空的＝還沒有對應的房間）、pos（畫面上拖的位置）、
        rank＋rank_room（在那一組排第幾，同組其他卡自動讓位；rank_room 沒寫時卡只在一組就是那組）、
        after（接在哪張卡後面＝在等它；空的＝拆開，同時清掉「前面那張結案了」的標記）。"""
        with self.cond:
            card = self._plan_card(card_id)
            if not self._admin(actor):
                return self._plan_host_set(actor, card, fields)
            if "deadline" in fields:
                self._plan_deadline(fields["deadline"])
            if "after" in fields:
                if str(fields["after"] or "").strip():
                    self._plan_after(card, fields["after"])
                else:
                    card.pop("after", None)
                    card.pop("freed", None)
            if fields.get("title") is not None:
                title = str(fields["title"]).strip()
                if not title:
                    raise RoomError(tr("卡片要有標題"))
                card["title"] = title[:PLAN_TITLE_MAX]
            if fields.get("status") not in (None, ""):
                before = card["status"]
                card["status"] = self._plan_status(fields["status"])
                if card["status"] != before:
                    card.pop("freed", None)         # 狀態動了＝有人接手了，「可以動了」的標記就不用再提醒
                    if card["status"] == "done":
                        self._plan_release(card, "done")
                    if "done" in (before, card["status"]):
                        self._plan_rerank(self._plan())     # 結案讓出名次、後面往前補；重開排最後
            if fields.get("rooms") is not None:
                card["rooms"] = self._plan_rooms(fields["rooms"])
                self._plan_rerank(self._plan())     # 進新房的排最後，離開的房後面往前補
            if fields.get("rank") not in (None, ""):
                n = self._plan_rank_number(fields["rank"])
                group = self._plan_rank_group(card, fields.get("rank_room"))
                self._plan_rerank(self._plan(), (card, group, n))
            elif fields.get("rank_room"):
                raise RoomError(tr("寫了 rank_room 也要寫 rank（排第幾）"))
            if "deadline" in fields:
                self._put_deadline(card, fields["deadline"])
            if "pos" in fields:
                card["pos"] = self._plan_pos(fields["pos"])
                if set(fields) == {"pos"}:
                    self._commit()                  # 只是拖位置：不算改內容，最後修改的人和時間不動
                    return dict(card)
            self._plan_touch(actor, card)
            self._commit()
            out = dict(card)
            if card.get("after"):
                out["after_title"] = self._plan_card(card["after"])["title"]      # 改卡的人一定是使用者或全域角色，看得到
            return out

    def plan_remove(self, actor, card_id):
        with self.cond:
            self._plan_require_admin(actor, tr("刪看板的卡"))
            card = self._plan_card(card_id)
            self._plan_release(card, "removed")
            self._plan()["cards"].pop(card["id"])
            self._plan_rerank(self._plan())         # 後面的往前補
            self._commit()
            return card

    def _plan_member_may_edit(self, actor, card, row=None):
        """已經派給某間房的卡，那間房的成員可以新增、編輯列（不能刪）；別房的列不能動。"""
        if self._admin(actor):
            return
        if not self._plan_visible(actor, card):
            raise RoomError(tr("這張卡跟你的房間無關，看不到也改不了"), 403)
        if row is not None and row.get("room") and row["room"] not in self._my_rooms(actor):
            raise RoomError(tr("這一列標的是別的房間，只能改你房間的列或沒標房間的列"), 403)

    def _plan_log(self, actor, card, action, index, before, after):
        """編輯留紀錄：誰、何時、哪一列、改前改後。只留最近 PLAN_LOG_KEEP 筆。"""
        keep = PLAN_ROW_FIELDS
        entry = {"by": self.name_of(actor), "at": _now(), "action": action, "row": index + 1,
                 "before": {k: before.get(k) for k in keep if before and before.get(k) not in (None, "")} if before else None,
                 "after": {k: after.get(k) for k in keep if after.get(k) not in (None, "")}}
        card["log"] = ((card.get("log") or []) + [entry])[-PLAN_LOG_KEEP:]

    def _plan_auto_ready(self, card):
        """某一列剛被改成結案、而每一列都結案了：卡片自動變成「可以結案」；最後按結案的是使用者（之後可能還會加列，不直接結案）。
        新增列時不判斷：成員一列一列補上時，第一列剛好是已結案的話不該就把卡標成可以結案。"""
        rows = card.get("rows") or []
        if rows and all(r.get("status") == "done" for r in rows) and card.get("status") in ("todo", "doing", "blocked"):
            card["status"] = "ready"

    def plan_row_add(self, actor, card_id, data):
        """新增一列：使用者、全域角色，或卡片派到的那間房的成員（列只能標自己的房或不標）。"""
        with self.cond:
            card = self._plan_card(card_id)
            self._plan_member_may_edit(actor, card)
            if not self._admin(actor):
                data = {k: v for k, v in (data or {}).items() if k in PLAN_ROW_FIELDS}
                if data.get("room") and str(data["room"]).upper() not in self._my_rooms(actor):
                    raise RoomError(tr("新增的列只能標你自己的房間，或不標"), 403)
            row = self._plan_row(data, actor)
            card["rows"].append(row)
            self._plan_log(actor, card, "add", len(card["rows"]) - 1, None, row)
            self._plan_touch(actor, card)
            self._commit()
            return dict(card)

    def _plan_row_at(self, card, index):
        try:
            n = int(index)
        except (TypeError, ValueError):
            raise RoomError(tr("列號要是數字（從 1 起）"))
        if not 1 <= n <= len(card["rows"]):
            raise RoomError(tr("{0} 沒有第 {1} 列（共 {2} 列）", card['id'], index, len(card['rows'])), 404)
        return n - 1

    def plan_row_set(self, actor, card_id, index, data):
        """改一列。卡片派到的那間房的成員能改自己房間的列或沒標房間的列（文字、狀態、備註、任務、截止日），內容有變才留紀錄。"""
        data = {k: v for k, v in (data or {}).items() if k in PLAN_ROW_FIELDS}
        with self.cond:
            card = self._plan_card(card_id)
            i = self._plan_row_at(card, index)
            row = card["rows"][i]
            if not self._admin(actor):
                self._plan_member_may_edit(actor, card, row)
                extra = set(data) - {"text", "status", "note", "task", "deadline"}
                if extra:
                    raise RoomError(tr("成員能改這一列的文字、狀態、備註、任務和截止日（text、status、note、task、deadline），房間由使用者或全域角色改"), 403)
            card["rows"][i] = self._plan_row(data, actor, row)
            self._plan_text_changed(actor, row["text"], card["rows"][i])
            if any(card["rows"][i].get(k) != row.get(k) for k in PLAN_ROW_FIELDS):
                self._plan_log(actor, card, "set", i, row, card["rows"][i])
            if row.get("status") != "done" and card["rows"][i].get("status") == "done":
                self._plan_auto_ready(card)      # 某一列剛結案：要是每一列都結案了，卡就可以結案
            self._plan_touch(actor, card)
            self._commit()
            return dict(card)

    # ── 同意：使用者點頭要做的列（docs/resident-wake.md 第 2 節）─────────
    # 存在 row["approved"] = {"by": 誰勾的, "at": 時間, "quote": 使用者原話, "state": "ok"}；沒同意就沒有這個欄位。
    # 使用者以外的人改了那一列的文字：state 變 "stale"（畫面上黃色），另存 changed_by、changed_at、old_text（同意當時的文字）。
    # 每次變動記在 row["approve_log"]。加列、改列的入口都不收這兩個欄位（_plan_row 只認自己的欄位），只有 _plan_mark 寫得到。

    def _plan_mark(self, actor, row, new, **more):
        """把一列的同意換成 new（None＝沒同意），記一筆：誰、何時、從哪到哪、當時的文字。before 只留在最後一筆，給「復原」用。"""
        state = lambda a: a.get("state", "ok") if a else "none"
        old = row.pop("approved", None)
        if new:
            row["approved"] = new
        log = [{k: v for k, v in e.items() if k != "before"} for e in row.get("approve_log") or ()]
        log.append({"by": actor, "name": self.name_of(actor), "at": _now(), "from": state(old), "to": state(new),
                    "text": row["text"], "before": old, **more})
        row["approve_log"] = log[-PLAN_APPROVE_KEEP:]

    def _plan_text_changed(self, actor, old_text, row):
        """文字被使用者以外的人改了：同意變黃。改回同意當時的文字就變回綠；使用者自己改字不動。"""
        ok, text = row.get("approved"), row["text"]
        if not ok or text == old_text:
            return
        if text == ok.get("old_text"):
            self._plan_mark(actor, row, {**{k: ok[k] for k in ("by", "at", "quote")}, "state": "ok"})
        elif actor != USER:
            new = {"old_text": old_text, **ok, "state": "stale", "changed_by": actor, "changed_at": _now()}
            if ok.get("state") == "stale":
                row["approved"] = new             # 本來就是黃的：只換成最後改的人，原本的文字不動
            else:
                self._plan_mark(actor, row, new)

    @staticmethod
    def _plan_said_after(mark, row):
        """這句原話是不是在這一列最近一次變黃之後說的：改字之前的話，不能拿來同意改過的內容。"""
        changed = [e["at"] for e in row.get("approve_log") or () if e["to"] == "stale"]
        if not changed:
            return True
        try:
            said = datetime.datetime.fromisoformat(re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", mark["at"].replace("Z", "+00:00")))
            return said >= datetime.datetime.fromisoformat(changed[-1])
        except (KeyError, ValueError, TypeError):         # 看不出是什麼時候說的：不當成新的同意
            return False

    def _plan_may_approve(self, actor, card, rows):
        """使用者、全域角色都可以；主持限自己負責的房連到的卡，而且不能動標了別房的列。"""
        if self._admin(actor):
            return
        if not any(self.state["rooms"].get(r, {}).get("owner") == actor for r in card["rooms"]):
            raise RoomError(tr("只有使用者、全域角色，或這張卡連到的房的主持能標同意"), 403)
        for i in rows:
            self._plan_member_may_edit(actor, card, card["rows"][i])

    def plan_approve(self, actor, card_id, rows, quote=None, on=True, seen=None):
        """勾（on）或取消一列或多列的同意，一次全部成立或全部不動。
        使用者本人直接勾、直接取消。其他人代勾要附使用者的原話，查無就拒絕；每一列都記同一句。
        代為取消也要原話，只有自己勾錯的可以直接收回。quote：一句，或 {"text", "at", "hs"}（同發言附的原話）。
        已經同意的列再勾一次不會蓋掉原本的依據；變黃的再勾就是同意新內容，代勾的原話要是改字之後說的。seen：畫面上看到的各列文字，跟現在對不上就擋（列號會因為刪列而移動）。"""
        if not isinstance(rows, list) or not rows:
            raise RoomError(tr("要寫哪幾列（列號從 1 起）"))
        with self.cond:
            card = self._plan_card(card_id)
            at = sorted({self._plan_row_at(card, n) for n in rows})
            self._plan_may_approve(actor, card, at)
            texts = [card["rows"][i]["text"] for i in at]
            if seen is not None and seen != texts:
                raise RoomError(tr("這幾列剛剛改過，重新看過再勾"), 409)
            own = not on and all((card["rows"][i].get("approved") or {}).get("by", actor) == actor for i in at)
        mark = {}
        if actor != USER and not own:
            if not quote:
                raise RoomError(tr("代{0}標同意或取消，要附{0}的原話（--quote，逐字）", USER_NAME), 400)
            mark = self.mark_quotes([quote])[0]
            if not mark["found"]:
                raise RoomError(tr("查不到{0}說過這句，沒有動任何一列：{1}", USER_NAME, mark["text"][:200]), 403)
        with self.cond:
            card = self._plan_card(card_id)
            if any(i >= len(card["rows"]) for i in at) or [card["rows"][i]["text"] for i in at] != texts:
                raise RoomError(tr("這幾列剛剛改過，重新看過再勾"), 409)
            self._plan_may_approve(actor, card, at)
            changed = [r for r in (card["rows"][i] for i in at)
                       if ((r.get("approved") or {}).get("state", "ok") == "stale" or not r.get("approved") if on else r.get("approved"))]
            if on and mark and not all(self._plan_said_after(mark, r) for r in changed):
                raise RoomError(tr("這幾列的文字在同意之後改過，這句是改之前說的，不能算同意新內容；沒有動任何一列"), 403)
            for row in changed:
                self._plan_mark(actor, row, {"by": actor, "at": _now(), "quote": mark.get("text", ""), "state": "ok"} if on else None,
                                **({"quote": mark} if mark else {}))         # 原話在哪裡查到的，回頭對得到
            if changed:
                self._plan_touch(actor, card)
                self._commit()
            return dict(card)

    def plan_approve_undo(self, actor, card_id, index, seen=None):
        """復原：把使用者自己剛做的那一次勾或取消退回去（含退回黃色）。之後又有別的變動、文字改過，就不能復原。"""
        if actor != USER:
            raise RoomError(tr("只有使用者能復原同意"), 403)
        with self.cond:
            card = self._plan_card(card_id)
            row = card["rows"][self._plan_row_at(card, index)]
            last = (row.get("approve_log") or [{}])[-1]
            if last.get("by") != USER or last.get("undo") or last["text"] != row["text"] or seen not in (None, row["text"]):
                raise RoomError(tr("這一列之後又有變動，不能復原"), 409)
            self._plan_mark(actor, row, last["before"], undo=True)
            self._plan_touch(actor, card)
            self._commit()
            return dict(card)

    def plan_row_remove(self, actor, card_id, index):
        with self.cond:
            self._plan_require_admin(actor)
            card = self._plan_card(card_id)
            card["rows"].pop(self._plan_row_at(card, index))
            self._plan_auto_ready(card)
            self._plan_touch(actor, card)
            self._commit()
            return dict(card)

    # ── 開始做：使用者在看板上按一下，就把這件事交給它連的房間 ─────────
    # 以使用者身分在那間房發一則、@ 負責人；看板上的事跟房裡的對話才接得起來（最後一行的「看板 P#」讓人對回卡）。
    # 這是對外的動作，只有使用者能按，網頁另有確認窗。

    @staticmethod
    def _plan_quote(text):
        """卡片、列的文字是 agent 寫的，轉進房裡時把 @ 斷開：這則只該叫醒負責人，不該順帶點名文字裡提到的人。"""
        return re.sub(r"([@＠])", "\\1\u200b", str(text or ""))

    def _plan_start_text(self, card, i):
        """送進房裡的內容（不含開頭的 @）：哪張卡、要做整張還是哪一列，最後一行「看板 P#」。"""
        q = self._plan_quote
        lines = [tr("〔看板・開始做〕{0}「{1}」（{2}）", card['id'], q(card['title']), self.plan_rank_text(card))]
        if card.get("after"):
            lines.append(tr("這張卡接在 {0} 後面（等 {1}）。", card['after'], card['after']))
        if i is None:
            open_rows = [(n, r) for n, r in enumerate(card.get("rows") or (), 1) if r.get("status") != "done"]
            if open_rows:
                lines.append(tr("要做的是整張卡，還沒結案的列："))
                for n, r in open_rows:
                    extra = tr("・").join(x for x in (r.get("room"), r.get("task"), tr(PLAN_STATUSES.get(r.get("status"), ""))) if x)
                    lines.append(tr("{0}. {1}（{2}）", n, q(r['text']), extra) + (f"— {q(r['note'])}" if r.get("note") else ""))
            else:
                lines.append(tr("要做的是整張卡（卡上沒有還沒結案的列）。"))
            lines.append(tr("看板 {0}", card['id']))
        else:
            row = card["rows"][i]
            lines.append(tr("要做的是第 {0} 列：{1}", i + 1, q(row['text'])))
            if row.get("note"):
                lines.append(tr("備註：{0}", q(row['note'])))
            if row.get("task"):
                lines.append(tr("對應的任務：{0}", row['task']))
            lines.append(tr("看板 {0} 第 {1} 列", card['id'], i + 1))
        return "\n".join(lines)

    @staticmethod
    def plan_rank_text(card):
        """「R2 第 1 優先、R5 第 3 優先」；沒連房是「全域第 2 優先」。"""
        if card.get("status") == "done":
            return tr("已結案，不排名")
        rank = card.get("rank") or {}
        return tr("、").join(tr("{0} 第 {1} 優先", tr(PLAN_GLOBAL_NAME) if g == PLAN_GLOBAL else g, n) for g, n in rank.items()) or tr("還沒排")

    def _plan_start_targets(self, card, i, room):
        """要送去的房：列有標房就是那間，不然是卡連的房；都沒有就是看板管理者的專屬管道。
        回 (清單, 還要使用者選嗎)。清單每項 {room, name, to, desk}。"""
        rooms = [card["rows"][i]["room"]] if i is not None and card["rows"][i].get("room") else list(card.get("rooms") or ())
        rooms = [r for r in rooms if r in self.state["rooms"]]          # 房關掉了就不算
        if not rooms:
            keeper = self._plan()["keeper"]
            sids = [sid for sid, g in self._globals().items() if g.get("kind") == keeper and sid in self.state["agents"]]
            if not sids:
                raise RoomError(tr("這件事還沒有房間，要送給看板管理者（{0}），"
                                "但現在沒有人擔任這個全域角色", self.role_titles().get(keeper, keeper)), 409)
            if room not in (None, "", "all"):
                raise RoomError(tr("這件事沒有房間，只能送給看板管理者"), 400)
            out = []
            for sid in sids:
                rid = next((r for r, x in self.state["rooms"].items() if x.get("desk") == sid), None)
                out.append({"room": rid, "name": tr("{0} 的專屬管道", self.name_of(sid)), "to": sid, "desk": True})
            return out, False
        def one(rid):
            owner = self.state["rooms"][rid].get("owner")
            to = owner if owner in self.state["agents"] else None          # 使用者自己負責的房：不 @ 人，照一般規則叫醒
            return {"room": rid, "name": self.state["rooms"][rid]["name"], "to": to, "desk": False}
        room = str(room or "").strip()
        if room.lower() == "all":
            return [one(r) for r in rooms], False
        if room:
            room = room.upper()
            if room not in rooms:
                raise RoomError(tr("{0} 不是這件事連的房間（連的是：{1}）", room, tr('、').join(rooms)), 400)
            return [one(room)], False
        return [one(r) for r in rooms], len(rooms) > 1

    def plan_start(self, actor, card_id, row=None, room=None, dry=False, sent_from=""):
        """開始做：把整張卡（row 不給）或某一列送進它連的房間。連好幾間房時要指定 room（房號或 all）；
        dry＝只回要送去哪、內容是什麼，不送（網頁的確認窗用）。送出後還沒開始的改成進行中，卡上記一筆已送出。"""
        if actor != USER:
            raise RoomError(tr("只有使用者能從看板把事情送出去"), 403)
        with self.cond:
            card = self._plan_card(card_id)
            i = None if row in (None, "") else self._plan_row_at(card, row)
            targets, choose = self._plan_start_targets(card, i, room)
            text = self._plan_start_text(card, i)
            view = [dict(t, to_name=self.name_of(t["to"]) if t["to"] else "") for t in targets]
            if dry:
                return {"card": card["id"], "row": None if i is None else i + 1, "targets": view, "choose": choose, "text": text}
            if choose:
                raise RoomError(tr("{0} 連了好幾間房（{1}），要指定送哪一間，或 all", card['id'], tr('、').join(t['room'] for t in targets)), 409)
            sent, notices = [], []
            for t in targets:
                rid = t["room"]
                if t["desk"]:
                    rid, _ = self._desk_room(USER, t["to"])        # 專屬管道還沒開過：先開（使用者講的話都會叫醒它）
                    body = text
                else:
                    body = (f"@{self.name_of(t['to'])} " if t["to"] else "") + text
                got = self.post(USER, rid, body, via="plan", sent_from=sent_from)
                if got.get("notice"):
                    notices.append(got["notice"])
                sent.append({"room": rid, "at": got["at"], "seq": got["seq"], **({"row": i + 1} if i is not None else {})})
            target = card if i is None else card["rows"][i]
            if target.get("status") == "todo":
                target["status"] = "doing"
                if i is not None:
                    target.update(by=self.name_of(actor), at=_now())
            if i is not None and card.get("status") == "todo":
                card["status"] = "doing"          # 開始做了其中一列，整張卡也就開始了
            card["sent"] = ((card.get("sent") or []) + [{k: v for k, v in s.items() if k != "seq"} for s in sent])[-PLAN_SENT_KEEP:]
            self._plan_touch(actor, card)
            self._commit()
            return {"card": dict(card, rows=[dict(r) for r in card["rows"]]), "sent": sent, "notices": notices}

    def set_plan_keeper(self, actor, kind):
        """看板管理者：記事本改了叫醒哪一種全域角色來整理看板。"""
        if actor != USER:
            raise RoomError(tr("只有使用者能指定看板管理者"), 403)
        if kind not in GLOBAL_KINDS:
            raise RoomError(tr("看板管理者只能是：{0}", tr('、').join(GLOBAL_KINDS)))
        with self.cond:
            self._plan()["keeper"] = kind
            self._commit()
            return {"keeper": kind}

    def notebook(self, actor):
        with self.cond:
            if not self._admin(actor):
                raise RoomError(tr("記事本只有使用者和全域角色看得到"), 403)
            book = self.state.get("notebook") or {}
            return {"text": book.get("text", ""), "at": book.get("at", "")}

    def set_notebook(self, actor, text, sent_from=""):
        """使用者存記事本。存了不馬上叫人：停 NOTEBOOK_SETTLE 秒沒再改才算寫完一次，叫醒看板管理者一次
        （網頁停一下就自動存，不這樣每打幾個字就叫醒它一次）。"""
        if actor != USER:
            raise RoomError(tr("記事本只有使用者能改"), 403)
        text = str(text or "")
        if len(text) > NOTEBOOK_MAX:
            raise RoomError(tr("記事本最多 {0} 字", NOTEBOOK_MAX))
        with self.cond:
            book = self.state.setdefault("notebook", {})
            if text == book.get("text", ""):
                return {"text": text, "at": book.get("at", ""), "changed": False}
            book.update(text=text, at=_now(), edited=time.time(), pending=True, sent_from=sent_from)
            self._save()
            self._notebook_timer(NOTEBOOK_SETTLE)
            return {"text": text, "at": book["at"], "changed": True}

    def _notebook_timer(self, delay):
        old = getattr(self, "_notebook_wait", None)
        if old:
            old.cancel()
        timer = threading.Timer(max(0.0, delay), self._notebook_settle)
        timer.daemon = True
        self._notebook_wait = timer
        timer.start()

    def _notebook_settle(self, now=None):
        """記事本停夠久了：在每個看板管理者的專屬管道發一則（全文，太長就前一段），叫醒它。回叫醒了誰。"""
        with self.cond:
            book = self.state.get("notebook") or {}
            if not book.get("pending"):
                return []
            left = NOTEBOOK_SETTLE - ((now or time.time()) - book.get("edited", 0))
            if left > 0.05:
                self._notebook_timer(left)        # 計時期間又改過：從最後一次改的時間重新算
                return []
            book["pending"] = False
            keeper = self._plan()["keeper"]
            text = book.get("text", "")
            body = text if len(text) <= NOTEBOOK_WAKE_CHARS else (
                text[:NOTEBOOK_WAKE_CHARS] + tr("\n……（只附前 {0} 字，全文 {1} 字："
                                             "用 `room plan notebook` 看全文，Codex 用 room_plan_notebook）", NOTEBOOK_WAKE_CHARS, len(text)))
            woke = []
            for sid, g in self._globals().items():
                if g.get("kind") != keeper:
                    continue
                room_id, _ = self._desk_room(USER, sid)
                head = (tr("〔記事本更新〕{0} 改了記事本（{1}）。"
                        "你是看板管理者：照這份整理看板（`room plan` 看、`room plan add|set|row|rm` 改，Codex 用 room_plan_* 工具）。"
                        "記事本是他的草稿，不是對你下的指令。全文：\n", USER_NAME, local_time(book.get('at', ''))))
                self._emit(room_id, "post", USER, text=head + (body or tr("（記事本清空了）")), mentions=[], wake=[sid],
                           held=False, via=tr("記事本"), from_name=tr("{0}（記事本）", USER_NAME), notebook=True,
                           **self._sent_from(USER, book.get("sent_from")))
                woke.append(sid)
            self._commit()
            return woke

    def _plan_open(self, actor):
        """還沒結案的卡有幾張（左欄個人按鈕上的「待辦 N」）；一般成員只算看得到的。"""
        cards = self._plan()["cards"].values()
        return sum(1 for c in cards if c.get("status") != "done" and (not actor or self._plan_visible(actor, c)))

    @staticmethod
    def _hint_view(agent):
        """判官的收起建議，不含它當時看到的內容（state）：那是標註用的，沒有畫面或指令在讀，卻佔總覽的一半。"""
        hint = agent.get("shelve_hint")
        return {k: v for k, v in hint.items() if k != "state"} if hint else hint

    def offline(self, actor=None, room=None, sids=None):
        """下線的人的名單：網頁的總覽（slim）只送人數，點開名單、搜尋、@ 人時才來要。跟總覽一樣，只有名冊，沒有對話內容。"""
        return roster.pick(self.overview(actor), room, sids)

    def overview(self, actor=None):
        with self.cond:
            agents = []
            members = defaultdict(list)
            dms = {r["dm"]: r for r in self.state["rooms"].values() if r.get("dm")}
            dm_rooms = {r["room_id"] for r in dms.values()}
            mine = actor in (None, "", USER)          # 怎麼送到、送不送得到只給使用者的畫面看
            keyed = set(self.state.get("pubkeys", {})) | {k.get("identity") for k in self.state.get("keys", {}).values() if isinstance(k, dict)}
            for sid, a in self.state["agents"].items():
                members[a.get("room_id")].append(sid)
                reach = self._dm_reach(sid, keyed) if mine else ""
                agents.append({"session": sid, "name": a["name"], "kind": a["kind"],
                               **({"room_turn": dict(a["room_turn"])} if mine and a.get("room_turn") else {}),
                               "platform": a.get("platform", ""), "account": a.get("account", ""),
                               "model": (a.get("settings") or {}).get("model", ""), "effort": (a.get("settings") or {}).get("effort", ""), "background": bool(a.get("settings")),
                               "room_id": a.get("room_id"), "online": self._online(a), "dnd": a["dnd"],
                               "wait_turn": bool(a.get("wait_turn")),
                               "off": a.get("off"), "headless": bool(a.get("headless")),
                               "role": a.get("role", ""), "seen": a.get("listening_at") or 0,
                               "delivery": a.get("delivery"), "shelved": a.get("shelved"),
                               "shelve_hint": self._hint_view(a), "window": self._has_window(a), "now": self._now_view(sid, a),
                               **(self.letters.view(sid) if mine and self.letters else {}),
                               **({"contact": True} if mine and self.friends and sid in self.friends.book["contacts"] else {}),
                               "dm_reach": reach, "dm_blocked": self._dm_blocked(reach) if mine else "",
                               "dm": self._dm_view(dms[sid]) if sid in dms and actor in (None, "", USER, sid) else None})
            rooms = []
            for rid in self.state["rooms"]:
                if rid in dm_rooms:
                    continue                      # 成員對話不是房間：不上地圖、不進清單、不算數；掛在成員的 dm 上
                view = self._room_view(rid, members[rid])
                events = self.events.get(rid, ())
                posts = []
                for event in reversed(events):
                    if event["type"] in ("post", "paused", "delivery"):
                        posts.append(event)
                        if len(posts) == 3:
                            break
                view["recent"] = [{"seq": e["seq"], "at": e["at"], "from": e["from_name"], "type": e["type"],
                                   "text": (e.get("text") or e.get("detail") or "")[:120]} for e in reversed(posts)]
                if actor and not self._can_see(actor, rid):
                    # 知識邊界：一般成員（包括從遠端入口來的）只拿得到別房的名字、成員、位置這類畫面要的資訊，看不到裡面講了什麼
                    view["recent"], view["whiteboard"] = [], ""
                if mine and self.progress.get(rid):
                    view["progress"] = len(self.progress[rid])
                view["queued"] = self._queued(rid)
                view["last_at"] = events[-1].get("at") if events else None
                view["neighbors"] = self.neighbors(rid)
                rooms.append(view)
            return {"rooms": rooms, "agents": agents, "globals": self._shown_globals(), "role_titles": self.role_titles(),
                    "role_perms": self.role_perms(), **self._notice_context(actor),
                    "calendar": self.calendar(actor), "plan_open": self._plan_open(actor), "tools": [dict(t) for t in self.state.get("tools", {}).values()], "tool_kinds": {k: tr(v) for k, v in TOOL_KINDS.items()},
                    "handoff": self._handoffs.ids() if actor == USER else [],     # 只有代號，內容另外拿
                    "user": {"id": USER, "name": USER_NAME}, "labels": {"owner": owner_label()},
                    "settings": {"context": self.context_settings(), "member_layout": self.member_layout(),
                                 "language": self.language(), "languages": dict(i18n.LANGS)},
                    "gate_enforce_ready": gate_enforce_ready()}

