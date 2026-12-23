"""Slack 成員：跑在雲端、只能從 Slack 叫醒的助手（例如 ChatGPT 的 Dots）。

它連不到核心，所以轉送程式替它在房間裡收訊息、回話：
- 房間有叫醒它的訊息 → 機器人在指定的 Slack 頻道各發一則（不合併，一則對一則，看得到每則有沒有送出）。
  明確 @ 它的那一則自己帶的附件一起傳上去；判官判出來在找它的、前情裡的，附件只給檔名。
  不 @ 它：那類助手只有擁有者本人 @ 才會醒，別的機器人 @ 叫不醒；要靠它自己設的「頻道新訊息」觸發。
- 它在那一則的討論串回覆 → 以它的身分貼回房間（只收設定的那個 Slack 使用者寫的）；它附的檔案
  下載進那間房的資料夾、附在那則訊息上（類型限制跟遠端成員一樣）。
- 一直沒回 → 在房裡告訴找它的人。

設定（local.env，不進 git）：
  ROOMS_SLACK_MEMBERS="<房間身分>=<頻道 ID>:<它的 Slack 使用者 ID>"，多個用逗號分隔
  ROOMS_SLACK_TOKEN_FILE  機器人的 token 檔（預設 ~/.config/agent-rooms/slack-bot.token），
                          需要 chat:write、channels:history、files:write、files:read
  同一個身分也寫在 ROOMS_FIRE_MEMBERS：它平時睡著、不會自己看頻道（例如 Claude 的 Duet）。
  每批發到頻道後再打一次它的叫醒網址，它醒來用自己的 Slack 機器人讀頻道、在討論串回；
  回覆照樣由這裡貼回房間。它自己不用連核心，筆電也不用開入口。
"""
import html
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from rooms import dispatch, slack_emoji
from rooms.i18n import tr
from rooms.dispatch import call, log

API = "https://slack.com/api/"
TOKEN_FILE = os.path.expanduser(os.environ.get("ROOMS_SLACK_TOKEN_FILE", "~/.config/agent-rooms/slack-bot.token"))
STATE_DIR = os.path.expanduser("~/.local/state/agent-rooms/slack")
NO_REPLY = 300            # 送出後這麼久沒回，告訴找它的人
WATCH = 1800              # 回過之後這段時間內照常每 POLL 秒看（它可能分幾則回）
SLOW = 180                # 之後改成這麼久看一次，一直看到 KEEP（它隔很久才回舊串，也收得到）
FRESH = 600               # 發出後這段時間內還沒回的，每 POLL 秒看一次；超過就跟回過的一樣放慢
BUDGET = 30               # 每分鐘最多讀幾次討論串（Slack 對 conversations.replies 約每分鐘 50 次，超過回 429）
KEEP = 86400              # 沒回的最多看一天
POLL = 10                 # 多久看一次討論串
HOURLY = 3600             # 靠網址醒來的：這麼久沒叫過它就定時叫一次（固定同步原話）
SEND_GAP = 1.2
CONTEXT = 8              # 前情最多帶幾則
BOARD_CLIP = 2000         # 白板最多附幾個字
CLIP = 500               # 前情每則最多幾個字            # 連發時每則間隔（Slack 發文限制約每秒一則）
FILE_LIMIT = 25 * 1024 * 1024   # 跟核心的附件上限一樣
LONG = 3500               # Slack 超過約 4000 字可能拆成好幾則、超過 40000 字直接截掉（不報錯）：超過這個長度改附全文檔
PREVIEW = 1500            # 附全文檔時，那則文字留多少開頭
FOOTER = ("（在這則的討論串回覆，就是在這則標的那間房說話（你負責的房叫你時，人在別間也回得到）；要找房裡的人就在回覆寫 @名字。"
          "要做房間的事，在回覆裡單獨一行寫指令：/room move <房號>（換房，none 是離開）、"
          "/room files（列出這間房的資料夾）、/room get <檔名>（把那個檔傳給你），"
          "其他跟本機成員一樣：/room read、who、board（改白板 /room board --set - 下一行起寫內容）、threads、"
          "task list|claim|submit|close、off、on、role、create、hosts、quota；這些指令看的是你所在的房，要看你負責的另一間就加 --room <房號>；指令那行不會貼進房間。"
          "使用者在你 App 裡說的話用 /room said <JSON> 推上來（一筆或一串 {\"text\",\"said_at\",\"msg_id\",\"who\":\"user\"|\"agent\"}），存成你的原話紀錄，原話查核查得到；存好不回話。"
          "使用者叫你當某間房的主持：/room host <房號> --quote \"<他的原話逐字>\" --said-at <他說的時間>（卸任加 --off），原話會先存進紀錄再申請。"
          "使用者叫你開新成員：/room spawn <名字> \"<派工>\" --role \"<它在做什麼>\" --quote \"<他叫你開的原話逐字>\" --said-at <他說的時間>"
          "（可加 --account、--model、--tool <工具代號>（在那個 repo 開）、--room <房號>；派工寫成放在最後的 -，內容接在後面或下一行起），"
          "原話先存進紀錄再申請，判官判過由本機代開，開好房裡會通知你。"
          "記憶快照：/room vault <檔名> \"<JSON 字串內容>\"，放進你的個人保管區，跟原話分開；"
          "內容長的話只寫 /room vault <檔名>、把內容附成檔案（.md 等文字檔），/room said 也能只寫指令、附一個 .json 檔。"
          "一則可以寫好幾行指令，照順序做，結果合成一則回你；動作類（換房、改白板、任務認領交件、開房…）成功不另外通知，"
          "失敗或查詢類才回（每回一則都會用掉你一次觸發）。"
          "不用等房間找你：直接在這個頻道發新訊息（不回在某一串）也會貼進你所在的房，指令一樣能用）")
