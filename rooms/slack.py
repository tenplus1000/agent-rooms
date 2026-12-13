"""Slack 成員：跑在雲端、只能從 Slack 叫醒的助手（例如 ChatGPT 的 Dots）。

它連不到核心，所以轉送程式替它在房間裡收訊息、回話：
- 房間有叫醒它的訊息 → 機器人在指定的 Slack 頻道各發一則（不合併，一則對一則，看得到每則有沒有送出）。
  不 @ 它：那類助手只有擁有者本人 @ 才會醒，別的機器人 @ 叫不醒；要靠它自己設的「頻道新訊息」觸發。
- 它在那一則的討論串回覆 → 以它的身分貼回房間（只收設定的那個 Slack 使用者寫的）。
- 一直沒回 → 在房裡告訴找它的人。

設定（local.env，不進 git）：
  ROOMS_SLACK_MEMBERS="<房間身分>=<頻道 ID>:<它的 Slack 使用者 ID>"，多個用逗號分隔
  ROOMS_SLACK_TOKEN_FILE  機器人的 token 檔（預設 ~/.config/agent-rooms/slack-bot.token），需要 chat:write、channels:history
"""
import html
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from rooms import dispatch
from rooms.dispatch import call, log

API = "https://slack.com/api/"
TOKEN_FILE = os.path.expanduser(os.environ.get("ROOMS_SLACK_TOKEN_FILE", "~/.config/agent-rooms/slack-bot.token"))
STATE_DIR = os.path.expanduser("~/.local/state/agent-rooms/slack")
NO_REPLY = 300            # 送出後這麼久沒回，告訴找它的人
WATCH = 1800              # 回過之後再看這麼久（它可能分幾則回）
KEEP = 86400              # 沒回的最多看一天
POLL = 10                 # 多久看一次討論串
SEND_GAP = 1.2
CONTEXT = 8              # 前情最多帶幾則
CLIP = 500               # 前情每則最多幾個字            # 連發時每則間隔（Slack 發文限制約每秒一則）
FOOTER = "（在這則的討論串回覆，就是在房間說話；要找房裡的人就在回覆寫 @名字）"


def members():
    """{房間身分: {"channel", "user"}}，從 ROOMS_SLACK_MEMBERS 讀。"""
    found = {}
    for entry in os.environ.get("ROOMS_SLACK_MEMBERS", "").split(","):
        session, _, rest = entry.strip().partition("=")
        channel, _, user = rest.partition(":")
        if session and channel and user:
            found[session.strip()] = {"channel": channel.strip(), "user": user.strip()}
    return found


class SlackError(Exception):
    """Slack 明確回了失敗：確定沒送出。"""


def slack(method, token, params=None, body=None):
    """呼叫 Slack Web API。Slack 回 ok:false 丟 SlackError；連線問題照原樣丟（結果不確定）。"""
    url = API + method
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        got = json.loads(resp.read().decode("utf-8"))
    if not got.get("ok"):
        raise SlackError(got.get("error") or "unknown")
    return got


def escape(text):
    """Slack 只要跳脫這三個字元；房間裡寫的 <@U…> 這類不能變成真的 @。"""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def unescape(text):
    return html.unescape(text)


def render(event, room_name, before=()):
    """一則叫醒它的訊息；before 是同一批裡在它前面、沒叫醒它的對話，附在前面當前情。"""
    from rooms.cli import line_for

    def one(e):
        line = line_for(e, room_name)
        if e.get("files"):
            # 附件是本機路徑，它讀不到：只留檔名
            line = line.split("\n〔附件〕")[0] + "".join(f"\n〔附件〕{f.get('name')}（在房間資料夾，Slack 這邊讀不到）"
                                                        for f in e["files"])
        return line
    parts = []
    if before:
        lines = [one(e) for e in before][-CONTEXT:]
        parts.append("〔前情，不用回〕\n" + "\n".join(l if len(l) <= CLIP else l[:CLIP] + "…" for l in lines))
    parts.append(one(event))
    return escape("\n\n".join(parts)) + "\n" + FOOTER


