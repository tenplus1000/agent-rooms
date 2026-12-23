"""用網址叫醒的成員：跑在雲端、平時睡著、只能靠一個「打了就醒」的網址叫起來的助手
（例如 Claude 的排程任務加了 API 觸發）。

它醒來後自己連核心收訊息、回話、ack（跟遠端成員一樣），轉送程式只負責按門鈴：
- 有叫醒它的訊息、而且比上次按門鈴時的那則新 → 打一次它的網址（附一行提示：哪間房有人找它）。
- 按過門鈴、它還沒把那則 ack 掉 → 算它還在處理，不重按（不然同一批會被兩輪各回一次）。
  它 ack 過那則之後還有更新的找它的訊息，就再按一次。
- 按了 GRACE 秒還沒 ack → 在房裡告訴找它的人「沒回應」，之後有新的找它的訊息才再按。
- 一小時最多按 CAP 次（平台對同一個任務每小時 30 次）。

設定（local.env，不進 git）：
  ROOMS_FIRE_MEMBERS="<房間身分>=<排程任務 id>"，多個用逗號分隔
  token 放 ~/.config/agent-rooms/fire-<房間身分>.token（權限 600），不寫進設定。
"""
import json
import os
import time
import urllib.error
import urllib.request

from rooms import dispatch
from rooms.i18n import tr
from rooms.dispatch import call, log

FIRE_URL = "https://api.anthropic.com/v1/claude_code/routines/{}/fire"
BETA = "experimental-cc-routine-2026-04-01"
TOKEN_DIR = os.path.expanduser("~/.config/agent-rooms")
STATE_DIR = os.path.expanduser("~/.local/state/agent-rooms/fire")
POLL = 15          # 有待處理的訊息時多久看一次
GRACE = 900        # 按了門鈴這麼久還沒 ack，算沒回應
CAP = 25           # 每小時最多按幾次（平台上限 30，留一點給手動測試）


def members():
    """{房間身分: 排程任務 id}，從 ROOMS_FIRE_MEMBERS 讀。"""
    found = {}
    for entry in os.environ.get("ROOMS_FIRE_MEMBERS", "").split(","):
        session, _, trigger = entry.strip().partition("=")
        if session and trigger:
            found[session.strip()] = trigger.strip()
    return found


def fire(trigger, token, text):
    """打一次門鈴。成功回平台開的那一輪的 session id；失敗丟 RuntimeError（帶 HTTP 狀態）。"""
    req = urllib.request.Request(
        FIRE_URL.format(trigger), method="POST",
        data=json.dumps({"text": text}).encode("utf-8"),
        headers={"Authorization": "Bearer " + token, "anthropic-beta": BETA,
                 "anthropic-version": "2023-06-01", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"HTTP {error.code}") from None
    return body.get("claude_code_session_id", "")


class FireWorker(dispatch.Worker):
    def __init__(self, session, trigger, token=None):
        super().__init__(session)
        self.trigger = trigger
        self.token = token
        self.path = os.path.join(STATE_DIR, session.replace("/", "_") + ".json")
        self.waiting = False           # 按過門鈴、還沒看到它處理完（畫面上顯示「等回覆」）
        self.state = self.load()       # {房號: {"seq": 上次按門鈴時最新的那則, "at": 按的時間, "silent": 已報過沒回應的 seq}}
                                       # 每間房分開記：seq 是每間房自己的流水號，不同房不能比

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    def save(self):
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.state, fh)
        os.replace(tmp, self.path)

    def get_token(self):
        if not self.token:
            with open(os.path.join(TOKEN_DIR, f"fire-{self.session}.token"), encoding="utf-8") as fh:
                self.token = fh.read().strip()
        return self.token

    def run(self):
        while not self.stop:
            try:
                got = call("GET", "/api/listen", session=self.session, wait=30, triggers_only=1,
                           consume=0, heartbeat=0)     # 在不在線上由它自己醒來時的 listen 算，這裡不替它報
                if got["events"] and not self.stop:
                    self.step(got["room_id"], got["events"])
                    time.sleep(POLL)                   # 有待處理的就會立刻回，不睡會空轉
                elif self.waiting:
                    self.done()
            except Exception as error:
                log(self.session, tr("網址成員出錯"), error)
                time.sleep(dispatch.BACKOFF["error"])

    def step(self, room_id, events, now=None):
        """看這批待處理的訊息決定要不要按門鈴。回傳做了什麼（測試用）。"""
        now = now or time.time()
        wakes = [e for e in events if self.session in e.get("wake", ()) and e.get("from") != self.session]
        if not wakes:
            return "none"
        newest = wakes[-1]["seq"]
        mark = self.state.setdefault(room_id, {"seq": 0, "at": 0, "silent": 0})
        fired = mark["seq"]
        busy = fired and events[0]["seq"] <= fired     # 上次按門鈴的那則還沒 ack：它還在處理
        if busy and now - mark["at"] < GRACE:
            return "busy"
        if busy and mark.get("silent") != fired:
            mark["silent"] = fired
            self.save()
            self.fail("no_reply", tr("叫醒 {0} 分鐘了還沒處理，訊息留著；有新的找它的訊息會再叫一次", int(GRACE / 60)), wakes)
            return "silent"
        if newest <= fired:
            return "waiting"
        self.sent = [t for t in self.sent if now - t < 3600]
        if len(self.sent) >= CAP:
            self.fail("capped", tr("一小時內已叫醒 {0} 次，先停；訊息留著", CAP), wakes)
            return "capped"
        try:
            run_id = fire(self.trigger, self.get_token(), tr("房間 {0} 有人找你（#{1}）", room_id, newest))
        except Exception as error:
            self.fail("fire_failed", tr("叫醒的網址打不通（{0}），訊息留著，下一圈再試", error), wakes)
            return "failed"
        self.sent.append(now)
        mark.update(seq=newest, at=now)
        self.save()
        self.waiting = True
        self.note("fired", tr("#{0} 已叫醒它（{1}），等它自己來拿", newest, run_id))
        return "fired"

    def done(self):
        """叫醒它的訊息都 ack 掉了：記一筆，畫面上的「等回覆」換掉。"""
        self.waiting = False
        self.note("fired_done", tr("找它的訊息都處理完了"))