# 靠叫醒網址醒來的成員（頻道新訊息叫不醒它）：觸發額度那句不成立，換成這句
FOOTER_COST = ("（每回一則都會用掉你一次觸發）", "（回你的那則會再叫醒你一次）")     # 靠網址叫醒的成員換成第二句
assert FOOTER_COST[0] in FOOTER
# 使用者的私訊：第一句講的是「在標的那間房說話」，換成回在私訊裡；指令照樣能用
FOOTER_DM = ("在這則的討論串回覆，就是在這則標的那間房說話（你負責的房叫你時，人在別間也回得到）；要找房裡的人就在回覆寫 @名字。",
             "在這則的討論串回覆，就是回在使用者的私訊裡，只有他看得到；在這一串用指令查到的結果，也回在那則結果的討論串，一樣回到私訊。")
assert FOOTER_DM[0] in FOOTER
# 轉給 room 指令跑的（它的身分、核心判權限）。不放：host、spawn（要附使用者原話，各自先存原話再申請，見 host()、spawn()）、
# 保管區、刪房、發鑰匙、全域角色這類只給使用者或本機的
PASSTHROUGH = {"read", "who", "board", "threads", "close-thread", "task", "off", "on", "role", "create", "hosts", "quota"}
from rooms.identity import USER as _USER_ID, USER_NAME
IDENTITY_FLAGS = {"--session", "--user", "--as", "--" + _USER_ID}      # 換身分的參數（--<使用者 id> 是 --user 的別名）
QUOTES = str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'"})   # Slack／手機會把引號換成彎的
COMMAND = re.compile(r"^\s*/room\s+(\w+)\s*(.*?)\s*$")
FILES_SHOWN = 50          # /room files 最多列幾個（新的在前）


def members():
    """{房間身分: {"channel", "user"}}，從 ROOMS_SLACK_MEMBERS 讀。"""
    found = {}
    for entry in os.environ.get("ROOMS_SLACK_MEMBERS", "").split(","):
        session, _, rest = entry.strip().partition("=")
        channel, _, user = rest.partition(":")
        if session and channel and user:
            found[session.strip()] = {"channel": channel.strip(), "user": user.strip()}
    return found


SPLIT_AT = 3800           # Slack 把超過約 4000 字的訊息拆成好幾則（同一人、同一秒內），每段都接近 4000 字
SPLIT_GAP = 3.0


def rejoin(messages):
    """把 Slack 拆開的長訊息接回一則：前一則夠長（像是被切斷）、下一則同一人同一串、幾秒內發的，就是同一則的後半。
    接回時不加任何字（Slack 切的地方沒有吃掉字元）。沒接回的話，長的 /room said、/room vault 只會收到前 4000 字。"""
    out = []
    for msg in sorted(messages, key=lambda m: float(m["ts"])):
        prev = out[-1] if out else None
        if (prev and msg.get("user") and msg.get("user") == prev.get("user") and not msg.get("subtype")
                and msg.get("thread_ts") == prev.get("thread_ts") and len(prev.get("_tail", prev.get("text", ""))) >= SPLIT_AT
                and float(msg["ts"]) - float(prev["_last_ts"]) <= SPLIT_GAP):
            prev["text"] = prev.get("text", "") + msg.get("text", "")
            prev["_tail"], prev["_last_ts"] = msg.get("text", ""), msg["ts"]
            prev["files"] = (prev.get("files") or []) + (msg.get("files") or [])
            prev.setdefault("_parts", [prev["ts"]]).append(msg["ts"])
            continue
        out.append({**msg, "_last_ts": msg["ts"]})
    return out


def still_arriving(msg, now=None):
    """剛到、又長到像是被切斷的：後半段可能還在路上，先不處理。"""
    return len(msg.get("_tail", msg.get("text", ""))) >= SPLIT_AT and (now or time.time()) - float(msg["_last_ts"]) < SPLIT_GAP + 2


def is_dm(room_id):
    """成員對話的頻道（D1、D2…），不是房間：裡面的話只能回到裡面。"""
    return str(room_id or "").startswith("D")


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


def bare_dash(arg):
    """參數裡第一個在引號外、單獨一個字的 -（從標準輸入讀）的位置；沒有回 None。"""
    quote = None
    for i, ch in enumerate(arg.translate(QUOTES)):
        if quote:
            quote = None if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch == "-" and (i == 0 or arg[i - 1].isspace()) and (i + 1 == len(arg) or arg[i + 1].isspace()):
            return i
    return None


def informative(name, words):
    """這個指令的結果它要看（查詢類）；其他的是動作，成功就不用回。"""
    if name in ("read", "who", "threads", "hosts", "quota"):
        return True
    if name == "board":
        return "--set" not in words
    if name == "task":
        return not words or words[0] == "list"
    return False


def split_commands(text):
    """回覆裡單獨一行的 /room 指令拿出來，其他照原樣當發言。
    指令最後一個參數是 -（例如 /room board --set -、/room task submit T3 --note -）時，跟命令列一樣從「標準輸入」讀：
    這一行之後的內容全部當成它的輸入，不貼進房間。回 (發言, [(指令, 參數, 輸入或 None)])。"""
    lines, commands = [], []
    rows = text.splitlines()
    for k, line in enumerate(rows):
        m = COMMAND.match(line)
        if not m:
            lines.append(line)
            continue
        arg = m.group(2)
        if m.group(1).lower() in ("said", "vault"):
            # 推原話：後面整段（含之後的行）都是 JSON 內容，裡面的 - 或 /room 字樣不當指令
            commands.append((m.group(1).lower(), "\n".join([arg] + rows[k + 1:]).strip(), None))
            break
        at = bare_dash(arg)
        if at is not None:
            # 它那邊有時會把換行壓成空格，內容就跟在 - 後面同一行：- 之後的全部當輸入
            rest = [arg[at + 1:].strip()] if arg[at + 1:].strip() else []
            commands.append((m.group(1).lower(), arg[:at + 1].strip(), "\n".join(rest + rows[k + 1:]).strip()))
            break
        commands.append((m.group(1).lower(), arg, None))
    return "\n".join(lines).strip(), commands


def size_text(n):
    return f"{n} B" if n < 1024 else f"{n / 1024:.0f} KB" if n < 1024 * 1024 else f"{n / 1024 / 1024:.1f} MB"


def put(url, data):
    """把檔案內容傳到 Slack 給的上傳網址。"""
    with urllib.request.urlopen(urllib.request.Request(url, data=data, method="POST"), timeout=120) as resp:
        resp.read()