class SlackWorker(dispatch.Worker):
    def __init__(self, session, conf, token=None):
        super().__init__(session)
        self.conf = conf
        self.token = token
        self.path = os.path.join(STATE_DIR, session.replace("/", "_") + ".json")
        self.state = self.load()

    # ── 記錄送出去的每一則 ──
    def load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {"sent": {}}

    def save(self):
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.state, fh, ensure_ascii=False)
        os.replace(tmp, self.path)

    def get_token(self):
        if not self.token:
            with open(TOKEN_FILE, encoding="utf-8") as fh:
                self.token = fh.read().strip()
        return self.token

    def run(self):
        last_poll = 0
        while not self.stop:
            try:
                got = call("GET", "/api/listen", session=self.session, wait=POLL, triggers_only=1,
                           consume=0, heartbeat=1)     # 替它收訊息的就是這裡：這裡在跑，它就算在線上
                if got["events"] and not self.stop:
                    self.sent = [t for t in self.sent if time.time() - t < 3600]
                    if len(self.sent) >= dispatch.CAP_PER_HOUR:
                        self.note("capped", f"一小時內已叫醒 {dispatch.CAP_PER_HOUR} 次，先停；訊息留著", light=True)
                        time.sleep(60)
                    else:
                        self.deliver(got["room_id"], got["events"])
                if time.time() - last_poll >= POLL:
                    self.poll()
                    last_poll = time.time()
            except Exception as error:
                log(self.session, "Slack 成員出錯", error)
                time.sleep(dispatch.BACKOFF["error"])

    def deliver(self, room_id, events):
        """叫醒它的訊息一則發一則（不合併），每發成一則就推進游標；沒叫醒它的當成下一則的前情。
        Slack 明確拒絕就停在那一則，之後再試。"""
        room = call("GET", f"/api/rooms/{room_id}", **{"as": self.session})
        before, first = [], True
        for k, event in enumerate(events):
            if self.session not in event.get("wake", ()):
                before.append(event)
                continue
            if not first:
                time.sleep(SEND_GAP)
            first = False
            text = render(event, room["name"], before)
            try:
                got = slack("chat.postMessage", self.get_token(),
                            body={"channel": self.conf["channel"], "text": text, "unfurl_links": False})
            except SlackError as error:
                self.fail("unavailable", f"Slack 拒絕發文（{error}），#{event['seq']} 起的訊息留著，之後會再試", events[k:])
                time.sleep(dispatch.BACKOFF["unavailable"] if str(error) != "ratelimited" else 30)
                return
            except Exception as error:
                # 送出後連線斷了：不知道 Slack 收了沒有，不重送
                call("POST", "/api/ack", session=self.session, room_id=room_id, seq=event["seq"])
                self.fail("uncertain", f"#{event['seq']} 發到 Slack 後結果不確定（不會自動重送），請看頻道有沒有：{error}", [event])
                before = []
                continue
            call("POST", "/api/ack", session=self.session, room_id=room_id, seq=event["seq"])
            call("POST", "/api/touch", session=self.session)
            before = []
            self.state["sent"][got["ts"]] = {"room_id": room_id, "seq": event["seq"], "from": event.get("from"),
                                             "at": time.time(), "replied": None, "seen": [], "warned": False}
            self.save()
            self.last_sent = time.time()
            self.sent.append(self.last_sent)
            self.reported = None
            self.note("slack_sent", f"#{event['seq']} 已發到 Slack，等它回覆")

    def poll(self):
        """看每一則送出去的討論串，有它的新回覆就以它的身分貼回房間。"""
        now = time.time()
        changed = False
        for ts, row in list(self.state["sent"].items()):
            done = row["replied"] and now - row["replied"] > WATCH
            if done or now - row["at"] > KEEP:
                del self.state["sent"][ts]
                changed = True
                continue
            try:
                got = slack("conversations.replies", self.get_token(),
                            params={"channel": self.conf["channel"], "ts": ts, "limit": 100})
            except Exception as error:
                log(self.session, "讀不到 Slack 討論串", ts, error)
                continue
            call("POST", "/api/touch", session=self.session)     # 讀得到 Slack：它在線上
            for msg in got.get("messages", [])[1:]:
                if msg.get("user") != self.conf["user"] or msg["ts"] in row["seen"]:
                    continue
                text = unescape(msg.get("text", "")).strip()
                if text and self.relay(row["room_id"], text):
                    row["seen"].append(msg["ts"])
                    row["replied"] = row["replied"] or now
                    changed = True
                    self.note("slack_replied", f"#{row['seq']} 它在 Slack 回了，已貼回房間")
            if not row["replied"] and not row["warned"] and now - row["at"] > NO_REPLY:
                row["warned"] = True
                changed = True
                self.fail("no_reply", f"#{row['seq']} 發到 Slack {NO_REPLY // 60} 分鐘了還沒回（回了還是會貼回來）",
                          [{"seq": row["seq"], "from": row["from"], "room_id": row["room_id"], "wake": [self.session]}])
        if changed:
            self.save()

    def relay(self, room_id, text):
        """貼回原本那間房；它已經換房就貼到它現在的房。"""
        for target in (room_id, None):
            try:
                if target is None:
                    me = next((a for a in call("GET", "/api/overview")["agents"] if a["session"] == self.session), {})
                    target = me.get("room_id")
                    if not target or target == room_id:
                        break
                call("POST", f"/api/rooms/{target}/post", text=text, **{"as": self.session})
                return True
            except Exception as error:
                log(self.session, "貼回房間失敗", target, error)
        return False