def download(url, token):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": "Bearer " + token}), timeout=120) as resp:
        return resp.read()


def escape(text):
    """Slack 只要跳脫這三個字元；房間裡寫的 <@U…> 這類不能變成真的 @。"""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def unescape(text):
    return html.unescape(text)


def incoming(text):
    """Slack 上寫的一則，變成房間裡的文字：表情短碼轉回 Unicode（要在 unescape 前做），再解跳脫。
    每一條從 Slack 讀訊息的路都走這裡。"""
    return unescape(slack_emoji.to_unicode(text))


def render(event, room_name, before=(), attached=(), me=None):
    """一則叫醒它的訊息；before 是同一批裡在它前面、沒叫醒它的對話，附在前面當前情。
    attached：跟這則一起傳到 Slack 的附件（rel）；其他附件只給檔名。"""
    from rooms.cli import line_for

    def one(e):
        line = line_for(e, room_name, me, slack=True)
        if e.get("files"):
            # 附件在本機：叫醒它的那則自己帶的才傳過去，其他只給檔名
            line = line.split(tr("\n〔附件〕"))[0] + "".join(
                tr("\n〔附件〕{0}（", f.get('name')) + (tr("附在這則）") if f.get("rel") in attached else tr("沒有傳過來，要看請對方 @ 你重貼）"))
                for f in e["files"])
        return line
    # 找它的那則放最前面、標清楚；前情整段包起來放後面。原本前情在前、中間只隔空行，
    # 它把整則都當前情跳過（2026-12-13 B9 補測沒回）
    parts = [tr("〔找你的，請處理〕\n") + one(event)]
    if before:
        lines = [one(e) for e in before][-CONTEXT:]
        parts.append(tr("〔前情，參考用，在上面那則之前發生〕\n") + "\n".join(l if len(l) <= CLIP else l[:CLIP] + "…" for l in lines)
                     + tr("\n〔前情結束〕"))
    return escape("\n\n".join(parts)) + "\n"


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
                    room_id, events = dispatch.batch_of(got)          # 有使用者的私訊就先單獨送
                    if len(self.sent) >= dispatch.CAP_PER_HOUR and not dispatch.is_dm(events):      # 使用者自己打的字不受次數限制
                        self.note("capped", tr("一小時內已叫醒 {0} 次，先停；訊息留著", dispatch.CAP_PER_HOUR), light=True)
                        time.sleep(60)
                    else:
                        self.deliver(room_id, events)
                if time.time() - last_poll >= POLL:
                    self.poll()
                    self.watch_channel()
                    self.hourly()
                    last_poll = time.time()
            except Exception as error:
                log(self.session, tr("Slack 成員出錯"), error)
                time.sleep(dispatch.BACKOFF["error"])

    def deliver(self, room_id, events):
        """叫醒它的訊息一則發一則（不合併），每發成一則就推進游標；沒叫醒它的當成下一則的前情。
        Slack 明確拒絕就停在那一則，之後再試。
        room_id 是它人在的那間；一批可能跨房（它負責的那間叫它的也在裡面），已讀、前情、紀錄都照訊息所在的那間算。"""
        names = {r["room_id"]: r["name"] for r in call("GET", "/api/overview")["rooms"]}
        posted = []
        try:
            self._deliver(room_id, names, events, posted)
        finally:
            self.wake(room_id, posted)

    def _deliver(self, here, names, events, posted):
        context, first = {}, True               # context：{房號: 還沒附出去的前情}，別間的對話不當這則的前情
        for k, event in enumerate(events):
            room_id = event.get("room_id") or here
            before, private = context.setdefault(room_id, []), bool(event.get("dm"))
            if event.get("from") == self.session:
                # 它自己的話（回覆裡提到自己的名字會被當成 @自己）：不送回去給它
                call("POST", "/api/ack", session=self.session, room_id=room_id, seq=event["seq"])
                continue
            if self.session not in event.get("wake", ()):
                before.append(event)
                continue
            if not first:
                time.sleep(SEND_GAP)
            first = False
            files = self.sendable(event)
            text = render(event, names, () if private else before, attached=[f["rel"] for f in files], me=self.session) + self.footer(private)
            board = "" if private else self.board(room_id)
            if board:
                text += "\n" + escape(board)
            if len(text) > LONG:
                name = tr("房間訊息-{0}-{1}.md", room_id, event['seq'])
                files = files + [{"name": name, "data": unescape(text).encode("utf-8")}]
                text = (text[:PREVIEW] + tr("…\n\n（這則太長，Slack 會截斷；全文在附檔 {0}，請讀附檔）\n", name) + self.footer(private))
            try:
                if files:
                    got = {"ts": self.upload(text, files)}
                else:
                    got = slack("chat.postMessage", self.get_token(),
                                body={"channel": self.conf["channel"], "text": text, "unfurl_links": False})
            except SlackError as error:
                self.fail("unavailable", tr("Slack 拒絕發文（{0}），#{1} 起的訊息留著，之後會再試", error, event['seq']), events[k:])
                time.sleep(dispatch.BACKOFF["unavailable"] if str(error) != "ratelimited" else 30)
                return
            except Exception as error:
                # 送出後連線斷了：不知道 Slack 收了沒有，不重送
                call("POST", "/api/ack", session=self.session, room_id=room_id, seq=event["seq"])
                self.fail("uncertain", tr("#{0} 發到 Slack 後結果不確定（不會自動重送），請看頻道有沒有：{1}", event['seq'], error), [event])
                context[room_id] = []
                continue
            call("POST", "/api/ack", session=self.session, room_id=room_id, seq=event["seq"])
            call("POST", "/api/touch", session=self.session)
            context[room_id] = []
            posted.append(event)
            if not got["ts"]:
                self.fail("uncertain", tr("#{0} 連附件發到 Slack 了，但找不到是哪一則，它的回覆不會自動貼回來", event['seq']), [event])
                continue
            try:      # 不是在等它回話的（通知、確認好了、換主持…）沒回也不提醒；問不到就照舊提醒
                quiet = not call("POST", "/api/expects_reply", room_id=room_id, seq=event["seq"],
                                 **{"as": self.session}).get("expects", True)
            except Exception:                   # noqa: BLE001
                quiet = False
            self.state["sent"][got["ts"]] = {"room_id": room_id, "seq": event["seq"], "from": event.get("from"),
                                             "at": time.time(), "replied": None, "seen": [], "warned": quiet,
                                             **({"asked": event["seq"]} if private else {})}
            self.save()
            self.last_sent = time.time()
            self.sent.append(self.last_sent)
            self.reported = None
            self.note("slack_sent", tr("#{0} 已發到 Slack", event['seq']) + (tr("（附 {0} 個檔）", len(files)) if files else "") + tr("，等它回覆"))

    def wake(self, room_id, posted):
        """設了叫醒網址的：這批發到頻道後按一次門鈴（一批一次，不是一則一次）。"""
        if not self.conf.get("fire") or not posted:
            return None
        newest, room_id = posted[-1]["seq"], posted[-1].get("room_id") or room_id
        try:
            run_id = self.ring("", room_id, newest)
        except Exception as error:
            self.fail("fire_failed", tr("訊息發到 Slack 了，但叫醒它的網址打不通（{0}）；它下次醒來看頻道還是看得到", error),
                      posted)
            return None
        self.note("fired", tr("#{0} 已發到 Slack 並叫醒它（{1}）", newest, run_id))
        return run_id

    def board(self, room_id):
        """這間房的白板：跟上次給它看的不一樣才附上（它沒辦法自己去讀）。"""
        import hashlib
        try:
            text = call("GET", f"/api/rooms/{room_id}/whiteboard", **{"as": self.session}) or ""
        except Exception as error:
            log(self.session, tr("讀不到白板"), room_id, error)
            return ""
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()
        seen = self.state.setdefault("boards", {})
        if not text.strip() or seen.get(room_id) == digest:
            return ""
        seen[room_id] = digest
        return tr("〔這間房的白板，有更新才附〕\n") + (text if len(text) <= BOARD_CLIP else text[:BOARD_CLIP] + "…")

    def sendable(self, event):
        """明確 @ 它的這則（或使用者私訊它的）自己帶的附件，在上限內、這台找得到的才傳。
        判官判出來在找它的（沒寫 @）照樣送文字，附件只給檔名：判官會判錯，檔案傳出去收不回來。"""
        from rooms.cli import file_path
        found = []
        if not event.get("dm") and self.session not in (event.get("mentions") or ()):
            return found
        for f in event.get("files") or ():
            path = file_path(f.get("rel", ""))
            try:
                if os.path.getsize(path) <= FILE_LIMIT:
                    found.append({**f, "path": path})
            except OSError:
                pass
        return found

    def upload(self, text, files):
        """附件傳到 Slack，連同文字發成頻道裡的一則；回那一則的 ts（找不到回 None）。"""
        token, ids = self.get_token(), []
        for f in files:
            if "data" in f:
                data = f["data"]
            else:
                with open(f["path"], "rb") as fh:
                    data = fh.read()
            got = slack("files.getUploadURLExternal", token, params={"filename": f.get("name") or "file", "length": len(data)})
            put(got["upload_url"], data)
            ids.append({"id": got["file_id"], "title": f.get("name") or "file"})
        slack("files.completeUploadExternal", token,
              body={"files": ids, "channel_id": self.conf["channel"], "initial_comment": text})
        for _ in range(10):                     # 那一則的 ts 要等 Slack 把檔案分享進頻道才查得到
            info = slack("files.info", token, params={"file": ids[0]["id"]})["file"]
            for kind in ("public", "private"):
                for share in (info.get("shares", {}).get(kind, {}).get(self.conf["channel"]) or ()):
                    return share["ts"]
            time.sleep(1)
        return None

    def fetch(self, f):
        """它在討論串附的檔案：下載下來，回 (名字, 內容)；不收的類型或太大回 (名字, None)。"""
        from rooms.core import Core
        name = f.get("name") or f.get("title") or "file"
        url = f.get("url_private_download") or f.get("url_private")
        if not url or (f.get("size") or 0) > FILE_LIMIT or os.path.splitext(name)[1].lower() not in Core.REMOTE_TYPES:
            return name, None
        return name, download(url, self.get_token())

    def poll(self):
        """看每一則送出去的討論串，有它的新回覆就以它的身分貼回房間。"""
        now = time.time()
        changed = False
        if now < getattr(self, "pause_until", 0):
            return                          # Slack 叫我們慢一點（429），等它說的時間過了再讀
        self.calls = [t for t in getattr(self, "calls", []) if now - t < 60]
        due = []
        for ts, row in list(self.state["sent"].items()):
            if now - row["at"] > KEEP:
                del self.state["sent"][ts]
                changed = True
                continue
            fresh = (not row["replied"] and now - row["at"] < FRESH) or (row["replied"] and now - row["replied"] < WATCH)
            if now - row.get("polled", 0) >= (POLL if fresh else SLOW):
                due.append((not fresh, -row["at"], ts))          # 新的、還在等回的先讀
        for _, _, ts in sorted(due):
            if len(self.calls) >= BUDGET:
                break
            row = self.state["sent"][ts]
            row["polled"] = now
            self.calls.append(now)
            try:
                got = slack("conversations.replies", self.get_token(),
                            params={"channel": self.conf["channel"], "ts": ts, "limit": 100})
            except urllib.error.HTTPError as error:
                if error.code == 429:
                    wait = int(error.headers.get("Retry-After") or 30)
                    self.pause_until = time.time() + wait
                    log(self.session, tr("Slack 說讀太快了，{0} 秒後再讀", wait))
                    break
                log(self.session, tr("讀不到 Slack 討論串"), ts, error)
                continue
            except Exception as error:
                log(self.session, tr("讀不到 Slack 討論串"), ts, error)
                continue
            call("POST", "/api/touch", session=self.session)     # 讀得到 Slack：它在線上
            for msg in rejoin(got.get("messages", [])[1:]):
                if msg.get("user") != self.conf["user"] or msg["ts"] in row["seen"] or still_arriving(msg):
                    continue
                text, commands = split_commands(incoming(msg.get("text", "")))
                files = []
                for f in msg.get("files") or ():
                    try:
                        files.append(self.fetch(f))
                    except Exception as error:
                        log(self.session, tr("下載它附的檔案失敗"), f.get("name"), error)
                        files.append((f.get("name") or "file", None))
                given_files, files = self.files_for_commands(commands, files)
                if (text or files) and not self.relay(row["room_id"], text, files, row.get("asked")):
                    continue                    # 貼不回去：下一輪再試（指令也還沒做）
                row["seen"].append(msg["ts"])
                row["replied"] = row["replied"] or now
                changed = True
                if text or files:
                    self.note("slack_replied", tr("#{0} 它在 Slack 回了，已貼回房間", row['seq']))
                self.batch = []
                # 私訊裡叫的指令，結果也算這段私訊的：不記的話，它回在結果底下的話會貼進它所在的房
                self.private = {k: row.get(k) for k in ("room_id", "asked")} if is_dm(row["room_id"]) else None
                try:
                    self.run_commands(commands, given_files)
                    self.flush()
                finally:
                    self.private = None
            if not row["replied"] and not row["warned"] and now - row["at"] > NO_REPLY:
                row["warned"] = True
                changed = True
                self.fail("no_reply", tr("#{0} 發到 Slack {1} 分鐘了還沒回（回了還是會貼回來）", row['seq'], NO_REPLY // 60),
                          [{"seq": row["seq"], "from": row["from"], "room_id": row["room_id"], "wake": [self.session]}])
        if changed:
            self.save()

    def watch_channel(self):
        """它自己在頻道發的新訊息（不是回在房間那一串）：先做 /room 指令，再以它的身分貼進它現在的房。
        這樣它不用等房間先找它，就能自己進房、開口、交檔案。"""
        start = self.state.get("channel_ts")
        if not start:
            self.state["channel_ts"] = f"{time.time():.6f}"       # 第一次跑：從現在起算，不補舊的
            self.save()
            return
        try:
            got = slack("conversations.history", self.get_token(),
                        params={"channel": self.conf["channel"], "oldest": start, "limit": 100})
        except Exception as error:
            log(self.session, tr("讀不到 Slack 頻道"), error)
            return
        rows = rejoin(sorted(got.get("messages", []), key=lambda m: float(m["ts"])))
        for msg in rows:
            if still_arriving(msg):
                break                           # 長訊息的後半段可能還沒到：下一圈再讀，游標不往前
            self.state["channel_ts"] = msg["_last_ts"]
            if msg.get("user") != self.conf["user"] or msg.get("subtype") in ("message_changed", "message_deleted"):
                continue
            if msg.get("thread_ts") and msg["thread_ts"] != msg["ts"]:
                continue                        # 回在某一串裡的，由 poll 照那一串處理
            text, commands = split_commands(incoming(msg.get("text", "")))
            files = []
            for f in msg.get("files") or ():
                try:
                    files.append(self.fetch(f))
                except Exception as error:
                    log(self.session, tr("下載它附的檔案失敗"), f.get("name"), error)
                    files.append((f.get("name") or "file", None))
            given_files, files = self.files_for_commands(commands, files)
            self.batch = []
            self.run_commands(commands, given_files)
            if text or files:
                room_id = self.here()
                if not room_id:
                    self.tell(None, tr("你現在不在任何房間，這則沒有貼出去。先單獨一行寫 /room move <房號> 進房，再說一次。"))
                elif self.relay(room_id, text, files):
                    self.note("slack_spoke", tr("它在 Slack 主動發言，已貼進 {0}", room_id))
            self.flush()
        if rows:
            self.save()

    def files_for_commands(self, commands, files):
        """/room vault <檔名>、/room said 沒寫內容、那則又附了檔：附件就是內容（不用轉 JSON 字串、不受 Slack 4000 字拆段影響）。
        vault 拿第一個文字類附件，said 拿第一個 .json。被指令拿走的附件不貼進房間。回 (每個指令拿到的內容, 剩下的附件)。"""
        left, given = list(files), []
        for name, arg, _ in commands:
            pick = None
            empty = name == "said" and not arg.strip() or name == "vault" and len(arg.split(None, 1)) == 1
            if empty:
                want = (".json",) if name == "said" else (".md", ".txt", ".json", ".jsonl", ".yaml", ".yml", ".csv", ".tsv")
                for i, (fname, data) in enumerate(left):
                    if data is not None and os.path.splitext(fname)[1].lower() in want:
                        pick = left.pop(i)[1].decode("utf-8", errors="replace")
                        break
            given.append(pick)
        return given, left

    def run_commands(self, commands, given_files):
        for (name, arg, given), attached in zip(commands, given_files):
            self.attached = attached
            try:
                self.command(name, arg, given)
            finally:
                self.attached = None

    def here(self):
        me = next((a for a in call("GET", "/api/overview")["agents"] if a["session"] == self.session), {})
        return me.get("room_id")

    def command(self, name, arg, given=None):
        """它在回覆裡寫的 /room 指令：用它的身分做，權限由核心判。結果要它知道的，發成頻道裡新的一則
        （會叫醒它），它在那則底下回的照樣貼回房間。"""
        log(self.session, tr("指令"), name, arg)
        try:
            if name == "move":
                target = None if arg.lower() in ("", "none", "leave", "離開") else arg.upper()      # i18n-skip
                call("POST", "/api/move", session=self.session, room_id=target, **{"as": self.session})
                self.note("slack_command", tr("它用指令換到 {0}", target or tr('不在任何房')))
                return
            if name == "said":
                return self.said(arg, given)
            if name == "vault":
                return self.vault(arg)
            if name == "host":
                return self.host(arg, given)
            if name == "spawn":
                return self.spawn(arg, given)
            room_id = self.here()
            if not room_id:
                return self.tell(None, tr("你現在不在任何房間，沒有資料夾可看。"))
            rows = call("GET", f"/api/rooms/{room_id}/files", **{"as": self.session})
            if name == "files":
                if not rows:
                    return self.tell(room_id, tr("{0} 的資料夾是空的。", room_id))
                shown = sorted(rows, key=lambda r: r.get("at") or "", reverse=True)[:FILES_SHOWN]
                lines = [f"{r['name']}｜{r.get('by_name') or tr('不明')}｜{size_text(r['size'])}｜{(r.get('at') or '')[:16].replace('T', ' ')}"
                         for r in shown]
                more = tr("\n（共 {0} 個，只列最新 {1} 個）", len(rows), FILES_SHOWN) if len(rows) > FILES_SHOWN else ""
                return self.tell(room_id, tr("{0} 的資料夾（名稱｜誰放的｜大小｜時間）：\n", room_id) + "\n".join(lines) + more
                                 + tr("\n要看哪個就回 /room get <檔名>"))
            if name == "get":
                found = [r for r in rows if r["name"] == arg or r["rel"].endswith(arg)]
                if not found:
                    return self.tell(room_id, tr("{0} 的資料夾裡沒有「{1}」，用 /room files 看有哪些。", room_id, arg))
                pick = sorted(found, key=lambda r: r.get("at") or "")[-1]
                files = self.sendable({"mentions": [self.session], "files": [pick]})
                if not files:
                    return self.tell(room_id, tr("「{0}」太大或這台找不到，傳不過去。", arg))
                return self.tell(room_id, tr("{0} 資料夾裡的 {1}（{2} 放的）", room_id, pick['name'], pick.get('by_name') or tr('不明')), files)
            if name in PASSTHROUGH:
                return self.passthrough(room_id, name, arg, given)
            self.tell(room_id, tr("不認得的指令 /room {0}；能用的是 move、files、get、", name) + tr("、").join(sorted(PASSTHROUGH)) + tr("。"))
        except Exception as error:
            self.tell(self.here() if name != "move" else None, tr("/room {0} {1} 沒做成：{2}", name, arg, error))

    def said(self, arg, given):
        """它把使用者在它自己 App 裡說的話推上來（用排程定時推一批），存成它的原話紀錄，原話查核和申請才查得到。
        它那邊會把換行壓成空格，所以內容用 JSON：一筆 {"text":…, "said_at":…, "msg_id":…, "who":"user"|"agent"} 或一串這樣的。
        存好不回話（每回一則都會用掉它一次觸發）；格式不對或存失敗才告訴它。"""
        raw = (arg + " " + (given or "")).strip().translate(QUOTES)    # 手機會把引號換成彎的
        if not raw and getattr(self, "attached", None):
            raw = self.attached                 # 附的 .json 檔就是內容
        try:
            rows = json.loads(raw)
        except ValueError as error:
            return self.tell(None, tr("/room said 後面要接 JSON（一筆物件或一串），沒讀懂：{0}。沒有存。", error))
        rows = rows if isinstance(rows, list) else [rows]
        bad, stored = [], 0
        for i, row in enumerate(rows, 1):
            if not isinstance(row, dict) or not str(row.get("text") or "").strip():
                bad.append(tr("第 {0} 筆沒有 text", i))
                continue
            try:
                got = call("POST", "/api/turns", text=str(row["text"]), said_at=str(row.get("said_at") or ""),
                           msg_id=str(row.get("msg_id") or ""), who=str(row.get("who") or "user"),
                           relay="slack", **{"as": self.session})
                stored += bool(got.get("stored"))
            except Exception as error:          # noqa: BLE001  一筆失敗不擋其他筆
                bad.append(tr("第 {0} 筆：{1}", i, error))
        log(self.session, tr("原話"), tr("{0} 筆，新存 {1}", len(rows), stored), tr("；").join(bad))
        if bad:
            self.tell(None, tr("/room said 收到 {0} 筆，新存 {1} 筆；沒存的：", len(rows), stored) + tr("；").join(bad))

    def vault(self, arg):
        """它把自己的記憶、設定寫成一份快照放進個人保管區（跟原話分開；同名檔每次存成新版本，沒變就不另存）。
        格式：/room vault <檔名> <內容>。它那邊會把換行壓成空格，內容可以寫成 JSON 字串（"第一行\\n第二行"）保住換行。"""
        import base64
        name, body = (arg.split(None, 1) + ["", ""])[:2]          # 檔名後面空格或換行都算分開
        body = body.strip()
        attached = getattr(self, "attached", None)
        if name and not body and attached is not None:
            body = attached                     # 附的檔就是內容，原樣存（不當 JSON 字串解）
        elif body.startswith('"'):
            try:
                body = json.loads(body.translate(QUOTES))
            except ValueError as error:
                return self.tell(None, tr("/room vault 的內容以引號開頭，但不是合法的 JSON 字串（{0}），沒有存。", error))
        if not name or not body:
            return self.tell(None, tr("/room vault 要寫成 /room vault <檔名> <內容>，或只寫 /room vault <檔名> 再附上檔案，沒有存。"))
        try:
            got = call("POST", "/api/vault", name=name, data=base64.b64encode(str(body).encode("utf-8")).decode(),
                       **{"as": self.session})
            log(self.session, tr("保管區"), name, got)
        except Exception as error:          # noqa: BLE001
            self.tell(None, tr("/room vault {0} 沒存成：{1}", name, error))

    def host(self, arg, given):
        """申請上任／卸任主持：附的原話先存進它的原話紀錄（它從自己 App 讀到的那句，跟 /room said 同一種），
        再用它的身分送申請，核心照常查原話、判官判意思。這樣申請當下就同步，不用等排程。"""
        import hashlib
        import shlex
        try:
            words = shlex.split(arg.translate(QUOTES))
        except ValueError as error:
            return self.tell(None, tr("/room host {0} 的引號沒有配對好（{1}），沒有申請。", arg, error))
        quote = next((words[i + 1] for i, w in enumerate(words[:-1]) if w == "--quote"), "")
        said_at = next((words[i + 1] for i, w in enumerate(words[:-1]) if w == "--said-at"), "")
        if quote:
            try:
                call("POST", "/api/turns", text=quote, said_at=said_at, who="user", relay="slack",
                     msg_id="quote-" + hashlib.sha256((said_at + quote).encode()).hexdigest()[:16], **{"as": self.session})
            except Exception as error:      # noqa: BLE001
                return self.tell(None, tr("附的原話存不進原話紀錄（{0}），沒有申請。", error))
        keep = [w for i, w in enumerate(words) if w != "--said-at" and (i == 0 or words[i - 1] != "--said-at")]
        return self.passthrough(self.here(), "host", shlex.join(keep), given)

    SPAWN_USAGE = ('/room spawn <名字> "<派工>" --role "<它在做什麼>" --quote "<使用者叫你開的原話逐字>" --said-at <他說的時間>'
                   '（可加 --account、--model、--tool <工具代號>、--room <房號>；派工長的話寫成放在最後的 -，內容接在後面或下一行起）')

    def spawn(self, arg, given):
        """申請開新成員：它是只能從 Slack 找的雲端成員，碰不到這台的帳號，不能像本機成員直接 room spawn。
        跟 host() 一樣，附的原話先存進它的原話紀錄，再用它的身分送申請；核心查原話、判官判意思，准了由本機轉送程式代開。
        沒附原話不申請，告訴它怎麼寫。"""
        import hashlib
        import shlex
        try:
            words = shlex.split(arg.translate(QUOTES))
        except ValueError as error:
            return self.tell(None, tr("/room spawn {0} 的引號沒有配對好（{1}），沒有申請。", arg, error))
        flags, rest, i = {}, [], 0
        while i < len(words):
            w = words[i]
            if w.startswith("--"):
                key, eq, val = w[2:].partition("=")
                if key not in ("role", "quote", "said-at", "account", "model", "tool", "room"):
                    return self.tell(None, tr("/room spawn 不收 --{0}；寫法：{1}。沒有申請。", key, tr(self.SPAWN_USAGE)))
                if not eq:
                    if i + 1 >= len(words):
                        return self.tell(None, tr("/room spawn 的 --{0} 後面沒有值；寫法：{1}。沒有申請。", key, tr(self.SPAWN_USAGE)))
                    i, val = i + 1, words[i + 1]
                flags[key] = val
            else:
                rest.append(w)
            i += 1
        if len(rest) != 2 or not flags.get("role"):
            return self.tell(None, tr("/room spawn 寫法：{0}。沒有申請。", tr(self.SPAWN_USAGE)))
        name, text = rest
        if text == "-":
            text = (given or "").strip()
            if not text:
                return self.tell(None, tr("/room spawn 的派工寫了 -，但後面沒有內容（下一行起寫），沒有申請。"))
        quote, said_at = flags.get("quote", "").strip(), flags.get("said-at", "").strip()
        if not quote:
            return self.tell(None, tr("開新成員要附使用者叫你開的原話，核心查得到他說過、判官判過才開：{0}。沒有申請。", tr(self.SPAWN_USAGE)))
        room_id = (flags.get("room") or "").upper() or self.here()
        if not room_id:
            return self.tell(None, tr("你現在不在任何房間；用 --room <房號> 指定要在哪間開。沒有申請。"))
        try:
            call("POST", "/api/turns", text=quote, said_at=said_at, who="user", relay="slack",
                 msg_id="quote-" + hashlib.sha256((said_at + quote).encode()).hexdigest()[:16], **{"as": self.session})
        except Exception as error:      # noqa: BLE001
            return self.tell(room_id, tr("附的原話存不進原話紀錄（{0}），沒有申請。", error))
        try:
            got = call("POST", f"/api/rooms/{room_id}/spawn", name=name, role=flags["role"], text=text, quote=quote,
                       account=flags.get("account", ""), model=flags.get("model", ""), tool_id=flags.get("tool", ""),
                       relay="slack", **{"as": self.session})
        except Exception as error:      # noqa: BLE001  被擋的原因（查不到原話、判官判不過、權限）要讓它知道
            log(self.session, tr("申請開成員"), name, tr("被擋"), error)
            return self.tell(room_id, tr("/room spawn {0}：沒有申請成（{1}）", name, error))
        log(self.session, tr("申請開成員"), name, (got or {}).get("id"))
        # 准了不另外回話：開好或沒開成，房裡會通知、叫醒它（省一次觸發）

    def passthrough(self, room_id, name, arg, given):
        """其他房間操作：用它的身分跑同一支 room 指令（本機成員用的那支），權限、檢查全照核心，結果整段回給它。"""
        import shlex
        import subprocess
        try:
            words = shlex.split(arg.translate(QUOTES))
        except ValueError as error:
            return self.tell(room_id, tr("/room {0} {1} 的引號沒有配對好（{2}），沒有執行。", name, arg, error))
        if "-" in words and not (given or "").strip():
            return self.tell(room_id, tr("/room {0} {1}：寫了 -，但後面沒有內容（- 之後同一行或下一行起寫），沒有執行。", name, arg))
        bad = [w for w in words if w.split("=")[0] in IDENTITY_FLAGS]
        if bad:
            return self.tell(room_id, tr("/room 指令一律用你自己的身分，不能加 {0}；沒有執行。", tr('、').join(bad)))
        argv = [os.path.join(dispatch.ROOT, "bin", "room"), name, *words, "--session", self.session]
        try:
            done = subprocess.run(argv, input=given or "", capture_output=True, text=True, timeout=180,
                                  cwd=os.path.expanduser("~"))
            out = (done.stdout + ("\n" + done.stderr if done.stderr.strip() else "")).strip() or tr("（沒有輸出）")
            ok = done.returncode == 0
            status = tr("完成") if ok else tr("沒做成（代碼 {0}）", done.returncode)
        except subprocess.TimeoutExpired:
            ok, out, status = False, tr("三分鐘沒跑完，停掉了"), tr("沒做成")
        log(self.session, tr("指令結果"), name, status)
        if ok and not informative(name, words):
            return                          # 成功的動作不另外叫醒它：房間紀錄看得到，觸發次數留給要看結果的
        head = tr("/room {0} {1}：{2}\n", name, arg, status)
        if len(out) > LONG:
            fname = tr("room-{0}-結果.txt", name)
            return self.tell(room_id, head + out[:PREVIEW] + tr("…\n（結果太長，全文在附檔 {0}）", fname),
                             [{"name": fname, "data": out.encode("utf-8")}])
        self.tell(room_id, head + out)

    def flush(self):
        """同一則裡的指令結果合成一則送出：每發一則就用掉它一次觸發（頻道新訊息會叫醒的平台每小時約 30 次；
        靠網址叫醒的也是每則按一次門鈴），用完就叫不醒。"""
        batch, self.batch = self.batch, None
        if batch:
            room_id = next((r for r, _, _ in batch if r), None)
            self.tell(room_id, "\n\n".join(t for _, t, _ in batch), [f for _, _, fs in batch for f in fs])

    def tell(self, room_id, text, files=()):
        """發一則新的給它（會叫醒它）；它在那則底下回的貼回 room_id（沒有就貼到它現在的房）。
        正在處理同一則裡的指令時先收著，處理完由 flush 合成一則。"""
        if getattr(self, "batch", None) is not None:
            self.batch.append((room_id, text, list(files)))
            return
        private = getattr(self, "private", None) or {}
        room_id = private.get("room_id") or room_id
        body = escape(text) + "\n" + self.footer(is_dm(room_id))
        ts = self.upload(body, files) if files else slack(
            "chat.postMessage", self.get_token(), body={"channel": self.conf["channel"], "text": body})["ts"]
        if ts:
            self.state["sent"][ts] = {"room_id": room_id or self.here(), "seq": tr("指令"), "from": None,
                                      "at": time.time(), "replied": None, "seen": [], "warned": True,
                                      **({"asked": private["asked"]} if private.get("asked") else {})}
            self.save()
        self.ring(tr("指令的結果發到 Slack 了，請到頻道看"))       # 靠網址醒來的：不叫它就要等下次房裡有人找它才看得到

    def footer(self, private=False):
        text = tr(FOOTER)
        for old, new, on in ((*FOOTER_COST, self.conf.get("fire")), (*FOOTER_DM, private)):
            text = text.replace(tr(old), tr(new)) if on else text
        return text

    def hourly(self, now=None):
        """靠網址醒來的：一小時沒叫過它就叫一次，讓它把這段時間使用者在它 App 說的話推上來（固定同步）。
        它自己的排程每次是另一輪、拿不到存在專案資料夾的 token，只有被叫醒的那個它推得了。"""
        now = now or time.time()
        if not self.conf.get("fire") or now - self.state.get("rang", 0) < HOURLY:
            return None
        run_id = self.ring(tr("定時叫醒：沒有房間訊息也請把上次之後的原話用 /room said 推上來"))
        self.state["rang"] = now          # 失敗也算，一小時後再試，不要每 10 秒打一次
        self.save()
        if run_id:
            self.note("fired", tr("定時叫醒它同步原話（{0}）", run_id))      # 例行、成功：只記紀錄，不亮燈（不然每小時都冒一個「送不到」提醒）
        return run_id

    def ring(self, why, room_id=None, newest=None):
        """設了叫醒網址的才按門鈴；回平台開的那一輪的 id，沒設或失敗回 None（失敗丟例外給呼叫的人處理）。"""
        from rooms import fire
        trigger = self.conf.get("fire")
        if not trigger:
            return None
        if not getattr(self, "fire_token", None):
            with open(os.path.join(fire.TOKEN_DIR, f"fire-{self.session}.token"), encoding="utf-8") as fh:
                self.fire_token = fh.read().strip()
        where = (tr("{0} 私訊你（{1} #{2}），請到 Slack 頻道看，回在那則的討論串", USER_NAME, room_id, newest) if is_dm(room_id)
                 else tr("房間 {0} 有人找你（#{1}），請到 Slack 頻道看", room_id, newest) if room_id else why)
        try:
            run_id = fire.fire(trigger, self.fire_token, where)
            self.state["rang"] = time.time()          # 每次叫醒它都會順手同步原話，定時的從這裡重新算
            self.save()
            return run_id
        except Exception as error:
            if room_id:
                raise
            log(self.session, tr("指令結果發了但叫不醒它"), error)
            return None

    def relay(self, room_id, text, files=(), reply_to=None):
        """貼回原本那間房；它已經換房就貼到它現在的房。私訊的回答只貼回私訊，貼不進去就留著下一輪再試，不改貼到房間。
        reply_to：在回私訊的第幾則。files：[(名字, 內容或 None)]，
        有內容的放進那間房的資料夾附在訊息上，收不下來的在訊息後面註明。"""
        import base64
        for target in (room_id,) if is_dm(room_id) else (room_id, None):
            try:
                if target is None:
                    me = next((a for a in call("GET", "/api/overview")["agents"] if a["session"] == self.session), {})
                    target = me.get("room_id")
                    if not target:
                        # 原本那間沒了、它也不在任何房：沒地方貼，回覆留在 Slack（不然每 10 秒重試一整天）
                        log(self.session, tr("回覆沒地方貼（原本的房不在、它也不在任何房），留在 Slack"))
                        return True
                    if target == room_id:
                        break
                saved, skipped = [], []
                for name, data in files:
                    if data is None:
                        skipped.append(name)
                        continue
                    saved.append(call("POST", f"/api/rooms/{target}/upload", name=name,
                                      data=base64.b64encode(data).decode("ascii"), **{"as": self.session}))
                if skipped:
                    text += "".join(tr("\n〔附件〕{0}（類型不收或太大，留在 Slack）", n) for n in skipped)
                call("POST", f"/api/rooms/{target}/post", text=text, files=saved, reply_to=reply_to, **{"as": self.session})
                return True
            except dispatch.Refused as error:
                # 房間明確不收：重送一樣被拒。告訴它原因（它在 Slack 看不到房間的退件），這則就算處理完
                log(self.session, tr("房間不收"), target, error)
                clip = text if len(text) <= 120 else text[:120] + "…"
                self.tell(target, tr("房間沒有收你這則（{0}）：{1}", clip, error))
                self.note("slack_refused", tr("它在 Slack 發的一則房間不收，已在 Slack 告訴它原因"))
                return True
            except Exception as error:
                log(self.session, tr("貼回房間失敗"), target, error)
        return False
