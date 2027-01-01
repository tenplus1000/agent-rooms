"""介面的互動檢查（不在 unittest 裡跑，要有 headless Chrome）：
另開一個用暫存資料的核心，建假房間假成員，用 Chrome 除錯協定點、拖、打字，每步截圖。

  CHROME=/path/to/chrome-headless-shell python3 tests/ui_check.py
截圖在印出來的暫存資料夾裡。自動選空埠，也能用 UI_CHECK_PORT 指定。英文介面在 tests/ui_check_en.py。

分成一段一段（--list 看段名）。每段都從同一份起始資料開始：新的測試核心、新的分頁，只有 Chrome 共用。
所以單跑一段、照順序全跑、分幾組同時跑，結果都一樣；要加檢查就放進相關的段，或自己開一段（見 docs/testing.md）。

  python3 tests/ui_check.py --only 私訊,截止日      只跑名字裡有這些字的段
  python3 tests/ui_check.py -j 1                    一段一段跑（預設看 CPU 和現在剩的記憶體分組）

只有每一項都跑完才印通過（tests/ui_tally.py）。預計項數寫在每一段的 @section 上：上次完整跑的數。
不用數原始碼裡的 check（迴圈、手機和電腦各跑一次，數不準），也不記在檔案裡（新的副本沒有上次）。
加減檢查時跟著改；忘了改，跑完會說是哪一段對不上。
"""
import argparse, base64, contextlib, glob, io, json, os, re, select, socket, socketserver, subprocess, sys, tempfile, threading, time, traceback
import urllib.error, urllib.parse, urllib.request
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "adapters", "codex_cli"))
from cli_bridge import WS  # noqa: E402
from clean_env import clean  # noqa: E402
from ui_tally import Tally, scratch  # noqa: E402

tally = Tally(0)

JOBS = 3                     # 預設最多分幾組；TEAM_MB：一組（Chrome＋核心）算多少記憶體。實測和理由見 docs/testing.md
TEAM_MB = 500
FAKE_LOCAL = """
import json, os
from rooms import local
waiting = [{"id": "s1", "title": "這個對話改掛到「甲」？", "reason": "連續 3 個", "evidence": []},
           {"id": "s2", "title": "這個對話改掛到「乙」？", "reason": "連續 3 個", "evidence": []}]
local.caps = lambda: {"acc": True, "jl": True, "new": True, "window_accounts": {"claude": ["claude", "claude2"], "codex": ["codex"]}}
OPENED = os.environ["OPENED_FILE"]               # 「開視窗」送來的對話與帳號寫進這個檔，測試讀它
def open_window(session, account=""):
    json.dump({"session": session, "account": account}, open(OPENED, "w", encoding="utf-8"))
    return {"opened": True}
local.open_window = open_window
def new_conversation(kind, account="", cwd=""):   # 不真的開視窗：記下送來的，登記一個像剛開好的對話
    json.dump({"kind": kind, "account": account, "cwd": cwd}, open(OPENED, "w", encoding="utf-8"))
    if cwd == "/沒有這裡":
        return {"opened": False, "why": "這台電腦上沒有這個資料夾"}
    from rooms import dispatch
    dispatch.call("POST", "/api/register", session="new-" + kind, kind=kind, name="新的" + kind, auto_name="1")
    return {"opened": True, "why": None}
local.new_conversation = new_conversation
local.window_state = lambda session: {"background": False, "pending": False}
local.badges = lambda sids: {s: (len(waiting) if s == "a1" else 0) for s in sids}
local.session_view = lambda sid: {"acc": {"status": "active", "objective": "我要整理標註", "success_criteria": "全部對過",
    "project": "/p", "parked": [], "history": [{"status": "achieved", "objective": "我要開房", "note": "開好了"}]},
    "log": "- 設定 我要整理標註", "super": [], "suggestions": waiting if sid == "a1" else []}
import os
LOOSE = os.environ["LOOSE_FILE"]                 # 掛不到點上的建議：測試中途寫進這個檔才出現
def loose(sids):
    try:
        return json.load(open(LOOSE, encoding="utf-8"))
    except (OSError, ValueError):
        return []
local.loose = loose
def decide(d):
    waiting[:] = [w for w in waiting if w["id"] != d["id"]]
    json.dump([x for x in loose([]) if x["id"] != d["id"]], open(LOOSE, "w", encoding="utf-8"))
    return {"id": d["id"], "status": d["choice"] + "ed"}
local.decide = decide
local.tool_status = lambda ports=None: {}
accts = [{"name": "claude", "kind": "claude", "home": "/h/.claude", "warn": 80, "running": 1, "running_names": ["工人A"],
          "usage": {"five_hours": {"used": 85, "resets_at": "2026-10-28T20:00:00+00:00"}, "week": {"used": 30}}},
         {"name": "codex", "kind": "codex", "home": "/h/.codex", "warn": 80, "running": 0, "usage": {"error": "這個帳號沒有登入"}}]
local.accounts_view = lambda force=False: accts
from rooms import quota
def upsert(d):
    accts.append({"name": d["name"], "kind": d["kind"], "home": d["home"], "warn": 80, "running": 0, "usage": {}})
quota.upsert = upsert
# 不看、不改這台電腦真的剪貼簿和設定
from rooms import clipwatch
clipwatch.background = lambda: None
clipwatch.SETTING = OPENED + ".clipsync"
clipwatch.sources = lambda: [("lines", ["true"])]
from rooms import owner_key
owner_key.DIR = OPENED + ".owner"      # 不讀、不寫這台電腦真的鑰匙檔
local.serve(int(os.environ["HELPER_PORT"]))
"""
quiet = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
home = throwaway = data = OUT = ""                             # home：截圖和分組的結果；throwaway：用完就丟的（Chrome、核心）；data：現在這一段的核心資料
core = chrome = fake = ws = None


def spawn_core():
    return tally.spawn([sys.executable, "-m", "rooms.server"], env=env, **quiet)


def call(method, path, **p):
    p.setdefault("as", "user")
    url = BASE + path
    data_ = None
    if method == "GET":
        url += "?" + urllib.parse.urlencode(p)
    else:
        data_ = json.dumps(p).encode()
    # 測試裡用使用者身分發的話當成在房間網頁上打的（跟瀏覽器一樣帶同源標頭），截圖才不會標「經由 本機程式」
    req = urllib.request.Request(url, data=data_, method=method,
                                 headers={"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"})
    return json.loads(urllib.request.urlopen(req).read())["result"]


def call_raw(method, path, **p):
    """跟 call 一樣，但被擋下時回 (狀態碼, 內容)，用來檢查核心拒絕。"""
    p.setdefault("as", "user")
    req = urllib.request.Request(BASE + path, data=json.dumps(p).encode(), method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def seed():
    """每一段開始時的房間和成員。"""
    global r1, r2
    for sid, name in (("a1", "主持甲"), ("a2", "工人A"), ("a3", "工人B"), ("a4", "散客"), ("m", "修房"), ("r", "管家")):
        call("POST", "/api/register", session=sid, kind="claude", name=name)
    call("POST", "/api/global", session="m", kind="maintainer", alias="維修")
    call("POST", "/api/global", session="r", kind="resident", alias="總管")
    r1 = call("POST", "/api/rooms", name="專案甲", owner="a1")["room_id"]
    r2 = call("POST", "/api/rooms", name="專案乙")["room_id"]
    for sid in ("a1", "a2", "a3"):
        call("POST", "/api/move", session=sid, room_id=r1, **{"as": sid})
    call("POST", "/api/touch", session="a4")
    call("POST", "/api/register", session="c1", kind="dots", name="雲端甲", platform="ChatGPT")   # 雲端助理：登記了平台
    call("POST", "/api/move", session="c1", room_id=r2, **{"as": "c1"})


CDP_WAIT = 120               # 瀏覽器回一個呼叫最多等多久：平常幾毫秒，整台很忙時（負載 18）有過超過 30 秒的


class TcpWS(WS):
    def __init__(self, url):
        host, rest = url[len("ws://"):].split("/", 1)
        h, p = host.split(":")
        self.timeout, self.buf, self.serial = 30, b"", 0
        self.sock = socket.create_connection((h, int(p)))
        self.deadline = time.monotonic() + CDP_WAIT
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET /{rest} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {key}\r\n\r\n").encode())
        while b"\r\n\r\n" not in self.buf:
            self._read()
        self.buf = self.buf.split(b"\r\n\r\n", 1)[1]

    def cdp(self, method, **params):
        self.serial += 1
        rid = self.serial
        self.deadline = time.monotonic() + CDP_WAIT
        self.send({"id": rid, "method": method, "params": params})
        while True:
            msg = self.recv()
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg.get("result", {})


def targets():
    return json.loads(urllib.request.urlopen(f"http://127.0.0.1:{DEBUG}/json").read())


def start_chrome():
    global chrome, ws
    path = os.environ.get("CHROME") or next(iter(sorted(glob.glob(os.path.expanduser(
        "~/.cache/ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell")))), "")
    if not path:
        sys.exit("找不到 headless Chrome：用 CHROME=<路徑> 指定")
    chrome = tally.spawn([path, "--no-sandbox", "--hide-scrollbars", f"--remote-debugging-port={DEBUG}", "--window-size=1400,900",
                          # http 非安全來源的對照：同一個核心用不是 localhost 的名字開，瀏覽器就不給 service worker／推播
                          "--host-resolver-rules=MAP rooms-http.test 127.0.0.1",
                          f"--user-data-dir={throwaway}/chrome", "about:blank"], **quiet)
    end = time.monotonic() + 15
    while True:
        try:
            ws = TcpWS(next(t for t in targets() if t["type"] == "page")["webSocketDebuggerUrl"])
            return
        except (OSError, StopIteration):
            if chrome.poll() is not None:
                raise RuntimeError("Chrome 一開就結束了")
            if time.monotonic() > end:
                raise
            time.sleep(0.05)


def fresh(name):
    """一段的開頭：上一段的核心、假小幫手、分頁、瀏覽器裡存的東西都不留，換一份新的起始資料。"""
    global data, fake, ws
    for old in (fake, core):
        if old is not None and old.poll() is None:
            old.terminate(); old.wait(timeout=10)
    fake = None
    data = tempfile.mkdtemp(prefix="data-", dir=throwaway)
    env["ROOMS_DATA"] = data
    old, target = ws, ws.cdp("Target.createTarget", url="about:blank", width=1400, height=900)["targetId"]
    before = [t["id"] for t in targets() if t["type"] == "page" and t["id"] != target]
    ws = TcpWS(next(t for t in targets() if t["id"] == target)["webSocketDebuggerUrl"])
    for page in before:
        ws.cdp("Target.closeTarget", targetId=page)
    old.sock.close()
    for origin_ in (BASE, f"http://127.0.0.1:{REMOTE}", f"http://rooms-http.test:{PORT}"):
        ws.cdp("Storage.clearDataForOrigin", origin=origin_, storageTypes="all")
    ws.cdp("Browser.resetPermissions")
    ws.cdp("Page.bringToFront")
    start_core(); seed()
    ws.cdp("Emulation.setEmulatedMedia", features=[{"name": "prefers-reduced-motion", "value": "reduce"}])   # 系統設了減少動態：導覽換步不播動畫
    # 初始頁面也不能連到測試機上的真小幫手。
    ws.cdp("Network.enable")
    ws.cdp("Network.setBlockedURLs", urls=["http://127.0.0.1:8777/*"])
    ws.cdp("Page.navigate", url=BASE + "/"); wait_load()


shot_n = [0]


def shot(name, **params):
    shot_n[0] += 1
    png = base64.b64decode(ws.cdp("Page.captureScreenshot", **params)["data"])
    path = f"{OUT}-{shot_n[0]}-{name}.png"
    open(path, "wb").write(png)
    print("截圖", path)
    return path


def js(expr):
    got = ws.cdp("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
    return got.get("result", {}).get("value")


def center(selector):
    return js(f"""(() => {{ const n = document.querySelector({json.dumps(selector)}); if (!n) return null;
        const b = n.getBoundingClientRect(); return [b.left + b.width / 2, b.top + b.height / 2]; }})()""")


def mouse(kind, x, y, mods=0):
    ws.cdp("Input.dispatchMouseEvent", type=kind, x=x, y=y, button="left", clickCount=1, modifiers=mods)


def click(x, y):
    send_all(*(("Input.dispatchMouseEvent", dict(type=kind, x=x, y=y, button="left", clickCount=1, modifiers=0)) for kind in ("mousePressed", "mouseReleased")))


def send_all(*steps):
    """一串動作一次送出，再等全部回覆。一個一個等的話，電腦忙時動作之間會被拖開：連點變成兩次單點、路過變成停住。"""
    waiting = set()
    for method, params in steps:
        ws.serial += 1
        waiting.add(ws.serial)
        ws.send({"id": ws.serial, "method": method, "params": params})
    ws.deadline = time.monotonic() + CDP_WAIT
    while waiting:
        msg = ws.recv()
        if msg.get("id") in waiting:
            waiting.remove(msg["id"])
            if "error" in msg:
                raise RuntimeError(msg["error"])


def drag(a, b, mods=0):
    """拖過去就放開，在終點不停留：最後三步和放開一次送出。"""
    mouse("mouseMoved", *a, mods); mouse("mousePressed", *a, mods)
    at = [(a[0] + (b[0] - a[0]) * k / 10, a[1] + (b[1] - a[1]) * k / 10) for k in range(1, 11)]
    for x, y in at[:7]:
        mouse("mouseMoved", x, y, mods)
        time.sleep(0.03)
    send_all(*(("Input.dispatchMouseEvent", dict(type=kind, x=x, y=y, button="left", clickCount=1, modifiers=mods))
               for kind, (x, y) in [("mouseMoved", p) for p in at[7:]] + [("mouseReleased", b)]))
    settle(1.2)


def type_text(text):
    ws.cdp("Input.insertText", text=text)


def key(k):
    code = {"Enter": 13, "Escape": 27, "ArrowLeft": 37, "ArrowRight": 39, "ArrowUp": 38, "ArrowDown": 40}[k]
    for event in ("keyDown", "keyUp"):
        ws.cdp("Input.dispatchKeyEvent", type=event, key=k, code=k, windowsVirtualKeyCode=code)


# ── 等待：等到畫面真的好了就往下，不寫死秒數（原本的秒數當上限，不會比以前慢）──
# 安靜 0.1 秒＝頁面自己跑過五輪 20 毫秒都沒動。不看時鐘：電腦凍住再醒來時，時鐘走了、頁面還沒處理積著的事
QUIET_JS = """(() => { if (!window.__q) { const q = window.__q = { busy: 0, calm: 0 };
  const f = window.fetch; window.fetch = (...a) => { q.busy++; return f(...a).finally(() => { q.busy--; q.calm = 0; }); };
  new MutationObserver(() => { q.calm = 0; }).observe(document, { subtree: true, childList: true, attributes: true, characterData: true });
  addEventListener('scroll', () => { q.calm = 0; }, { capture: true, passive: true });      // 慣性捲動不改內容，但東西的位置還在動
  setInterval(() => { q.calm++; }, 20); }
  return window.__q.busy === 0 && window.__q.calm >= 5; })()"""


class Awake(threading.Thread):
    """等待的上限用的時鐘：電腦真的有在跑的秒數。

    WSL 會整台凍住幾秒到十幾秒（12-24 量到一次 12.9 秒，全部程式加起來不到半顆 CPU），照牆上的鐘算，
    上限在凍住時就用完了，頁面根本沒機會動。每 0.05 秒走一格，隔太久才輪到它就只算 0.25 秒。"""

    def __init__(self):
        super().__init__(daemon=True)
        self.now, self.lost = 0.0, 0.0
        self.start()

    def run(self):
        last, tick = time.monotonic(), threading.Event()
        while True:
            tick.wait(0.05)
            now = time.monotonic()
            self.now += min(now - last, 0.25)
            self.lost += max(now - last - 0.25, 0)
            last = now


awake = Awake()


def settle(cap=1.5):
    """沒有請求在跑、從現在起畫面 0.1 秒沒變就回來；最多等 cap 秒（至少 5 秒）。
    從現在起算：剛做的動作可能過幾十毫秒才動到畫面（打字後的搜尋、存檔），不能拿動作之前的安靜當成已經好了。"""
    end = awake.now + max(cap, 5)                 # 至少 5 秒：安靜了就回來，平常用不到；一兩秒的上限在電腦忙時會先到
    js("window.__q && (window.__q.calm = 0)")
    while awake.now < end:
        if js(QUIET_JS):
            return
        time.sleep(0.03)


def until(expr, cap=5):
    """等到 expr（頁面上的 JS）成立；最多 cap 秒。看板每 3 秒才重抓一次，用 API 改了要等它畫出來。"""
    end = awake.now + cap
    while awake.now < end and not js(expr):
        time.sleep(0.1)
    settle(0.5)


def sync(cap=4.5):
    """核心那邊變了：叫頁面馬上重抓一次（不等每 2.5 秒那一輪），再等畫面畫好。"""
    js("Promise.resolve(typeof refresh === 'function' && refresh()).then(() => 1, () => 1)")
    settle(cap)


def wait_load(cap=8):
    end = awake.now + cap
    time.sleep(0.2)
    while awake.now < end and not js("document.readyState === 'complete' && typeof S === 'object' && !!S.ov"):
        time.sleep(0.05)
    settle(2)


def roombar_clear():
    """職位選單那排按鈕：每顆的中心點和左緣，最上面的元素都要是按鈕本身；整排範圍內也不能疊著別的看得見的東西
    （藏在按鈕縫隙、後面露出一截的也算）。底下的地圖不算。"""
    return js("""(() => { const bar = document.getElementById('roombar'), bs = [...bar.querySelectorAll('button')];
        if (!bs.length) return false;
        const top = bs.every(b => { const r = b.getBoundingClientRect(), y = r.top + r.height / 2;
            return [r.left + r.width / 2, r.left + 2].every(x => { const t = document.elementFromPoint(x, y); return t && b.contains(t); }); });
        const r = bar.getBoundingClientRect(), skip = new Set([document.documentElement, document.body, ...['stage', 'world', 'svg', 'overlay'].map(i => document.getElementById(i))]);
        let clean = true;
        for (let x = r.left + 1; x < r.right; x += 4) for (let y = r.top + 1; y < r.bottom; y += 4)
            for (const n of document.elementsFromPoint(x, y))
                if (!skip.has(n) && !bar.contains(n) && !n.closest('#svg')) clean = false;
        return top && clean; })()""")

SECTIONS = {}                # 段名 -> (預計項數, 函式)，順序就是一段一段跑的順序
SLOW = set()                 # 要跑二十秒以上的：分組時先跑
done = []                    # 現在這一段跑過的項目


def section(name, expected, slow=False):
    def keep(run):
        SECTIONS[name] = (expected, run)
        if slow:
            SLOW.add(name)
        return run
    return keep


def device(mobile):
    """換成手機或電腦的畫面大小和觸控。"""
    ws.cdp("Emulation.setDeviceMetricsOverride", width=412 if mobile else 1400, height=860 if mobile else 900, deviceScaleFactor=1, mobile=mobile)
    ws.cdp("Emulation.setTouchEmulationEnabled", enabled=mobile, maxTouchPoints=5 if mobile else 1); settle()


def check(name, ok):
    tally.add(name, ok)
    done.append((name, bool(ok)))
    print("✓" if ok else "✗", name)


HOLD_S = .75                 # 頂列職位鈕要按多久才拿得起來（網頁的門檻是 HOLD.ms，0.6 秒），留一點餘裕
MAP_HOLD_S = .52             # 地圖上的人、房間、空白處：門檻 0.45 秒，故意不到 0.6 秒，確認沒有跟著職位鈕變久


def gesture(*fingers):
    """每根手指給 (起點 x, y, 位移 dx, dy)，用同一批觸點移動，涵蓋瀏覽器原生手勢搶走 pointer 的情形。"""
    for step in range(9):
        points = [dict(id=i, x=x + dx * step / 8, y=y + dy * step / 8)
                  for i, (x, y, dx, dy) in enumerate(fingers)]
        ws.cdp("Input.dispatchTouchEvent", type="touchMove" if step else "touchStart", touchPoints=points)
        time.sleep(0.025)
    ws.cdp("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[]); settle()


def check_deadlines(mobile):
    import datetime
    device = "手機" if mobile else "電腦"
    today = datetime.date.today()

    def due(days):
        return (today + datetime.timedelta(days=days)).isoformat()

    def press(sel):
        if mobile:
            tap(sel)
        else:
            click(*center(sel)); settle()

    ids = []
    for i, (title, status, days) in enumerate([("文化補助申請", "doing", 30), ("展覽企劃", "todo", 14), ("場地確認", "ready", None)]):
        cid = call("POST", "/api/plan", title=title, rooms=[r1], status=status, pos=dict(x=16+i*290, y=16))["id"]
        ids.append(cid)
        if days:
            call("POST", f"/api/plan/{cid}", deadline=due(days))
    cid = ids[0]
    for text, status, date in [("整理作品與展出紀錄", "doing", due(14)), ("確認經費明細", "doing", due(7)),
                               ("取得合作單位同意書", "blocked", due(3)+"T21:00"), ("核對附件", "todo", ""),
                               ("下載申請表", "done", due(-1))]:
        call("POST", f"/api/plan/{cid}/rows", text=text, room=r1, status=status, deadline=date)
    call("POST", f"/api/plan/{ids[1]}/rows", text="聯絡策展人", status="doing", deadline=due(-2))
    js("store.set('todoLayer','board'); store.set('boardGroup','room'); store.set('boardMode'," +
       ("'cols'" if mobile else "'canvas'") + "); mePanel('todo')")
    until("document.querySelectorAll('.plan-card').length === 3")
    circle = lambda key: f'[data-deadline="{key}"]'
    color = lambda key: js(f"""getComputedStyle(document.querySelector('{circle(key)}')).borderTopColor""")
    keys = [cid, cid+":1", cid+":2", cid+":3"]
    check(device + "截止日出現在卡及列的狀態鈕正下方", js(f"""(() => {{
        const keys = {json.dumps(keys)}, dates = {json.dumps([due(d) for d in (30, 14, 7, 3)])};
        return innerWidth === {412 if mobile else 1400} && keys.every((k,i) => {{
            const b = document.querySelector('[data-deadline="'+k+'"]');
            if (!b) return false;
            const r = b.getBoundingClientRect(), s = document.querySelector('[data-'+(i?'row':'card')+'status="'+k+'"]').getBoundingClientRect();
            const [,m,d] = dates[i].split('-');
            const range = document.createRange(); range.selectNodeContents(b);
            return b.textContent === Number(m)+'/'+Number(d) && range.getClientRects().length === 1 &&
                range.getBoundingClientRect().width < r.width && r.width > 0 && Math.abs(r.height-r.width)<1 &&
                r.top >= s.bottom && r.top-s.bottom < 10 && Math.abs(r.left+r.width/2-s.left-s.width/2)<2;
        }});
    }})()"""))
    check(device + "沒填日期的卡與列沒有圓圈", not visible(circle(ids[2])) and not visible(circle(cid+":4")))
    check(device + "截止日預設綠黃橘紅", [color(k) for k in keys] ==
          ["rgb(74, 222, 128)", "rgb(250, 204, 21)", "rgb(251, 146, 60)", "rgb(248, 113, 113)"])
    if visible(circle(cid)):
        flip = (lambda: None) if mobile else lambda: press("[data-planarchive]")      # 畫布上結案的列在「已結案」那份
        flip(); gray = color(cid+":5"); flip()
        check(device + "結案灰色，過期加刪除線", gray == "rgb(156, 163, 175)" and
              js(f"""getComputedStyle(document.querySelector('{circle(ids[1]+":1")}')).textDecorationLine === 'line-through'"""))
        shot(device + "截止日看板")
        if mobile:
            # 手機上卡片的小按鈕照電腦的大小畫，不被撐成 40px；手指按在按鈕外緣一點點也算按到（看不見的感應區）
            bad = js("""(() => {
                const stage = document.querySelector('.plan-stage').getBoundingClientRect();
                const bs = [...document.querySelectorAll('.plan-card button:not(.due)')].filter(b => {   // 截止日小圓本來就是圓，不算
                    const r = b.getBoundingClientRect();   // 只看整顆在看板可見範圍內的（捲到邊緣外的點不到是正常的）
                    return b.offsetParent && r.top >= stage.top && r.bottom + 8 <= stage.bottom;
                });
                if (!bs.length) return ['沒有按鈕'];
                return bs.flatMap(b => {
                    const r = b.getBoundingClientRect();
                    if (r.height >= 34) return [b.textContent + ' 高 ' + Math.round(r.height)];
                    const hit = document.elementFromPoint(r.left + r.width / 2, r.bottom + 4);
                    return !hit || hit === b || b.contains(hit) || hit.closest('.plan-card button') ? [] :
                        [b.textContent + ' 外圍按到 ' + hit.tagName + '.' + hit.className];
                });
            })()""")
            check("手機看板卡片按鈕不撐胖、外圍仍按得到", bad == [])
            if bad:
                print("  ", bad[:6])
        sel = circle(cid+":3")
        if mobile:
            x, y = center(sel)
            ws.cdp("Input.dispatchTouchEvent", type="touchStart", touchPoints=[dict(x=x, y=y)])
            time.sleep(.65)
        else:
            mouse("mouseMoved", *center(sel)); settle()
        check(device + "長按或移入顯示日期時間與剩餘天數", visible("[data-duetip]") and
              js(f"document.querySelector('[data-duetip]').innerText.includes('{due(3)} 21:00') && document.querySelector('[data-duetip]').innerText.includes('天')"))
        if mobile:
            ws.cdp("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[]); settle()
        else:
            mouse("mouseMoved", 1, 1); settle()
        press(sel)
        check(device + "點小圓編輯日期和時間", visible("[data-dueform]") and js("document.querySelector('[data-dueform] input[type=time]').value") == "21:00")
        shot(device + "設定截止日")
        js(f"document.querySelector('[data-dueform] input[type=date]').value='{due(20)}'")
        press("[data-dueform] [type=submit]")
        check(device + "修改列截止日", color(cid+":3") == color(cid+":1"))
        press("[data-duecolors]")
        shot(device + "截止日顏色")
        js("""document.querySelector('[data-colorform] input[type=number]').value = 35;
              document.querySelectorAll('[data-colorform] input[type=color]')[1].value = '#abcdef'""")
        press("[data-colorform] [type=submit]")
        check(device + "改門檻與顏色即更新並存回核心", color(cid) == "rgb(171, 205, 239)" and
              call("GET", "/api/plan")["deadline_colors"]["days"][0] == 35)
        press("[data-duecolors]"); press("[data-duereset]")
        check(device + "還原預設色", color(cid) == "rgb(74, 222, 128)")
        press(f'[data-cardstatus="{cid}"]'); press("[data-cleardue]")
        check(device + "狀態選單清除截止日", not visible(circle(cid)))
        press(f'[data-cardstatus="{cid}"]'); press("[data-editdue]")
        js(f"document.querySelector('[data-dueform] input[type=date]').value='{due(7)}'")
        press("[data-dueform] [type=submit]")
        check(device + "狀態選單設定截止日", color(cid) == color(cid+":2"))
    js("closeTop(); store.set('meTab','cal'); store.set('todoLayer','note'); store.set('boardMode','canvas'); store.set('boardGroup','status')")
    for key_ in ids:
        call("POST", f"/api/plan/{key_}/delete")
    sync()


def check_split(mobile):
    """照狀態分欄：同一張卡依細項的狀態分成幾份，各欄只列那個狀態的列；改哪一份都是改同一張卡。"""
    device = "手機" if mobile else "電腦"
    def press(sel):                                  # 手機一欄接一欄往下排，後面的欄要先捲到
        js(f"document.querySelector('{sel}').scrollIntoView({{block: 'center'}})"); settle(.3)
        tap(sel) if mobile else (click(*center(sel)), settle())
    new = lambda title, status, rows: (lambda cid: ([call("POST", f"/api/plan/{cid}/rows", text=f"{title}第 {i} 項", room=r1, status=st)
        for i, st in enumerate(rows, 1)], call("POST", f"/api/plan/{cid}", status=status), cid)[-1])(call("POST", "/api/plan", title=title, rooms=[r1])["id"])
    mix = new("手機版", "doing", ["done"] * 3 + ["ready"] * 2 + ["done", "ready", "doing", "done"])
    same = new("同一狀態", "todo", ["doing", "doing"])
    bare = new("沒有細項", "blocked", [])
    wait = new("等結案", "ready", ["done", "done"])
    shut = new("整張結案", "done", ["done", "todo"])
    ids = [mix, same, bare, wait, shut]
    # 每張卡在哪幾欄、各列哪幾號
    def where(cid):
        return js(f"""Object.fromEntries([...document.querySelectorAll('.plan-col')].flatMap(col => [...col.querySelectorAll('[data-card="{cid}"]')]
            .map(n => [col.dataset.col, [...n.querySelectorAll('[data-row]')].map(r => +r.dataset.row.split(':')[1])])))""")
    def goes(cid, want):
        until(f"document.querySelectorAll('[data-card=\"{cid}\"]').length === {len(want)}", 8)
        end = awake.now + 8
        while where(cid) != want and awake.now < end:
            time.sleep(.2)
        return where(cid) == want
    archive = lambda: press("[data-planarchive]")
    js("store.set('todoLayer','board'); store.set('boardGroup','status'); store.set('boardMode','cols'); mePanel('todo')")
    until(f"""!!document.querySelector('[data-card="{mix}"]')""")
    check(device + "：混合狀態的卡每欄一份，只列那個狀態的列、列號不變", goes(mix, {"doing": [8], "ready": [4, 5, 7]}))
    check(device + "：每一份的卡名、優先、卡狀態都一樣", js(f"""new Set([...document.querySelectorAll('[data-card="{mix}"]')]
        .map(n => ['.ptitle', '.pranks', '[data-cardstatus]'].map(q => n.querySelector(q).textContent).join('|'))).size""") == 1)
    check(device + "：細項同一狀態、沒有細項、細項全結案等結案的都只有一份",
          [where(c) for c in (same, bare, wait)] == [{"doing": [1, 2]}, {"blocked": []}, {"ready": [1, 2]}])
    check(device + "：整張結案的卡不在看板上，「已結案」算進還開著的那一份", where(shut) == {} and "已結案 2" in js("document.querySelector('[data-planarchive]').textContent"))
    shot(f"看板拆份-{device}")
    archive()
    check(device + "：已結案那邊有同一張卡、只列結案的列；整張結案的列全部",
          where(mix) == {"done": [1, 2, 3, 6, 9]} and where(shut) == {"done": [1, 2]} and where(wait) == {})
    shot(f"看板拆份已結案-{device}")
    archive()
    press(f'[data-col="ready"] [data-rowapprove="{mix}:5"]')
    until(f"""document.querySelector('[data-rowapprove="{mix}:5"]').classList.contains('on')""", 8)
    check(device + "：在其中一份勾同意，記在同一張卡的那一列", [i for i, r in enumerate(card_of(mix)["rows"], 1) if r.get("approved")] == [5])
    press(f'[data-rowstatus="{mix}:4"]'); press("[data-pickstatus=done]")
    check(device + "：列改成已結案就移走", goes(mix, {"doing": [8], "ready": [5, 7]}) and card_of(mix)["rows"][3]["status"] == "done")
    archive()
    check(device + "：移進已結案那一份", where(mix) == {"done": [1, 2, 3, 4, 6, 9]})
    archive()
    if not mobile:
        title = f'[data-col="ready"] [data-card="{mix}"] .ptitle'
        x, y = center(title)
        drag((x, y), (x + 8, y + 40)); settle(1)
        check("放回原本那欄不改卡狀態", card_of(mix)["status"] == "doing")
        drag(center(title), js("(() => { const b = document.querySelector('[data-col=\"blocked\"]').getBoundingClientRect(); return [b.left + b.width / 2, b.top + 60]; })()")); settle(1)
        check("拖其中一份是改整張卡的狀態，細項不動", card_of(mix)["status"] == "blocked"
              and [r["status"] for r in card_of(mix)["rows"]].count("ready") == 2 and goes(mix, {"doing": [8], "ready": [5, 7]}))
        check("卡沒有出現在放下的那欄時有說明", "細項照各自的狀態分欄" in js("document.body.innerText"))
        for g in ("room", "rank"):
            js(f"store.set('boardGroup','{g}'); closeTop(); mePanel('todo')")
            until(f"""!!document.querySelector('.by-{g} [data-card="{mix}"]')""")
            check(f"照{'房間' if g == 'room' else '優先'}分還是一張、列全部的細項", [len(v) for v in where(mix).values()] == [9])
    js("closeTop(); store.set('meTab','cal'); store.set('todoLayer','note'); store.set('boardGroup','status'); store.set('boardMode','canvas')")
    for cid in ids:
        call("POST", f"/api/plan/{cid}/delete")
    sync()


def check_canvas_split(mobile):
    """畫布：還開著的卡只列沒結案的細項，已結案的細項在「已結案 N」那邊的同一張卡；兩份的位置互不影響。"""
    device = "手機" if mobile else "電腦"
    press = tap if mobile else lambda sel: (click(*center(sel)), settle())
    def new(title, status, rows, x, y):
        cid = call("POST", "/api/plan", title=title, rooms=[r1], pos=dict(x=x, y=y))["id"]
        for i, st in enumerate(rows, 1):
            call("POST", f"/api/plan/{cid}/rows", text=f"{title}第 {i} 項", room=r1, status=st)
        call("POST", f"/api/plan/{cid}", status=status)
        return cid
    side = 0 if mobile else 300
    mix = new("手機版", "doing", ["done"] * 3 + ["ready", "done", "doing"], 16, 16)
    wait = new("等結案", "ready", ["done", "done"], 16 + side, 280 if mobile else 16)
    shut = new("整張結案", "done", ["done", "todo"], 16 + 2 * side, 16)
    bare = new("沒有細項", "todo", [], 16, 430)
    ids = [mix, wait, shut, bare]
    seen = lambda: js("""Object.fromEntries([...document.querySelectorAll('.plan-world [data-card]')]
        .map(n => [n.dataset.card, [...n.querySelectorAll('[data-row]')].map(r => +r.dataset.row.split(':')[1])]))""")
    def goes(want):
        end = awake.now + 8
        while seen() != want and awake.now < end:
            time.sleep(.2)
        return seen() == want
    apart = lambda: js("""(() => { const r = [...document.querySelectorAll('.plan-world [data-card]')].map(n => n.getBoundingClientRect());
        return r.every((a, i) => r.every((b, j) => i === j || a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top)); })()""")
    spots = lambda: {c: card_of(c)["pos"] for c in ids}
    count = lambda: js("document.querySelector('[data-planarchive]').textContent")
    js("store.set('todoLayer','board'); store.set('boardMode','canvas'); store.set('boardZoom',1); mePanel('todo')")
    until(f"""!!document.querySelector('[data-card="{mix}"]')""")
    check(device + "：畫布只列沒結案的細項，列號不變", goes({mix: [4, 6], wait: [], bare: []}))
    check(device + "：細項全結案的卡留在畫布，寫可以結案；沒有細項的不寫", js("[...document.querySelectorAll('[data-cardalldone]')].map(n => n.dataset.cardalldone + n.textContent).join()") == wait + "細項都已結案，可以結案")
    check(device + "：「已結案 N」算進有結案細項的卡", count() == "已結案 3")
    check(device + "：畫布上的卡不重疊", apart())
    before = spots()
    shot(f"畫布拆份-{device}")
    press("[data-planarchive]")
    check(device + "：已結案那邊各有一份、只列結案的列；整張結案的列全部", goes({mix: [1, 2, 3, 5], wait: [1, 2], shut: [1, 2]}))
    check(device + "：已結案那邊的卡不重疊", apart())
    press("[data-zoom=fit]")
    shot(f"畫布拆份已結案-{device}")
    if not mobile:
        press("[data-zoom=reset]")
        at = lambda c: js(f"""(() => {{ const n = document.querySelector('.plan-world [data-card="{c}"]'); return [n.offsetLeft, n.offsetTop]; }})()""")
        was, title = at(mix), center(f'[data-card="{mix}"] .ptitle')
        drag(title, (title[0] + 30, title[1] + 260)); settle(1)
        put = at(mix)
        call("POST", f"/api/plan/{bare}", status="blocked")                          # 別人改了，看板重抓、重畫
        time.sleep(4)
        check("已結案那邊拖得動、重抓後留在放下的地方", put != was and at(mix) == put)
    check(device + "：看已結案不會動到畫布上存的位置", spots() == before)
    press("[data-zoom=fit]")                                                         # 要點的列可能在畫面外
    press(f'[data-rowstatus="{mix}:5"]'); press("[data-pickstatus=doing]")
    check(device + "：在已結案那邊把列改回進行中，就從那份消失", goes({mix: [1, 2, 3], wait: [1, 2], shut: [1, 2]}) and card_of(mix)["rows"][4]["status"] == "doing")
    press("[data-planarchive]")
    check(device + "：回到畫布那份，卡還在原本的位置", goes({mix: [4, 5, 6], wait: [], bare: []}) and spots()[mix] == before[mix])
    press("[data-zoom=fit]")
    press(f'[data-rowstatus="{mix}:4"]'); press("[data-pickstatus=done]")
    check(device + "：畫布上把列改成已結案，就從畫布消失", goes({mix: [5, 6], wait: [], bare: []}))
    press("[data-planarchive]")
    check(device + "：出現在已結案那份", goes({mix: [1, 2, 3, 4], wait: [1, 2], shut: [1, 2]}))
    press("[data-planarchive]")
    call("POST", f"/api/plan/{wait}", status="done")
    check(device + "：整張結案就離開畫布", goes({mix: [5, 6], bare: []}) and count() == "已結案 3")
    js("closeTop(); store.set('meTab','cal'); store.set('todoLayer','note'); store.set('boardZoom',1)")
    for cid in ids:
        call("POST", f"/api/plan/{cid}/delete")
    sync()


def check_approve(mobile):
    """看板列的「同意」：本人點一下就勾、再點取消；代勾的看得到誰勾的、依據哪句，取消前先問。"""
    device = "手機" if mobile else "電腦"
    press = tap if mobile else lambda sel: (click(*center(sel)), settle())
    owner = call("GET", f"/api/rooms/{r1}")["owner"]
    said = f"{device}版的第二列跟第三列都做"
    call("POST", f"/api/rooms/{r1}/post", text=said)
    cid = call("POST", "/api/plan", title="展覽企劃", rooms=[r1], status="doing", pos=dict(x=16, y=16))["id"]
    for text, status, note in (("整理作品與展出紀錄", "doing", ""), ("聯絡策展人", "todo", "等對方回信"), ("確認場地", "todo", "")):
        call("POST", f"/api/plan/{cid}/rows", text=text, room=r1, status=status, note=note)
    rows = lambda: card_of(cid)["rows"]
    chip = lambda n: f'[data-rowapprove="{cid}:{n}"]'
    on = lambda n: js(f"""document.querySelector('{chip(n)}').getAttribute('aria-pressed')""") == "true"
    js("store.set('todoLayer','board'); store.set('boardGroup','status'); store.set('boardMode'," +
       ("'cols'" if mobile else "'canvas'") + "); store.set('boardZoom',1); mePanel('todo')")
    until(f"""!!document.querySelector('{chip(3)}')""")
    check(device + "：每一列都有同意的勾，一開始都沒勾", not any(on(n) for n in (1, 2, 3)))
    press(chip(1)); until(f"""document.querySelector('{chip(1)}').classList.contains('on')""")
    got = rows()[0].get("approved") or {}
    check(device + "：本人點一下就勾，不用附原話", on(1) and not visible(".dialog:not(.mep)") and bool(got.get("at")) and got.get("quote") == "")
    call("POST", f"/api/plan/{cid}/approve", rows=[2, 3], quote=said, **{"as": owner})
    until(f"""document.querySelector('{chip(3)}').classList.contains('on')""", 8)
    check(device + "：代勾的兩列都出現，滑過看得到依據", on(2) and on(3) and said in js(f"document.querySelector('{chip(2)}').title"))
    check(device + "：同意的勾沒有超出卡片", js(f"""[...document.querySelectorAll('[data-card="{cid}"] .pyes')].every(b => {{
        const r = b.getBoundingClientRect(), c = b.closest('.plan-card').getBoundingClientRect(); return r.width > 0 && r.left >= c.left && r.right <= c.right; }})"""))
    shot(f"看板同意-{device}")
    press(chip(1)); until(f"""!document.querySelector('{chip(1)}').classList.contains('on')""")
    check(device + "：自己勾的再點一下就取消", "approved" not in rows()[0])
    press(chip(2))
    check(device + "：取消代勾的先看依據", said in (js("[...document.querySelectorAll('.dialog')].pop().innerText") or "") and "approved" in rows()[1])
    shot(f"看板取消同意-{device}")
    press(".dialog:not(.mep) .row button:last-child"); until(f"""!document.querySelector('{chip(2)}').classList.contains('on')""")
    check(device + "：確認後只取消那一列", ["approved" in r for r in rows()] == [False, False, True])
    # 改之前同意（黃）：比對小視窗的三顆鈕、底部的復原
    box = "[...document.querySelectorAll('.dialog:not(.mep)')].pop()"
    state = lambda: (rows()[2].get("approved") or {}).get("state")
    shown = lambda cls: until(f"""document.querySelector('{chip(3)}').className === 'pyes{cls}'""", 8)
    pick = lambda text: (js(f"[...{box}.querySelectorAll('button')].find(b => b.textContent === '{text}').setAttribute('data-uipick', '1')"),
                         press("[data-uipick]"))
    undo = f'[data-approveundo="{cid}:3"]'
    call("POST", f"/api/plan/{cid}/rows/3", text="改借另一個場地", **{"as": owner}); shown(" stale")
    check(device + "：別人改了文字就變黃", state() == "stale" and "改之前同意" in js(f"document.querySelector('{chip(3)}').textContent"))
    shot(f"看板改之前同意-{device}")
    press(chip(3))
    said_box = js(f"{box}.innerText") or ""
    check(device + "：點黃色跳小視窗：原本、現在、誰改的、三顆鈕", all(t in said_box for t in (
        "原本：確認場地", "現在：改借另一個場地", call("GET", "/api/plan")["cards"][0]["rows"][2]["approved_changed_name"], "先不動", "取消同意", "同意新內容")) and state() == "stale")
    check(device + "：小視窗的三顆鈕都在畫面內、同一排", js(f"""(() => {{ const b = [...{box}.querySelectorAll('.row button')].map(x => x.getBoundingClientRect());
        return b.length === 3 && b.every(r => r.left >= 0 && r.right <= innerWidth && Math.abs(r.top - b[0].top) < 2); }})()"""))
    shot(f"看板同意比對-{device}")
    pick("先不動")
    check(device + "：先不動就維持黃，沒有復原鈕", state() == "stale" and not visible(undo))
    press(chip(3)); pick("同意新內容"); shown(" on")
    check(device + "：同意新內容變綠，底部出現復原、按得到", state() == "ok" and js(f"""(() => {{ const r = document.querySelector('{undo}').getBoundingClientRect();
        return r.bottom <= innerHeight && document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2).matches('{undo}'); }})()"""))
    shot(f"看板同意復原-{device}")
    press(undo); shown(" stale")
    check(device + "：復原回到黃", state() == "stale" and not visible(undo))
    press(chip(3)); pick("取消同意"); shown("")
    check(device + "：黃色取消後可以復原回黃", state() is None and visible(undo))
    press(undo); shown(" stale")
    check(device + "：復原後還是原本的黃色依據", state() == "stale" and rows()[2]["approved"]["old_text"] == "確認場地")
    press(chip(3)); pick("同意新內容"); shown(" on")
    check(device + "：復原鈕幾秒後自己消失", until(f"!document.querySelector('{undo}')", 9) is not False and not visible(undo))
    js("closeTop(); store.set('meTab','cal'); store.set('todoLayer','note'); store.set('boardMode','canvas')")
    call("POST", f"/api/plan/{cid}/delete")
    sync()


def check_map_fit():
    """手機地圖按「全部」：每間都在畫面內、置中、用滿寬或高；鍵盤開著按、按完鍵盤才升起也一樣。
    房名預設跟著地圖縮放；設定「地圖房名固定大小」開了才至少 11px，放不下就停在房名不相疊的比例。"""
    kept = [r["room_id"] for r in call("GET", "/api/overview")["rooms"] if not r.get("desk") and not r.get("hidden")]
    for rid in kept:
        call("POST", f"/api/rooms/{rid}/hide", hidden=1)
    made = []

    def add(name, x, y):
        rid = call("POST", "/api/rooms", name=name)["room_id"]
        made.append(rid)
        call("POST", f"/api/rooms/{rid}/pos", x=x, y=y)

    def clear():
        while made:
            call("POST", f"/api/rooms/{made.pop()}/delete")

    def size(height):
        ws.cdp("Emulation.setDeviceMetricsOverride", width=412, height=height, deviceScaleFactor=1, mobile=True); settle()

    def press():
        x, y = center("#mobileFit")
        ws.cdp("Input.dispatchTouchEvent", type="touchStart", touchPoints=[dict(x=x, y=y)])
        ws.cdp("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[]); settle()

    def look():
        return js("""(() => { const s = $('stage').getBoundingClientRect(), box = n => n.getBoundingClientRect();
            const rooms = [...document.querySelectorAll('#svg [data-room]')].map(box), names = [...document.querySelectorAll('#svg .room-label')];
            const l = Math.min(...rooms.map(b => b.left)), r = Math.max(...rooms.map(b => b.right));
            const t = Math.min(...rooms.map(b => b.top)), b = Math.max(...rooms.map(b => b.bottom)), at = names.map(box);
            return { n: rooms.length, k: S.view.k, inside: l >= s.left && r <= s.right && t >= s.top && b <= s.bottom,
                center: Math.max(Math.abs(l + r - s.left - s.right), Math.abs(t + b - s.top - s.bottom)) / 2,
                fill: Math.max((r - l) / s.width, (b - t) / s.height),
                font: Math.min(...names.map(n => parseFloat(getComputedStyle(n).fontSize))) * S.view.k,
                apart: at.every((a, i) => at.slice(i + 1).every(c => a.right <= c.left - 5 || c.right <= a.left - 5 || a.bottom <= c.top + 1 || c.bottom <= a.top + 1)) }; })()""")

    def scaled(got):
        return abs(got["font"] - 14 * got["k"]) < .01

    def good(got, n):
        names = got["font"] > 10.9 and got["apart"] if fixed else scaled(got)
        return got["n"] == n and got["inside"] and got["center"] < 3 and got["fill"] >= .85 and names

    def setting(on):
        tap("#mobileSettings"); js("document.querySelector('[data-names=on]').scrollIntoView({block: 'nearest'})"); settle()
        tap(f"[data-names={'on' if on else 'off'}]")
        pressed = js("document.querySelector('[data-names=on]')?.getAttribute('aria-pressed')")
        shot("手機設定的房名固定大小" + ("開" if on else "關"))
        tap(".mobilePanel h3 button")
        return pressed == str(on).lower()

    size(860)
    # 實際用過的一種擺法：九間錯開，左右跨約 1500 個座標單位
    spots = [(-389, 81), (-668, -114), (-679, 273), (-280, 381), (-131, -119), (-1010, 105), (219, -30), (0, 201), (-359, -400)]
    for i, at in enumerate(spots):
        add(["短名", "長一點的房間名稱", "Room name 房間"][i % 3], *at)
    sync()
    tap("#mobileSettings")
    check("手機：設定有「地圖房名固定大小」，預設關", js("document.querySelector('[data-names=off]')?.getAttribute('aria-pressed')") == "true")
    tap(".mobilePanel h3 button")
    for fixed in (False, True):
        tag = "，房名固定大小" if fixed else ""
        if fixed:
            js("$('input').blur()"); press()
            check("手機：打開「地圖房名固定大小」馬上生效，還停在「全部」", setting(True) and good(look(), 9))
        js("$('input').blur()"); press(); shut = look()
        check(f"手機：按「全部」每間都在畫面內、置中、用滿寬或高的 85%{tag or '，房名跟著地圖縮放'}", good(shut, 9))
        shot("手機全部看得到" + tag)
        js("$('input').value = '打到一半'; $('input').focus()"); size(500)
        check("手機：按完「全部」鍵盤才升起，照剩下的高度重新放好" + tag, good(look(), 9))
        shot("手機全部看得到後鍵盤升起" + tag)
        press()
        check("手機：鍵盤開著按「全部」會收鍵盤，字還在" + tag, js("document.activeElement !== $('input') && $('input').value") == "打到一半")
        size(860); again = look()
        check("手機：鍵盤開著按，結果跟收著按一樣" + tag, good(again, 9) and abs(again["k"] - shut["k"]) < .001)
        # 瀏覽器的鍵盤只蓋掉看得到的範圍，視窗大小不變
        js("document.documentElement.style.setProperty('--mobile-dock-height', '400px')"); settle()
        check("手機：視窗大小沒變、只有地圖變矮，也重新放好" + tag, good(look(), 9))
        js("syncMobileDockOffset()"); settle()
        js("S.view.x += 30; applyView()"); moved = js("JSON.stringify(S.view)"); size(500)
        check("手機：自己移過地圖之後，鍵盤升降不動他的視角" + tag, js("JSON.stringify(S.view)") == moved)
        size(860); js("$('input').value = ''; $('input').blur()")
        js("S.view.k = 1.5; applyView()")
        check("手機：放大之後房名跟著放大" + tag, scaled(look()))
    clear()
    for i in range(40):
        add(f"很長的房間名稱第{i + 1}間", i % 10 * 300, i // 10 * 300)
    sync(); press(); many = look()
    check("手機：房間多到放不下時，停在房名讀得到、不相疊的比例，置中，其餘滑過去看",
          many["n"] == 40 and not many["inside"] and many["center"] < 3 and many["font"] > 10.9 and many["apart"])
    shot("手機房間多到放不下")
    fixed = False
    check("手機：關掉「地圖房名固定大小」，40 間也全部放進畫面", setting(False) and good(look(), 40))
    clear()
    for rid in kept:
        call("POST", f"/api/rooms/{rid}/hide", hidden=0)
    sync(); js("fitMobileMap()"); settle()


def check_fixed_names():
    """電腦：同一個設定。縮小地圖時房名預設跟著縮，開了至少 11px，重新載入還在。"""
    font = "Math.min(...[...document.querySelectorAll('#svg .room-label')].map(n => parseFloat(getComputedStyle(n).fontSize))) * S.view.k"
    near = lambda want: abs(js(font) - want) < .05

    def setting(on):
        click(*center("#deskSettings")); settle()
        js("document.querySelector('[data-names=on]').scrollIntoView({block: 'nearest'})"); settle()
        click(*center(f"[data-names={'on' if on else 'off'}]")); settle()
        click(*center(".mobilePanel h3 button")); settle()

    before = js("JSON.stringify(S.view)")
    js("S.view.k = .7; applyView()")
    check("電腦：房名預設跟著地圖縮放", near(14 * .7))
    setting(True)
    check("電腦：打開「地圖房名固定大小」，縮小時房名 11px", near(11) and js("S.view.k") == .7)
    ws.cdp("Page.reload"); time.sleep(2.5); settle()
    check("電腦：重新載入後設定還在，房名一開始就是 11px", near(11))
    js("S.view.k = 1; applyView()")
    check("電腦：放大時房名照原本大小", near(14))
    js("S.view.k = .7; applyView()"); setting(False)
    check("電腦：關掉就跟著地圖縮放", near(14 * .7))
    js(f"S.view = {before}; applyView()")


def check_canvas(mobile):
    device = "手機" if mobile else "電腦"

    def inside(stage, items, count):
        return js(f"""(() => {{
            const s = document.querySelector('{stage}').getBoundingClientRect();
            const ns = [...document.querySelectorAll('{items}')];
            return ns.length === {count} && ns.every(n => {{
                const b = n.getBoundingClientRect();
                return b.width > 0 && b.left >= s.left && b.right <= s.right && b.top >= s.top && b.bottom <= s.bottom;
            }});
        }})()""")

    def move(x, y, dx, dy):
        if mobile:
            gesture((x, y, dx, dy))
        else:
            drag((x, y), (x + dx, y + dy))

    def press(selector):
        point = center(selector)
        if not point:
            return False
        if mobile:
            ws.cdp("Input.dispatchTouchEvent", type="touchStart", touchPoints=[dict(x=point[0], y=point[1])])
            ws.cdp("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
        else:
            click(*point)
        settle()
        return True

    js("fitAll(); zoomAt(.0001, innerWidth/2, innerHeight/2)"); settle()
    check(device + "地圖可縮至 5%", js("S.view.k") == .05)
    shot(device + "地圖最小")
    js("S.view.x += 50000; S.view.y -= 50000; applyView()")
    check(device + "地圖平移到遠處後一鍵找回所有房間", press("#mobileFit" if mobile else "#fit")
          and inside("#stage", "#svg [data-room]", "rooms().length"))
    js("fitAll()")

    def add(title, x, y):
        return call("POST", "/api/plan", title=title, pos=dict(x=x, y=y))["id"]

    top = add("整理需求", 20, 20)
    mid = add("安排實測", 20, 200)
    last = add("驗收", 20, 380)
    other = add("下次討論", 440, 20)
    ids = [top, mid, last, other]

    def open_board():
        js("store.set('todoLayer','board'); store.set('boardMode','canvas'); store.set('boardZoom',1); mePanel('todo')")
        until("document.querySelectorAll('.plan-world .plan-card').length === 4")

    def box(cid):
        return js(f"""(() => {{ const n = document.querySelector('[data-card="{cid}"]');
            return [n.offsetLeft, n.offsetTop, n.offsetHeight]; }})()""")

    def positions():
        return {c["id"]: c["pos"] for c in call("GET", "/api/plan")["cards"]}

    open_board()
    origin = "document.querySelector('.plan-world').getBoundingClientRect().toJSON()"
    x, y = js("(() => { const b = document.querySelector('.plan-stage').getBoundingClientRect(); return [b.left+8,b.top+8]; })()")
    if mobile:
        # 從按鈕起滑，途中別人更新看板換掉了按鈕，手指滑到畫布外才放開。
        fx, fy = center(f'[data-cardfold="{top}"]')
        ws.cdp("Input.dispatchTouchEvent", type="touchStart", touchPoints=[dict(x=fx, y=fy)])
        ws.cdp("Input.dispatchTouchEvent", type="touchMove", touchPoints=[dict(x=fx, y=fy-20)])
        call("POST", f"/api/plan/{top}", status="doing")
        updated = f"!!document.querySelector('[data-card={top}].st-doing')"
        until(updated)
        redrawn = js(updated)
        ws.cdp("Input.dispatchTouchEvent", type="touchMove", touchPoints=[dict(x=fx, y=y-40)])
        ws.cdp("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
        # 沿卡片上方的空白來回，每半趟都驗，避免完全拖不動也算過。
        start, offsets = js(origin), []
        for dx in [160, -160] * 3:
            move(x + (80 if dx > 0 else 240), y, dx, 0)
            now = js(origin)
            offsets.append((now["left"] - start["left"], now["top"] - start["top"]))
        print("手機看板每趟位移", offsets)
        check("手機看板重畫後在外放手，再左右滑三次都回到原位", redrawn and all(
            abs(px - want) < 2 and abs(py) < 2 for (px, py), want in zip(offsets, [160, 0] * 3)))
        js("document.querySelector('[data-todolayer=board]').click()"); settle()
    # 先往右下拖空白，再把第一張拖過原點。
    move(x, y, 92, 96)
    move(*center(f'[data-card="{top}"] .ptitle'), -80, -80)
    saved = positions()[top]
    ws.cdp("Page.reload"); until("typeof S !== 'undefined' && !!S.ov")
    open_board()
    check(device + "拖過原點重新整理後仍在負座標", saved["x"] < 0 and saved["y"] < 0 and box(top)[:2] == [saved["x"], saved["y"]])
    for i in range(9):
        call("POST", f"/api/plan/{top}/rows", text=f"確認第 {i+1} 項")
    until(f"""document.querySelectorAll('[data-card="{top}"] .prows li').length === 9""")
    a, b, c = map(box, ids[:3])
    saved = positions()
    check(device + "加列後連鎖推開、存回核心，旁邊的卡不動", a[1]+a[2] <= b[1] and b[1]+b[2] <= c[1]
          and saved[mid]["y"] == b[1] > 200 and saved[last]["y"] == c[1] > 380 and saved[other] == dict(x=440, y=20))
    js(f"""document.querySelector('[data-cardfold="{top}"]').click()"""); settle()
    check(device + "收合不拉回下面的卡", positions()[mid] == saved[mid])
    call("POST", f"/api/plan/{mid}", pos=dict(x=20, y=100))
    js("document.querySelector('[data-todolayer=board]').click()"); settle()
    js(f"""document.querySelector('[data-cardfold="{top}"]').click()"""); settle()
    check(device + "展開推開下面的卡", positions()[mid]["y"] == box(mid)[1] >= box(top)[1]+box(top)[2])
    # 在 5% 時移動 180 像素，相當於跨過 3600 個座標單位，超出原本 1500 的留白。
    js("for (let i=0; i<20; i++) document.querySelector('[data-zoom=out]').click()"); settle()
    before = js(origin)
    move(x, y, 180, 180)
    after = js(origin)
    check(device + "看板縮到 5% 仍能向左上平移超過舊邊界", js("store.get('boardZoom')") == .05
          and all(abs(after[k] - before[k] - 180) < 2 for k in ("left", "top")))
    check(device + "看板全部看得到", press("[data-zoom=fit]") and inside(".plan-stage", ".plan-world .plan-card", 4))
    shot(device + "看板全部看得到")
    call("POST", f"/api/plan/{other}", pos=dict(x=32000, y=-4000))
    js("document.querySelector('[data-todolayer=board]').click()"); settle()
    check(device + "看板跨 32000 單位仍可一鍵看全", press("[data-zoom=fit]") and js("store.get('boardZoom')") < .05
          and inside(".plan-stage", ".plan-world .plan-card", 4))
    js("closeTop(); store.set('meTab','cal'); store.set('todoLayer','note'); store.set('boardZoom',1)")
    for cid in ids:
        call("POST", f"/api/plan/{cid}/delete")
    sync()


def tap(sel):
    touch_at(*center(sel))


def touch_at(x, y):
    send_all(("Input.dispatchTouchEvent", dict(type="touchStart", touchPoints=[{"x": x, "y": y}])),
             ("Input.dispatchTouchEvent", dict(type="touchEnd", touchPoints=[])))
    settle(0.8)


def visible(sel):
    return js(f"[...document.querySelectorAll({json.dumps(sel)})].some(n => n.offsetWidth && n.offsetHeight)")


def back():
    js("history.back()")
    settle()


def check_app():
    """App（PWA）：localhost 算安全來源，要有 manifest、service worker、設定中的安裝與通知；http 非安全來源完全不出現。"""
    ws.cdp("Browser.grantPermissions", permissions=["notifications"], origin=BASE)
    ws.cdp("Emulation.setDeviceMetricsOverride", width=412, height=860, deviceScaleFactor=1, mobile=True)
    ws.cdp("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
    ws.cdp("Page.navigate", url=BASE + "/"); wait_load()
    manifest = js("""fetch(document.querySelector('link[rel=manifest]')?.href).then(r => r.json())
        .then(m => [m.name, m.display, m.start_url, m.icons.map(i => i.sizes + ' ' + i.purpose)], () => null)""")
    check("App：網頁帶 manifest（名稱、獨立視窗、192／512 與 maskable 圖示）", bool(manifest) and manifest[0] == "Agent Rooms"
          and manifest[1] == "standalone" and {"192x192 any", "512x512 any", "512x512 maskable"} <= set(manifest[3]))
    until("navigator.serviceWorker.getRegistration().then(r => !!(r && r.active))")
    check("App：localhost 註冊 service worker", js("navigator.serviceWorker.getRegistration().then(r => !!(r && r.active && r.active.scriptURL.endsWith('/sw.js')))"))
    js("""(() => { const e = new Event('beforeinstallprompt'); window.__installed = 0;
        e.prompt = () => { window.__installed++; }; e.userChoice = Promise.resolve({ outcome: 'accepted' });
        dispatchEvent(e); })()"""); settle()
    tap("#mobileMenu")
    check("App：手機個人抽屜不再有 App 卡", visible("#quota [data-mecard]") and not visible("#quota #appCard"))
    tap("#mobileMenu"); tap("#mobileSettings")
    until("!!document.querySelector('[data-notifyset] #pushOn')")
    check("設定：通知這行直接開關，手機有安裝鈕", visible("#installApp") and visible("[data-notifyset] #pushOn"))
    shot("手機設定的通知")
    if visible(".push-details summary"):
        tap(".push-details summary")
        check("App：面板列出可綁成對話框的房", visible(f'.mobilePanel [data-chatbind="{r1}"]') and visible(f'.mobilePanel [data-chatbind="{r2}"]'))
        shot("手機 App 面板")
        tap(f'.mobilePanel [data-chatbind="{r2}"]')
        until(f"document.querySelector('.mobilePanel [data-chatbind=\"{r2}\"]')?.getAttribute('aria-pressed') === 'true'")
        check("App：綁成對話框存到核心", next(r for r in call("GET", "/api/overview")["rooms"] if r["room_id"] == r2).get("chat") is True
              and js(f"document.querySelector('.mobilePanel [data-chatbind=\"{r2}\"]').textContent") == "會通知")
        tap(f'.mobilePanel [data-chatbind="{r2}"]')
        until(f"document.querySelector('.mobilePanel [data-chatbind=\"{r2}\"]')?.getAttribute('aria-pressed') === 'false'")
        check("App：再按取消綁定", not next(r for r in call("GET", "/api/overview")["rooms"] if r["room_id"] == r2).get("chat"))
        tap(".mobilePanel #installApp")
        check("App：按安裝叫出瀏覽器的安裝視窗，留在設定", js("__installed") == 1 and visible("[data-notifyset] #pushOn"))
    js("dispatchEvent(new Event('appinstalled'))")
    check("安裝後立即隱藏加到主畫面", not visible("[data-install]") and visible("[data-notifyset]"))
    back()
    check("從設定返回就關掉", not visible(".mobilePanel"))
    tap("#mobileSettings")
    check("重開設定仍然隱藏加到主畫面", not visible("[data-install]") and visible("[data-notifyset]"))
    back()
    insecure = f"http://rooms-http.test:{PORT}/"
    ws.cdp("Page.navigate", url=insecure); wait_load()
    tap("#mobileMenu")
    check("http：不是安全來源，沒有 service worker 也沒有 App 卡", js("isSecureContext") is False
          and js("!('serviceWorker' in navigator)") and visible("#quota") and not js("!!document.getElementById('appCard')"))
    shot("手機 http 沒有 App 選項")
    tap("#mobileMenu"); tap("#mobileSettings")
    check("http：設定的「通知」說明要用 https 或 localhost，沒有按鈕", "https" in (js("document.querySelector('[data-notifyset]')?.textContent") or "") and not visible("[data-notifyset] button"))
    ws.cdp("Emulation.setTouchEmulationEnabled", enabled=False)
    ws.cdp("Emulation.clearDeviceMetricsOverride")
    ws.cdp("Page.navigate", url=BASE + "/"); wait_load()


def check_push_text(mobile):
    """「通知顯示訊息內容」照核心登記的畫，按了把這台要不要內容送給核心；沒送成就退回去。預設不顯示。"""
    device = "手機" if mobile else "電腦"
    ws.cdp("Emulation.setDeviceMetricsOverride", width=412 if mobile else 1400, height=860 if mobile else 900, deviceScaleFactor=1, mobile=mobile)
    ws.cdp("Page.navigate", url=BASE + "/"); wait_load()
    js("""(() => { let text = false; const real = api; window.__asked = []; window.__fail = false; store.set('pushText', false);
        const sub = { endpoint: 'https://push.example.com/x', options: { applicationServerKey: new ArrayBuffer(0) }, toJSON: () => ({ endpoint: 'x' }) };
        pwa.reg = { pushManager: { getSubscription: async () => sub } }; pushHash = async () => 'me';
        Object.defineProperty(Notification, 'permission', { configurable: true, get: () => 'granted' });
        api = async (m, p, a, ...r) => { if (p === '/api/push') return { supported: true, key: '', devices: [{ id: 'me', label: '這台', service: 'x', text }] };
            if (p === '/api/push/subscribe') { if (__fail) throw new Error('斷線'); __asked.push(a.text); text = a.text; return {}; }
            return real(m, p, a, ...r); };
        openSettings(); })()""")
    button = "document.querySelector('.mobilePanel #pushText')"
    until("!!" + button)
    check(f"{device}：只有手機顯示加到主畫面，左欄沒有 App 卡", visible("[data-install]") == mobile and not js("!!$('appCard')"))
    check(f"{device}：通知內容預設不顯示，面板也寫明分組由瀏覽器決定", js(button + "?.textContent") == "不顯示"
          and "由瀏覽器和系統決定" in (js("document.querySelector('.mobilePanel').innerText") or ""))
    js(button + "?.click()"); until(button + "?.textContent === '顯示'")
    check(f"{device}：打開後告訴核心這台要內容", js("[__asked.join(), store.get('pushText')].join('|')") == "true|true")
    shot(f"{device}通知設定")
    js("__fail = true; " + button + "?.click()"); until("document.querySelector('.mobilePanel').innerText.includes('斷線')")
    check(f"{device}：沒送成就維持原樣", js(button + "?.textContent") == "顯示" and js("store.get('pushText')") is True)
    js("__fail = false; " + button + "?.click()"); until(button + "?.textContent === '不顯示'")
    check(f"{device}：關掉後告訴核心不要內容", js("__asked.at(-1)") is False and js("store.get('pushText')") is False)
    ws.cdp("Emulation.clearDeviceMetricsOverride")
    ws.cdp("Page.navigate", url=BASE + "/"); wait_load()


def check_viewing(mobile):
    """正在看的房間或私訊不跳通知：把推播直接交給真的 service worker，看它有沒有顯示。別間、回地圖、切到背景、人在別的視窗都照常。"""
    device = "手機" if mobile else "電腦"
    if mobile:
        ws.cdp("Emulation.setDeviceMetricsOverride", width=412, height=860, deviceScaleFactor=1, mobile=True)
    ws.cdp("Page.navigate", url=BASE + "/"); wait_load()
    until("navigator.serviceWorker.getRegistration().then(r => !!(r && r.active)) && !!navigator.serviceWorker.controller")
    dm = call("POST", "/api/dm", session="a2")["room_id"]; sync()
    ws.serial += 1
    ws.send({"id": ws.serial, "method": "ServiceWorker.enable", "params": {}})
    reg, ws.deadline = None, time.monotonic() + 10
    while not reg:                         # 編號在事件裡；cdp() 會把事件丟掉，所以自己收
        msg = ws.recv()
        if msg.get("method") == "ServiceWorker.workerRegistrationUpdated":
            reg = next((r["registrationId"] for r in msg["params"]["registrations"]
                        if r["scopeURL"] == BASE + "/" and not r["isDeleted"]), None)

    # headless shell 一律不准通知，所以連進 service worker，記下它要顯示哪幾則
    worker = TcpWS(next(t for t in json.loads(urllib.request.urlopen(f"http://127.0.0.1:{DEBUG}/json").read())
                        if t["type"] == "service_worker" and t["url"].startswith(BASE))["webSocketDebuggerUrl"])
    inside = lambda expr: worker.cdp("Runtime.evaluate", expression=expr, returnByValue=True)["result"].get("value")
    inside("self.__shown = []; registration.showNotification = async (title, o) => { __shown.push(o.tag); self.__body = o.body; }; 0")

    pushed = [0]

    def alerted(rid, wait=15):
        """推一則，wait 秒內有沒有跳。該跳的跳了就回來，電腦忙時晚一點也等得到；不該跳的給短的，看完那段時間。
        每則的 tag 不同：晚到的上一則不會算成這一則。"""
        pushed[0] += 1
        tag = f"{rid}-dm-{pushed[0]}"
        inside("__shown.length = 0")
        ws.cdp("ServiceWorker.deliverPushMessage", origin=BASE, registrationId=reg,
               data=json.dumps({"kind": "dm", "room": rid, "title": "工人A", "body": "工人A 在跟你對話", "tag": tag}))
        end = awake.now + wait
        while awake.now < end:
            if inside(f"__shown.includes('{tag}')"):
                return True
            time.sleep(0.05)
        return False

    for extra, wanted in (({}, "工人A 在跟你對話"), ({"text": "建好了"}, "建好了")):
        ws.cdp("ServiceWorker.deliverPushMessage", origin=BASE, registrationId=reg,
               data=json.dumps({"kind": "dm", "room": dm, "title": "工人A", "body": "工人A 在跟你對話", "tag": "text", **extra}))
        end = awake.now + 15
        while awake.now < end and inside("self.__body") != wanted:
            time.sleep(0.05)
        check(f"{device}：核心{'有' if extra else '沒'}送內容，通知就{'顯示內容' if extra else '只寫誰找你'}", inside("self.__body") == wanted)
    for place, rid in (("私訊", dm), ("房間", r1)):
        check(f"{device}：在地圖上，{place}的通知照跳", alerted(rid))
        js(f"openWin('{rid}')"); settle()
        check(f"{device}：正在看的{place}不跳通知", not alerted(rid, 1.6))
        check(f"{device}：看著{place}時，別間的通知照跳", alerted(r2))
        js("Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' })")
        check(f"{device}：{place}開著但切到背景，照跳", alerted(rid))
        js("delete document.visibilityState; document.hasFocus = () => false")
        check(f"{device}：{place}開著但人在別的視窗，照跳", alerted(rid))
        js("delete document.hasFocus")
        check(f"{device}：回到眼前又不跳", not alerted(rid, 1.6))
        js("window.__ask = viewingRoom; viewingRoom = () => { throw new Error('卡住') }")
        check(f"{device}：頁面沒回答就照跳", inside("ANSWER_MS") == 3000 and alerted(rid))      # service worker 等 3 秒才顯示：驗設定值，不量時間
        js("viewingRoom = r => { const end = performance.now() + 1500; while (performance.now() < end); return __ask(r); }")
        check(f"{device}：頁面忙著畫、1.5 秒才回答，正在看的{place}還是不跳", not alerted(rid, 2.5))
        js("viewingRoom = __ask")
        js(f"closeWin('{rid}')"); settle()
        check(f"{device}：關掉{place}後照跳", alerted(rid))
    if mobile:                             # 上下疊著兩個對話：只有最上面那個算在看
        js(f"openWin('{r1}')"); settle(); js(f"openWin('{dm}')"); settle()
        check("手機：壓在下面的那間照跳，最上面的不跳", alerted(r1) and not alerted(dm, 1.6))
        js(f"closeWin('{dm}'); closeWin('{r1}')"); settle()
    worker.sock.close()
    ws.cdp("ServiceWorker.disable")
    ws.cdp("Emulation.clearDeviceMetricsOverride")
    ws.cdp("Page.navigate", url=BASE + "/"); wait_load()


def check_reload():
    """App 沒有網址列：手機頂端下拉重新載入、設定裡的重新載入鈕、新版提示（點了才重載）、sw 帶單色 badge。"""
    ws.cdp("Emulation.setDeviceMetricsOverride", width=412, height=860, deviceScaleFactor=1, mobile=True)
    ws.cdp("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
    ws.cdp("Page.navigate", url=BASE + "/"); wait_load()
    until("navigator.serviceWorker.getRegistration().then(r => !!(r && r.active)) && !!navigator.serviceWorker.controller")
    count = lambda: js("window.__reloads")
    js("window.__reloads = 0; window.reloadPage = () => { window.__reloads++; }")
    sw = js("fetch('/sw.js').then(r => r.text())")
    check("重新載入：sw 的 showNotification 帶單色 badge（不是彩色圖示），icon 照舊", 'badge: "badge-96.png"' in sw
          and 'icon: "icon-192.png"' in sw and "__BUILD__" not in sw)
    gesture((200, 20, 0, 130)); settle()
    check("重新載入：從頁面頂端下拉過門檻就重新載入", count() == 1)
    gesture((200, 20, 0, 40)); settle()
    check("重新載入：下拉不夠遠不重載", count() == 1)
    gesture((200, 20, 0, -130)); settle()
    gesture((200, 20, 130, 40)); settle()
    check("重新載入：往上滑、橫著滑不重載", count() == 1)
    gesture((200, 450, 0, 130)); settle()
    check("重新載入：地圖上拖曳（不在頂端）不重載", count() == 1)
    shot("手機 地圖上往下拖不重載")
    tap("#mobileSettings")
    check("重新載入：設定面板有重新載入鈕", visible(".mobilePanel [data-reload]"))
    gesture((200, 20, 0, 130)); settle()
    check("重新載入：面板開著時下拉不重載", count() == 1)
    tap(".mobilePanel [data-reload]")
    check("重新載入：設定的重新載入鈕會重載", count() == 2)
    tap(".mobilePanel h3 button")
    check("重新載入：沒有新版時不顯示更新提示", not visible("#updatebar"))
    js("navigator.serviceWorker.dispatchEvent(new Event('controllerchange'))"); settle()
    check("重新載入：偵測到新版顯示提示，沒點之前不會自己重載", visible("#updatebar") and count() == 2
          and "新版本" in js("document.getElementById('updatebar').textContent"))
    shot("手機 有新版本提示")
    tap("#updatebar")
    check("重新載入：點提示才重載", count() == 3)
    ws.cdp("Emulation.setDeviceMetricsOverride", width=1400, height=900, deviceScaleFactor=1, mobile=False)
    ws.cdp("Emulation.setTouchEmulationEnabled", enabled=False); settle()
    click(*center("#deskSettings")); settle()
    check("重新載入：電腦的設定也有重新載入鈕", visible(".mobilePanel [data-reload]"))
    click(*center(".mobilePanel h3 button")); settle()
    ws.cdp("Emulation.clearDeviceMetricsOverride")
    ws.cdp("Page.navigate", url=BASE + "/"); wait_load()


def check_at_order(mobile, room, other):
    """在某間房打 @：本房成員（主持在前）→ 維修／常駐 → 分隔行「其他房間」→ 別房的人；打字篩選照樣找得到別房的人。"""
    device = "手機" if mobile else "電腦"
    box = "#input" if mobile else ".win .wform textarea"      # 手機是滿版對話，用底下那欄；電腦用視窗裡的輸入框
    def reopen(r):
        js("Object.keys(S.wins).forEach(closeWin)"); js(f"openWin('{r}')"); settle()
    reopen(room)
    js(f"document.querySelector('{box}').value = ''; document.querySelector('{box}').focus()")
    type_text("@"); settle(0.5)
    rows = js("[...document.querySelectorAll('#suggest div')].map(d => d.className === 'atsep' ? '--' + d.textContent : d.firstChild.textContent)") or []
    cut = rows.index("--其他房間") if "--其他房間" in rows else -1
    check(f"{device}@：@全部在最前、接著本房成員（主持在前）、維修／常駐", rows[:3] == ["@全部", "@主持甲", "@工人A"] and cut > 0
          and {"@工人B", "@總管", "@維修"} <= set(rows[3:cut]) and "@雲端甲" not in rows[:cut])
    check(f"{device}@：分隔行之後才是別房的人（標房名）", cut > 0 and "@雲端甲" in rows[cut + 1:]
          and "專案乙" in (js("[...document.querySelectorAll('#suggest div')].find(d => d.textContent.startsWith('@雲端甲')).textContent") or ""))
    shot(device + "@名單-本房在前")
    key("ArrowUp"); settle(0.2)
    check(f"{device}@：方向鍵會跳過分隔行", js("document.querySelector('#suggest .on').className") == "on" and js("document.querySelector('#suggest .on').textContent.startsWith('@')"))
    type_text("雲"); settle(0.4)
    typed = js("[...document.querySelectorAll('#suggest div')].map(d => d.firstChild.textContent)") or []
    check(f"{device}@：打字篩選照樣找得到別房的人、沒有分隔行", typed == ["@雲端甲"] and not visible("#suggest .atsep"))
    key("Escape"); js(f"document.querySelector('{box}').value = ''")
    reopen(other)
    js(f"document.querySelector('{box}').focus()")
    type_text("@"); settle(0.5)
    rows = js("[...document.querySelectorAll('#suggest div')].map(d => d.className === 'atsep' ? '--' + d.textContent : d.firstChild.textContent)") or []
    check(f"{device}@：換到另一間房，本房的人換成那間的", rows[:2] == ["@全部", "@雲端甲"] and rows.index("--其他房間") > 1
          and rows.index("@主持甲") > rows.index("--其他房間"))
    key("Escape"); js(f"document.querySelector('{box}').value = ''; Object.keys(S.wins).forEach(closeWin)")


def suggest_rows():
    return js("""$('suggest').style.display !== 'block' ? [] : [...document.querySelectorAll('#suggest div')]
        .map(d => d.className === 'atsep' ? '--' + d.textContent : d.firstChild.textContent)""") or []


def check_target_follows():
    """電腦：開視窗就換掉底下那欄的目標（訊息真的送到那間）、名單開著時換房會重排、專屬管道照一般房分組。"""
    r3 = call("POST", "/api/rooms", name="專案丙")["room_id"]
    call("POST", "/api/register", session="b1", kind="claude", name="乙一")
    call("POST", "/api/move", session="b1", room_id=r2, **{"as": "b1"})
    desk = call("POST", "/api/desk", session="m")["room_id"]
    call("POST", "/api/register", session="d1", kind="claude", name="管道成員")
    call("POST", "/api/move", session="d1", room_id=desk)
    call("POST", f"/api/rooms/{r2}/post", text=f"乙房訊息，見 {r1} #1", **{"as": "b1"})
    sync(); js("fitAll()"); settle(1)
    roof = lambda r: f'#svg [data-room="{r}"] [data-roof]'

    def press(sel):
        click(*center(sel)); settle(1)

    def clear():
        js("Object.keys(S.wins).forEach(closeWin); setMulti([]); $('input').value = ''; hideSuggest()"); settle(.5)

    def lands(text, room):
        """在底下那欄真的打字送出，回傳是不是只出現在那一間。"""
        press("#input"); type_text(text); settle(.3); key("Enter")
        until("!$('input').value")
        rooms_ = [r["room_id"] for r in call("GET", "/api/overview")["rooms"]]
        return [r for r in rooms_ if any(e.get("text") == text for e in call("GET", f"/api/rooms/{r}/history"))] == [room]

    def grouped(own, other):
        rows = suggest_rows()
        cut = rows.index("--其他房間") if "--其他房間" in rows else -1
        return cut > 0 and all("@" + n in rows[1:cut] for n in own) and all("@" + n in rows[cut:] for n in other)

    press(f'.bubble[data-bubble="{r2}"] .txt')
    shot("開房後底部框的送到")
    check("從泡泡開房：底部框的「送到」換成那間", "專案乙" in js("$('targetName').textContent"))
    press(roof(r2))
    check("從泡泡開房後再點地圖上那間：還是選著", js("S.sel") == r2)
    press(roof(r2))
    check("再點一次才取消選取", not js("S.sel"))
    press(roof(r2))
    check("從泡泡開房：底部框的訊息送到那間", lands("泡泡進來說的", r2))
    press(f'.win[data-win="{r2}"] .msgref')
    check("從訊息連結跳房：底部框的訊息送到那間", lands("連結進來說的", r1))
    press(f'.win[data-win="{r1}"] header button:last-child')
    press(f'.win[data-win="{r2}"] .wform textarea')
    check("點回還開著的視窗：底部框的訊息送到那間", lands("點回來說的", r2))
    press(roof(r3)); press(f'.win[data-win="{r2}"] .log')
    key("Escape"); settle(.5)
    check("點回還開著的視窗後，Esc 照樣關掉它", js("Object.keys(S.wins).length") == 0)
    clear(); press(roof(r3)); js(f"openPushedRoom('{r1}')"); settle(1)
    check("選著別間時從通知進房：底部框的訊息送到通知那間", lands("通知進來說的", r1))
    js(f"openWin('{desk}')"); settle(1)
    check("開專屬管道：底部框切到那個職位、訊息送到管道", js("S.mode") == "m" and lands("管道裡說的", desk))
    press('#outside [data-global="m"]')
    check("開專屬管道後點那顆職位鈕：還是選著", js("S.mode") == "m")
    js("openDm(S.ov.agents.find(a => a.session === 'a2'))"); settle(1)
    check("開私訊：底部框的目標不變", js("Object.values(S.wins).some(w => w.dm)") and js("S.mode") == "m" and not js("S.sel"))
    clear(); call("POST", f"/api/rooms/{r3}/hide", hidden=1); sync()
    js(f"openWin('{r3}')"); settle(1); sync()
    check("隱藏的房開著視窗：重抓後底部框照樣送到那間", lands("隱藏的房說的", r3))
    call("POST", f"/api/rooms/{r3}/hide", hidden=0); clear(); sync()

    press("#input"); type_text("@"); settle(.4)
    before = "--其他房間" in suggest_rows()
    press(roof(r1))
    shot("先打@再換房的名單")
    check("先打 @ 再選房：名單照那間重排", not before and grouped(["主持甲", "工人A", "工人B"], ["乙一", "管道成員"]))
    key("ArrowDown"); at_ = js("suggOn"); js("render()"); settle(.2)
    check("目標沒變時重畫：名單選到哪一個照舊", at_ > 0 and js("suggOn") == at_)
    press(roof(r2))
    check("名單開著再換一間：又照新的那間重排", grouped(["乙一", "雲端甲"], ["主持甲", "管道成員"]))
    press('#outside [data-global="m"]')
    shot("專屬管道的名單")
    check("專屬管道（底部框）：管道成員在最前、別房的在分隔行下", suggest_rows()[1:2] == ["@管道成員"] and grouped(["管道成員"], ["主持甲", "乙一"]))
    clear(); js(f"openWin('{desk}')"); settle(1)
    press(f'.win[data-win="{desk}"] .wform textarea'); type_text("@"); settle(.4)
    check("專屬管道（視窗裡的框）：一樣分組", suggest_rows()[1:2] == ["@管道成員"] and grouped(["管道成員"], ["主持甲", "乙一"]))
    js(f"""document.querySelector('.win[data-win="{desk}"] .wform textarea').value = ''"""); clear()


def double_tap(x, y):
    """連點兩下（頁面認得的間隔是 380 毫秒），等頁面真的收到兩次放開才往下。"""
    js("window.__taps = 0; window.__tapped ||= addEventListener('pointerup', () => { window.__taps++; }, true) || true")
    send_all(*(("Input.dispatchTouchEvent", dict(type=kind, touchPoints=points))
               for kind, points in [("touchStart", [{"x": x, "y": y}]), ("touchEnd", [])] * 2))
    until("window.__taps >= 2")
    settle(0.5)


def check_gallery_zoom(mobile, press, at, prev):
    """放大後單指／滑鼠拖曳要能平移；放大時不換張，還原後才換；頁面本身不縮放、不捲動。"""
    device = "手機" if mobile else "電腦"
    pose = """(() => { const m = new DOMMatrix(getComputedStyle(document.querySelector('.gallery img')).transform);
        return [m.a, m.e, m.f, document.querySelector('.gallery img').getBoundingClientRect().left,
                window.visualViewport.scale, scrollX + scrollY, document.querySelector('.gallery .count, .gallery output').innerText]; })()"""
    press(prev)
    check(device + "：放大前先回到中間那張", at(2))
    p0 = js(pose)
    photo = center(".gallery img")
    middle = js("[innerWidth / 2, innerHeight / 2]")      # 放大平移後，圖的中心可能在畫面邊緣，點下去會變成按到旁邊的「下一張」
    if mobile:
        gesture((photo[0] - 30, photo[1], -90, 0), (photo[0] + 30, photo[1], 90, 0))
    else:
        mouse("mouseMoved", *photo)
        for _ in range(4):
            ws.cdp("Input.dispatchMouseEvent", type="mouseWheel", x=photo[0], y=photo[1], deltaX=0, deltaY=-300)
        settle(0.4)
    p1 = js(pose)
    check(device + "：放大後圖片變大、頁面沒被縮放或捲動",
          p1[0] > 2 and p1[4] == 1 and p1[5] == 0 and js("document.querySelector('.gallery').scrollLeft + document.querySelector('.gallery').scrollTop") == 0)
    shot(device + "放大後拖曳前")
    if mobile:
        gesture((300, 450, -130, -90))
    else:
        c = center(".gallery img")
        drag((c[0] + 80, c[1] + 60), (c[0] - 60, c[1] - 40))
    p2 = js(pose)
    shot(device + "放大後拖曳後")
    check(device + "：放大後拖曳，圖片左右上下都平移、沒有換張",
          abs(p2[1] - p1[1]) > 30 and abs(p2[2] - p1[2]) > 20 and at(2) and p2[5] == 0 and p2[4] == 1)
    if mobile:
        gesture((300, 450, 130, 90))
        p3 = js(pose)
        check("手機：反方向拖曳回來（上下左右都能平移）", p3[1] > p2[1] and p3[2] > p2[2] and at(2))
        gesture((100, 450, 200, 0))
        check("手機：放大時往右滑不換張", at(2))
        double_tap(*middle)
    else:
        click(*center(".gallery img")); settle(0.4)
    p4 = js(pose)
    check(device + ("：雙擊" if mobile else "：點擊") + "還原原尺寸", abs(p4[0] - p0[0]) < .01 and abs(p4[1]) < .5 and abs(p4[2]) < .5 and at(2))
    if mobile:
        double_tap(*middle)
        check("手機：雙擊放大", js(pose)[0] > 2)
        double_tap(*middle)
        gesture((300, 430, -190, 5))
        check("手機：還原後左滑才換到下一張", at(3))
    else:
        click(*center(".gallery img")); settle(0.4)
        check("電腦：點擊放大", js(pose)[0] > 2)
        click(*center(".gallery img")); settle(0.4)
        check("電腦：再點一次還原", abs(js(pose)[0] - p0[0]) < .01)
        key("ArrowRight"); settle()
        check("電腦：還原後右鍵仍可換到下一張", at(3))


def side_layout(win):
    """對話視窗裡每則成員／使用者訊息的位置與外框。右緣、左緣都是跟訊息區內側的距離。"""
    return js(f"""(() => {{
        const log = document.querySelector({json.dumps(win)} + ' .log'), cs = getComputedStyle(log), r = log.getBoundingClientRect();
        const left = r.left + parseFloat(cs.paddingLeft), right = r.left + log.clientWidth - parseFloat(cs.paddingRight);
        const probe = v => {{ const n = document.createElement('i'); n.style.color = `var(${{v}})`; document.body.append(n);
            const c = getComputedStyle(n).color; n.remove(); return c; }};
        const accent = probe('--accent'), bg = probe('--bg');
        return [...log.querySelectorAll('.msg:not(.sys)')].map(m => {{
            const body = m.querySelector('.body'), box = body.parentElement === m ? body : body.parentElement, b = box.getBoundingClientRect();
            const s = getComputedStyle(box), meta = m.querySelector('.meta'), range = document.createRange(); range.selectNodeContents(meta);
            const t = [...range.getClientRects()];
            return {{ mine: m.classList.contains('mine'), text: body.textContent, l: b.left - left, r: right - b.right, ratio: b.width / (right - left),
                framed: s.borderTopWidth === '1px' && s.borderTopStyle === 'solid' && s.borderTopColor === accent && s.backgroundColor === bg
                    && parseFloat(s.borderTopLeftRadius) >= 16 && parseFloat(s.borderTopLeftRadius) <= 18 && s.borderBottomRightRadius === '0px'
                    && s.filter.startsWith('drop-shadow'),
                tail: (() => {{ const n = m.querySelector('.tail'); if (!n) return null; const q = n.getBoundingClientRect();
                    return [b.right - q.right, q.top - b.bottom, q.bottom - b.bottom, q.width]; }})(),
                border: parseFloat(s.borderTopWidth), top: body.firstElementChild.getBoundingClientRect().top - b.top,
                bottom: b.bottom - body.lastElementChild.getBoundingClientRect().bottom, metaL: Math.min(...t.map(c => c.left)) - left, metaR: right - Math.max(...t.map(c => c.right)),
                att: [...m.querySelectorAll('.att')].every(a => box.contains(a)) }}; }}); }})()""")


def check_sides(label, win):
    """使用者訊息靠右加藍框，成員訊息靠左不加框。"""
    got = side_layout(win) or []
    mine, other = [m for m in got if m["mine"]], [m for m in got if not m["mine"]]
    check(label + "：使用者訊息右緣貼右（名字時間行也是）", mine and all(abs(m["r"]) < 1.5 and abs(m["metaR"]) < 1.5 for m in mine))
    check(label + "：使用者訊息有 1px 藍框、底色同頁面、附件在框內", mine and all(m["framed"] and m["att"] for m in mine))
    check(label + "：框的右下角有尾巴，貼著右框線往下伸出、接在底邊上", mine and all(
          m["tail"] and abs(m["tail"][0]) < .6 and abs(m["tail"][1] + 1) < .6 and 7 < m["tail"][2] < 11 for m in mine))
    check(label + "：框寬不超過 85%", mine and all(m["ratio"] <= .851 for m in mine))
    check(label + "：成員訊息靠左、不加框",
          other and all(abs(m["l"]) < 1.5 and abs(m["metaL"]) < 1.5 and m["border"] == 0 and m["tail"] is None for m in other))
    return mine


def check_room_sides(mobile):
    device = "手機" if mobile else "電腦"
    room = call("POST", "/api/rooms", name="靠右樣本" + device)["room_id"]
    call("POST", "/api/move", session="a4", room_id=room, **{"as": "a4"})
    pic = call("POST", f"/api/rooms/{room}/upload", name="小圖.png", data=base64.b64encode(
        base64.b64decode(ws.cdp("Page.captureScreenshot", clip=dict(x=0, y=0, width=400, height=240, scale=.5))["data"])).decode())
    call("POST", f"/api/rooms/{room}/post", text="收到，我先看一下現在的排版。\n\n- 第一項\n- 第二項", **{"as": "a4"})
    call("POST", f"/api/rooms/{room}/post", text="好")
    call("POST", f"/api/rooms/{room}/post", text="這是一段比較長的訊息，用來看框寬到上限之後會不會換行，名字和時間那行也要跟著靠右。" * 2
         + "\n\n1. **清單**也要照常\n2. `code`\n\n```\n" + "很長的一行程式碼 " * 12 + "\n```", files=[pic])
    sync(); js(f"openWin('{room}')")
    until("[...document.querySelectorAll('.win .msg.mine .att img')].some(i => i.complete && i.naturalWidth)", 6)
    js(f"(() => {{ const l = S.wins['{room}'].log; l.scrollTop = l.scrollHeight; }})()"); settle()
    mine = check_sides(device + "房間", f'.win[data-win="{room}"]')
    short = next((m for m in mine if m["text"] == "好"), None)
    check(device + "房間：短訊息的框隨內容變窄", short and short["ratio"] < .3)
    check(device + "房間：框內上下留白一樣、沒有多出段落邊距", short and short["top"] < 9.5 and abs(short["top"] - short["bottom"]) < 1)
    shot(device + "房間-使用者靠右")
    js(f"closeWin('{room}')"); settle()
    call("POST", "/api/move", session="a4", room_id=None, **{"as": "a4"})
    call("POST", f"/api/rooms/{room}/delete"); sync()


def check_markdown(mobile, room):
    """訊息內文轉排版：清單懸掛縮排、巢狀、粗體、程式碼、連結、XSS；搜尋高亮與複製原文不受影響。"""
    device = "手機" if mobile else "電腦"
    mark = "排版樣本" + device
    sample = MD_SAMPLE.replace("排版樣本", mark)
    call("POST", f"/api/rooms/{room}/post", text=sample, **{"as": "user"})
    call("POST", f"/api/rooms/{room}/post", text=MD_XSS.replace("XSS樣本", "XSS樣本" + device), **{"as": "user"})
    js(f"openWin('{room}')"); settle()
    until(f"[...document.querySelectorAll('.win .msg .body')].some(b => (b.dataset.raw || '').includes('{mark}'))", 6)
    pick = f"[...document.querySelectorAll('.win .msg .body')].find(b => (b.dataset.raw || '').includes('{mark}'))"
    js(f"{pick}.scrollIntoView({{block:'start'}})"); settle()
    # 改前對照：把同一則換回原本的純文字樣式（pre-wrap、原字級、預設行距）拍一張，再換回轉過的排版
    js(f"""(() => {{ const b = {pick}; b.dataset.keep = '1'; b.className = 'body'; b.style.cssText = 'display:inline;white-space:pre-wrap;font-size:{15 if mobile else 13}px;line-height:normal';
        b.textContent = b.dataset.raw; }})()""")
    settle(); shot(device + "排版樣本-改前（舊樣式還原）")
    js(f"""(() => {{ const b = {pick}; b.replaceWith(msgBody(b.dataset.raw)); }})()""")
    settle()
    js(f"{pick}.scrollIntoView({{block:'start'}})"); settle()
    shot(device + "排版樣本-改後")
    info = js(f"""(() => {{
        const b = {pick}, cs = getComputedStyle(b), fs = parseFloat(cs.fontSize);
        const lines = n => {{ const r = document.createRange(); r.selectNodeContents(n);
            const out = []; for (const c of r.getClientRects()) if (c.width > 1 && !out.some(o => Math.abs(o.top - c.top) < 3)) out.push(c); return out; }};
        const li2 = b.querySelector('ol > li:nth-child(2)'), ol = b.querySelector('ol');
        const rows = lines(li2);
        const sub = b.querySelector('ol ul'), nested = b.querySelector('ol ul ul'), subli = sub.querySelector('li'), nli = nested.querySelector('li');
        const li1 = b.querySelector('ol > li:nth-child(1)');
        const pre = b.querySelector('pre code'), code = [...b.querySelectorAll('code')].find(c => c.textContent === 'inline_code');
        const strong = b.querySelector('strong'), em = b.querySelector('em');
        const links = [...b.querySelectorAll('a')];
        const subRows = lines(sub.querySelector('li:last-child'));
        const colL = n => n.getBoundingClientRect().left;
        return {{ fs, lh: parseFloat(cs.lineHeight) / fs, firstLeft: rows[0].left, secondLeft: rows.length > 1 ? rows[1].left : null,
            liLeft: colL(li2), olLeft: colL(ol), gap: li2.getBoundingClientRect().top - li1.getBoundingClientRect().bottom,
            subLeft: colL(subli), nestedLeft: colL(nli), subRows: subRows.length, subSecond: subRows.length > 1 ? subRows[1].left : null,
            subLiLeft: colL(sub.querySelector('li:last-child')),
            strong: strong && [strong.textContent, getComputedStyle(strong).fontWeight], em: em && [em.textContent, getComputedStyle(em).fontStyle],
            code: code && [getComputedStyle(code).fontFamily, code.parentElement.tagName], pre: pre && pre.textContent,
            links: links.map(a => [a.getAttribute('href'), a.textContent, a.target, a.rel]),
            heading: b.querySelector('.mdh')?.textContent, text: b.textContent, paras: b.querySelectorAll('.mdp').length,
            atMention: b.textContent.includes('@user') }};
    }})()""")
    print(device, "排版量測", json.dumps(info, ensure_ascii=False))
    check(device + "：內文行距約 1.6", info and 1.55 <= info["lh"] <= 1.65)
    check(device + "：內文字級比原本大（手機 > 15、電腦 > 13）", info["fs"] > (15 if mobile else 13))
    check(device + "：長項目換行後第二行左緣對齊文字、不縮回數字下面",
          info["secondLeft"] is not None and abs(info["secondLeft"] - info["firstLeft"]) < 1.5
          and info["secondLeft"] > info["olLeft"] + 12 and abs(info["secondLeft"] - info["liLeft"]) < 1.5)
    check(device + "：項目之間留間距", info["gap"] >= 3)
    check(device + "：巢狀項目一層比一層縮排", info["subLeft"] > info["liLeft"] + 8 and info["nestedLeft"] > info["subLeft"] + 8)
    check(device + "：子項目換行也懸掛在文字後面", info["subSecond"] is None or abs(info["subSecond"] - info["subLiLeft"]) < 1.5)
    check(device + "：粗體、斜體", info["strong"] == ["粗體字", "700"] and info["em"] == ["斜體字", "italic"])
    check(device + "：行內程式碼是等寬字、不在 pre 裡", bool(info["code"]) and "monospace" in info["code"][0].lower()
          and info["code"][1] != "PRE")
    check(device + "：程式碼區塊內的 ** 與 <b> 不轉換", info["pre"] == "def f():\n    return '**不轉**' + '<b>x</b>'")
    check(device + "：網址自動變連結（新分頁、不帶句尾標點與括號）、markdown 連結",
          info["links"] == [["https://example.com/x", "https://example.com/x", "_blank", "noopener noreferrer"],
                            ["https://example.com/a?b=1", "https://example.com/a?b=1", "_blank", "noopener noreferrer"],
                            ["https://example.org/doc", "文件", "_blank", "noopener noreferrer"]])
    check(device + "：標題縮成粗體一行、@提及文字保留", info["heading"] == "小標題" and info["atMention"])
    check(device + "：清單後的段落另起一段、段內換行保留", info["paras"] == 3 and "第二行" in info["text"])
    # XSS
    x = js(f"""(() => {{
        const b = [...document.querySelectorAll('.win .msg .body')].find(b => (b.dataset.raw || '').includes('XSS樣本{device}'));
        return {{ ran: window.__xss === undefined ? null : window.__xss, tags: [...b.querySelectorAll('*')].map(n => n.tagName),
                 hrefs: [...b.querySelectorAll('a')].map(a => a.getAttribute('href')), text: b.textContent }};
    }})()""")
    check(device + "：XSS 不生效（script、onerror、javascript: 連結都沒有執行）", x["ran"] is None)
    check(device + "：XSS 只留成文字，沒有 script／img／b／on* 元素或屬性",
          not set(x["tags"]) - {"DIV", "A", "CODE", "PRE", "STRONG", "EM", "UL", "OL", "LI"}
          and "<script>" in x["text"] and "<img" in x["text"] and "javascript:" in x["text"]
          and all(h.startswith(("http://", "https://")) for h in x["hrefs"]))
    check(device + "：頁面上沒有任何由訊息產生的 on* 屬性或 javascript:／data: 連結",
          not js("""!![...document.querySelectorAll('.win .msg *')].find(n => n.getAttributeNames().some(a => a.startsWith('on'))
              || /^(javascript|data):/i.test(n.getAttribute('href') || ''))"""))
    # 搜尋高亮
    hit = js(f"""(() => {{
        const m = {pick}.closest('.msg'), body = m.querySelector('.body'), before = body.textContent;
        const found = markMsg(m, '粗體字'), marks = [...body.querySelectorAll('mark')].map(n => n.textContent);
        const inStrong = !!body.querySelector('strong mark, mark strong') || body.querySelector('strong').textContent === '粗體字';
        const same = body.textContent === before;
        markMsg(m, '');
        return {{ found, marks, same, cleared: !body.querySelector('mark'), restored: body.textContent === before, inStrong,
                 keepsList: !!body.querySelector('ol > li ul ul') }};
    }})()""")
    check(device + "：搜尋高亮標得到轉過排版後的字、清掉後版面不變",
          hit["found"] and hit["marks"] == ["粗體字"] and hit["same"] and hit["cleared"] and hit["restored"] and hit["keepsList"])
    # 複製
    copied = js(f"""(() => {{
        const m = {pick}.closest('.msg'), r = document.createRange();
        r.selectNodeContents(m); getSelection().removeAllRanges(); getSelection().addRange(r);
        const dt = new DataTransfer(), ev = new ClipboardEvent('copy', {{ clipboardData: dt, cancelable: true, bubbles: true }});
        document.dispatchEvent(ev);
        const whole = dt.getData('text/plain');
        const part = document.createRange(); part.selectNodeContents(m.querySelector('strong'));
        getSelection().removeAllRanges(); getSelection().addRange(part);
        const dt2 = new DataTransfer(); document.dispatchEvent(new ClipboardEvent('copy', {{ clipboardData: dt2, cancelable: true, bubbles: true }}));
        getSelection().removeAllRanges();
        return [whole, dt2.getData('text/plain')];
    }})()""")
    check(device + "：整則選起來複製拿到原文（有 ** 與數字編號），只選一段拿到畫面上的字",
          "**粗體字**" in copied[0] and "1. 字恢復" in copied[0] and "  - 句首" in copied[0] and copied[1] == "粗體字")
    # 只選一則訊息裡的幾段：段內換行和段間空行照留（安卓系統複製預設會吃掉 pre-line 的換行）
    lines = js("""(() => {
        const b = document.createElement('div'); b.className = 'body md'; b.dataset.raw = 'x';
        mdRender(b, '第一行\\n第二行\\n\\n第三段\\n第四行');
        const host = document.querySelector('.win .log'); const m = document.createElement('div'); m.className = 'msg'; m.append(b); host.append(m);
        const ps = b.querySelectorAll('.mdp'), r = document.createRange();
        r.setStart(ps[0].firstChild, 1); r.setEnd(ps[1].lastChild, ps[1].lastChild.length);
        getSelection().removeAllRanges(); getSelection().addRange(r);
        const dt = new DataTransfer(); document.dispatchEvent(new ClipboardEvent('copy', { clipboardData: dt, cancelable: true, bubbles: true }));
        getSelection().removeAllRanges(); m.remove();
        return dt.getData('text/plain');
    })()""")
    check(device + "：只選訊息裡的幾段，複製保留換行和空行", lines == "一行\n第二行\n\n第三段\n第四行")
    # 灰字系統訊息不套排版
    check(device + "：系統訊息仍是灰字純文字",
          js("""(() => { const s = document.querySelector('.win .msg.sys'); if (!s) return true;
              return getComputedStyle(s).whiteSpace === 'pre-wrap' && !s.querySelector('.md, ul, ol, strong'); })()"""))
    js(f"closeWin('{room}')"); settle()


MD_SAMPLE = """排版樣本 @user 四件都改好了，重新整理就看得到（附錄影、播放中、沒播放、手機四個畫面）。
1. 字恢復第一版那種往前傾斜，**粗體字**、*斜體字*、`inline_code`。
2. 工具列預設改到右邊。沒播放時是原本的直排工具列，播放時收成一個方格（按它可以展開），押韻從方格下面往上疊。工具列平常就佔著右邊那條，所以開始播放時格子不會再變窄。手機上工具列在底部，播放時也收成一格。
3. 加了押法的名稱，從你標的韻腳直接算：
  - 句首：從這句第一個字開始
  - 跳押：同一句或上一句，中間有別組落韻
    - 巢狀子項：更深一層
  - 三連音：一拍平均唱三個字，連續幾拍就 ×幾，跟押韻分開算，名稱換了也不會多算一次，編曲表上其他種類還沒接
4. 改成這段第一個字唱完才彈。
有一點你看了再說：三連音會一直跳。
第二行（見 https://example.com/x）與 https://example.com/a?b=1。細節在 [文件](https://example.org/doc)。

# 小標題
```
def f():
    return '**不轉**' + '<b>x</b>'
```
結尾段落"""
MD_XSS = """XSS樣本 <script>window.__xss=1</script> <img src=x onerror="window.__xss=2"> [點我](javascript:window.__xss=3) <b>粗？</b>
[資料](data:text/html,hi) javascript:window.__xss=4 `<script>window.__xss=5</script>`"""


MD_TABLES = """表格樣本：三套工具的對照是：
| | 電腦 → 手機 | 手機 → 電腦 |
|---|:---:|--:|
| Windows 手機連結 | **自動** | a\\|b |
| KDE Connect | 自動 |

1. 清單裡的表格
   | 欄 | 值 |
   |---|---|
   | x | y |

| 一 | 二 | 三 | 四 | 五 | 六 |
|---|---|---|---|---|---|
| %s |

這行有 a | b 但不是表格
|---|

```
| 程 | 式 |
|---|---|
```""" % " | ".join(["這一格的字比較長，要能在裡面換行，不要把整個畫面撐開"] * 6)


def check_tables(mobile, room, who):
    """GFM 表格：私訊和房間同一套；空的表頭格、緊接在文字後面、寬表格只在自己的框裡捲。"""
    device = "手機" if mobile else "電腦"
    dm = call("POST", "/api/dm", session=who)["room_id"]; sync()
    for place, rid in (("私訊", dm), ("房間", room)):
        call("POST", f"/api/rooms/{rid}/post", text=MD_TABLES, **{"as": "user"})
        js(f"openWin('{rid}')"); settle()
        pick = f"[...document.querySelectorAll('[data-win={rid}] .msg .body')].filter(b => (b.dataset.raw || '').startsWith('表格樣本')).at(-1)"
        until("!!" + pick, 6)
        js(f"{pick}.scrollIntoView({{block:'start'}})"); settle()
        got = js(f"""(() => {{
            const b = {pick}, tables = [...b.querySelectorAll('table')];
            const rows = t => [...t.rows].map(r => [...r.cells].map(c => c.textContent));
            const wide = tables[2]?.parentElement, log = b.closest('.log'), box = b.getBoundingClientRect();
            if (wide) wide.scrollLeft = 80;
            return {{ rows: tables.slice(0, 2).map(rows), n: tables.length, head: tables[0]?.rows[0].cells[0].tagName,
                align: tables[0] && [...tables[0].rows[1].cells].map(c => getComputedStyle(c).textAlign), bold: !!tables[0]?.querySelector('td strong'),
                nested: !!b.querySelector('li table'), left: b.textContent.includes('這行有 a | b 但不是表格'), pre: b.querySelector('pre')?.textContent,
                scrolled: wide?.scrollLeft, fits: !!wide && wide.getBoundingClientRect().right <= box.right + 1,
                page: log.scrollWidth <= log.clientWidth && document.documentElement.scrollWidth <= innerWidth,
                cell: tables[2]?.rows[1].cells[0].getBoundingClientRect().width }};
        }})()""")
        label = f"{device}{place}："
        check(label + "表頭第一格是空的、緊接在文字後面的表格排得出來，少的格子補空的", got["rows"] and got["rows"][0] == [
            ["", "電腦 → 手機", "手機 → 電腦"], ["Windows 手機連結", "自動", "a|b"], ["KDE Connect", "自動", ""]] and got["head"] == "TH")
        check(label + "格子裡的粗體和對齊", got["bold"] and got["align"] == ["left", "center", "right"])
        check(label + "清單裡的表格留在那一項裡", got["nested"] and got["rows"][1] == [["欄", "值"], ["x", "y"]])
        check(label + "格數不合的和程式碼區塊裡的不當成表格", got["n"] == 3 and got["left"] and "|---|---|" in (got["pre"] or ""))
        check(label + "寬表格在自己的框裡橫向捲，畫面不被撐開，格子不會擠成一個字寬",
              got.get("scrolled") == 80 and got["fits"] and got["page"] and got["cell"] > 100)
        shot(f"{device}{place}表格")
        js(f"closeWin('{rid}')"); settle()


def check_quotes(mobile):
    """轉述附的使用者原話：查到、HS 查到、查無各標一行，跟著那則訊息，字不超出畫面。"""
    device = "手機" if mobile else "電腦"
    sentence = f"{device}版的按鈕改成綠色，" + "其他先照舊，" * 12 + "明天再看"
    call("POST", f"/api/rooms/{r1}/post", text=sentence)
    call("POST", f"/api/rooms/{r1}/post", text=f"{device}：他交代的", quotes=[
        sentence, {"text": "很久以前說過的那句", "hs": {"provider": "claude", "at": "2025-03-01T00:00:00+00:00"}}, "沒有人說過這一句"],
         **{"as": call("GET", f"/api/rooms/{r1}")["owner"]})
    js(f"openWin('{r1}')")
    row = f"[...document.querySelectorAll('.win[data-win={r1}] .msg')].findLast(m => m.textContent.includes('{device}：他交代的'))"
    until(f"!!({row})", 8)
    js(f"{row}.scrollIntoView({{block:'end'}})"); settle()
    marks = js(f"[...{row}.querySelectorAll('.quoted')].map(q => [q.querySelector('b').textContent, q.classList.contains('found')])")
    check(f"{device}：原話標查到，寫在哪、什麼時候", re.fullmatch(rf"✓ 原話查到（{r1} .*\d\d:\d\d）", marks[0][0]) and marks[0][1])
    check(f"{device}：HS 查到的標來源，隔年的寫年份", marks[1][0].startswith("✓ HS 查到（claude 2025/") and marks[1][1])
    check(f"{device}：查無標 ✗、顏色跟查到的不同", marks[2] == ["✗ 查無", False] and js(
        f"new Set([...{row}.querySelectorAll('.quoted b')].map(b => getComputedStyle(b).color)).size === 2"))
    check(f"{device}：長的原話換行、不超出訊息", js(f"[...{row}.querySelectorAll('.quoted')].every(q => q.scrollWidth <= q.clientWidth + 1 && q.getBoundingClientRect().right <= innerWidth)"))
    shot(f"原話標記-{device}")
    js(f"closeWin('{r1}')"); settle()


def check_sent_from(mobile):
    """在頁面上送的訊息標出手機或電腦；房間、私訊、寫 @ 別房主持的都要有；舊訊息沒有來源就不標。"""
    device, want = ("手機", "phone") if mobile else ("電腦", "desktop")
    r3 = call("POST", "/api/rooms", name=f"來源{device}")["room_id"]
    old = call("POST", f"/api/rooms/{r3}/post", text=f"{device}：沒有來源的舊訊息")
    dm = call("POST", "/api/dm", session="a2")["room_id"]
    js("refresh()"); until(f"!!roomOf('{r3}') && !!roomOf('{dm}')", 8)
    text = f"{device}送的 @主持甲"
    js(f"deliver('{r3}', '{text}')"); js(f"deliver('{dm}', '{text}')")
    js(f"openWin('{r3}')")
    for box, label in ((r3, "@ 別房主持（留在這間）"), (dm, "私訊")):
        got = [e for e in call("GET", f"/api/rooms/{box}/history") if e.get("text", "").endswith(text)]
        check(f"{device}：{label}的訊息記下從{device}送出", [e.get("sent_from") for e in got] == [want])
    js(f"deliver('{r3}', '{device}送到這間')")
    row = f"[...document.querySelectorAll('.win[data-win={r3}] .msg')].findLast(m => m.textContent.includes('{device}送到這間'))"
    until(f"!!({row})", 8)
    check(f"{device}：自己的訊息旁邊標{device}", js(f"{row}.querySelector('.sentFrom')?.textContent.trim()") == device)
    check(f"{device}：沒有來源的舊訊息照常顯示、不標", "sent_from" not in old and js(
        f"(() => {{ const m = [...document.querySelectorAll('.win[data-win={r3}] .msg')].find(m => m.textContent.includes('舊訊息')); return !!m && !m.querySelector('.sentFrom'); }})()"))
    shot(f"送出來源-{device}")
    js(f"closeWin('{r3}')"); settle()
    call("POST", f"/api/rooms/{r3}/delete"); js("refresh()"); until(f"!roomOf('{r3}')", 8)


HAND = "document.querySelectorAll('#handoff .handcard').length"


def pasted():
    """真的貼上一次：讀瀏覽器剪貼簿裡實際的內容（headless 自己的，不碰電腦的），不看程式自己說的成功。"""
    js("(() => { const i = $('input'); i.value = ''; i.focus(); })()")
    ws.cdp("Input.dispatchKeyEvent", type="keyDown", key="v", code="KeyV", windowsVirtualKeyCode=86, commands=["paste"])
    ws.cdp("Input.dispatchKeyEvent", type="keyUp", key="v", code="KeyV", windowsVirtualKeyCode=86)
    settle(0.5)
    return js("(() => { const i = $('input'), v = i.value; i.value = ''; i.dispatchEvent(new Event('input')); i.blur(); return v; })()")


def check_handoff(mobile, key=""):
    """電腦傳來的文字：卡片出現、真的複製得到、複製完消失。key：頁面是用使用者鑰匙登入的，機密的也收得到。"""
    device = ("手機" if mobile else "電腦") + ("（鑰匙）" if key else "")
    other = key or call("POST", "/api/keys", identity="user", label="另一台")["key"]      # 「別台」用的：機密只有帶鑰匙的丟得掉

    def press(sel):
        if mobile:
            tap(sel)
        else:
            click(*center(sel)); settle()

    def waiting():
        return len(call("GET", "/api/overview")["handoff"])

    def drop(hid):
        req = urllib.request.Request(f"http://127.0.0.1:{REMOTE}/api/handoff/drop", data=json.dumps({"id": hid}).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer " + other})
        return json.loads(urllib.request.urlopen(req).read())["result"]

    text = f"{device}第一行 $x`\n第二行"
    call("POST", "/api/handoff", text=text)
    until(HAND + " === 1", 8)
    check(f"{device}：電腦傳來的文字跳出卡片，不是機密的直接顯示", js(HAND) == 1 and
          js("document.querySelector('#handoff .txt').textContent") == text and not visible("[data-handshow]"))
    check(f"{device}：卡片放得下、按得到，不蓋輸入框", js("""(() => { const c = document.querySelector('.handcard').getBoundingClientRect(),
        hit = n => { const r = n.getBoundingClientRect(), t = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2); return t === n; };
        return c.left >= 0 && c.right <= innerWidth && c.top >= 0 && c.bottom <= $('input').getBoundingClientRect().top
            && [...document.querySelectorAll('.handcard button')].every(hit) && hit($('input')); })()"""))
    shot(f"傳來文字-{device}")
    press("[data-handcopy]")
    until(HAND + " === 0", 5)
    check(f"{device}：按複製，剪貼簿真的是那段文字，卡片消失", js(HAND) == 0 and pasted() == text and waiting() == 0)
    # http 入口沒有 navigator.clipboard：退回老方法一樣要複製得到
    js("Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true })")
    call("POST", "/api/handoff", text="老方法")
    until(HAND + " === 1", 8)
    press("[data-handcopy]"); until(HAND + " === 0", 5)
    check(f"{device}：沒有剪貼簿介面的入口也複製得到", pasted() == "老方法")
    # 兩種都不准：不能當成複製好了就丟掉
    js("window.__exec = document.execCommand; document.execCommand = () => false")
    call("POST", "/api/handoff", text="寫不進去")
    until(HAND + " === 1", 8)
    press("[data-handcopy]"); settle()
    check(f"{device}：寫不進剪貼簿就留著卡片，說怎麼辦", js(HAND) == 1 and "長按" in js("$('handoff').innerText") and waiting() == 1)
    js("document.execCommand = window.__exec; delete navigator.clipboard")
    press("[data-handdrop]"); until(HAND + " === 0", 5); settle()
    check(f"{device}：按丟掉，核心也沒有了", js(HAND) == 0 and waiting() == 0)
    secret = "機密 k3y-" + device
    hid = call("POST", "/api/handoff", text=secret, secret=True)["id"]
    if not key:
        until("(S.ov.handoff || []).length === 1", 8); settle()
        check(f"{device}：沒用鑰匙登入的頁面收不到機密", js("S.ov.handoff?.length") == 1 and js(HAND) == 0
              and secret not in js("document.documentElement.innerHTML"))
        call("POST", "/api/handoff", text="記號")            # 收得到一般的，表示不是整個沒在收
        until(HAND + " === 1", 8)
        check(f"{device}：同時傳來的一般文字照收", js("document.querySelector('#handoff .txt')?.textContent") == "記號")
        press("[data-handdrop]"); until(HAND + " === 0", 5)
        drop(hid)
        return
    until(HAND + " === 1", 8)
    check(f"{device}：機密預設遮住，畫面和本機儲存都沒有內容", js(HAND) == 1 and "機密" in js("document.querySelector('.handcard b').textContent")
          and secret not in js("document.documentElement.innerHTML + JSON.stringify(localStorage) + JSON.stringify(sessionStorage)"))
    shot(f"傳來機密-{device}")
    press("[data-handshow]")
    check(f"{device}：按顯示才看得到，再按遮回去", js("document.querySelector('#handoff .txt').textContent") == secret)
    press("[data-handshow]")
    check(f"{device}：遮回去了", secret not in js("document.documentElement.innerHTML"))
    press("[data-handcopy]"); until(HAND + " === 0", 5)
    check(f"{device}：機密複製一次就到處都沒了", pasted() == secret and waiting() == 0 and secret not in js("document.documentElement.innerHTML"))
    hid = call("POST", "/api/handoff", text=secret, secret=True)["id"]
    until(HAND + " === 1", 8)
    drop(hid); until(HAND + " === 0", 8)
    check(f"{device}：在別台複製走，這台的卡片跟著消失", js(HAND) == 0)
    # 10 分鐘到：頁面照核心給的剩餘時間自己收，不靠核心通知（手機可能正好斷線）
    js("""(() => { const t = window.setTimeout; window.setTimeout = (f, ms, ...a) => t(f, ms > 500000 && ms <= 600000 ? 1500 : ms, ...a); window.__timeout = t; })()""")
    hid = call("POST", "/api/handoff", text=secret, secret=True)["id"]
    until(HAND + " === 1", 8)
    came = js(HAND)
    until(HAND + " === 0", 6)
    check(f"{device}：時間到，卡片自己消失", came == 1 and js(HAND) == 0)
    js("window.setTimeout = window.__timeout"); drop(hid)


def check_gallery(mobile):
    device = "手機" if mobile else "電腦"
    prev, nxt = '.gallery [aria-label="上一張"]', '.gallery [aria-label="下一張"]'

    def press(sel):
        if not visible(sel):
            return False
        if mobile:
            tap(sel)
        else:
            click(*center(sel)); settle()
        return True

    def at(i, total=3):
        return (visible(".gallery img") and visible(prev) == (i > 1) and visible(nxt) == (i < total)
                and js(f"""(() => {{
                    const img = document.querySelector('.gallery img'), a = document.querySelector('.gallery a[download]');
                    const thumb = document.querySelector('.att img[alt="地圖{i}.png"]');
                    return img.naturalWidth && img.src === thumb.src && a.href === img.src && a.download === thumb.alt
                        && document.querySelector('.gallery').innerText.includes('{i}／{total}');
                }})()"""))

    js(f"openWin('{gallery_room}')"); settle()
    depth = js("history.state.roomsDepth")
    middle = '.att img[alt="地圖2.png"]'
    js(f"document.querySelector('{middle}').scrollIntoView({{block:'center'}})"); settle()
    check(device + "：從同一則的第二張開啟，兩側有箭頭、下載對應原圖", press(middle) and at(2))
    if visible(".gallery"):
        shot(device + "多圖檢視")
        check(device + "：點左箭頭到第一張，只剩右箭頭", press(prev) and at(1))
        check(device + "：點右箭頭到最後一張，只剩左箭頭", press(nxt) and at(2) and press(nxt) and at(3))
        if mobile:
            gesture((90, 430, 190, 5))
            check("手機：右滑上一張", at(2))
            gesture((280, 430, -190, 5))
            check("手機：左滑下一張", at(3))
            check("手機：滑完立刻點箭頭仍可切圖", press(prev) and at(2))
            gesture((280, 430, -190, 5))
        else:
            key("ArrowLeft"); settle()
            check("電腦：左鍵上一張", at(2))
            key("ArrowRight"); settle()
            check("電腦：右鍵下一張", at(3))
        check_gallery_zoom(mobile, press, at, prev)
        back()
        check(device + "：切圖後返回一次只關檢視器", not visible(".gallery") and visible(".win")
              and js("history.state.roomsDepth") == depth)
        single = '.att:has(> img:only-child) img'
        js(f"document.querySelector('{single}').scrollIntoView({{block:'center'}})"); settle()
        check(device + "：單張沒有箭頭", press(single) and at(1, 1))
        check(device + "：關閉回對話", press('.gallery [aria-label="關閉"]') and not visible(".gallery") and visible(".win"))
    js(f"closeWin('{gallery_room}')"); settle()


def check_download(mobile, entry):
    """附件、資料夾、圖片檢視器的下載：存下來的檔名要是原檔名、內容完整。
    安卓的 Chrome 和裝成 App 的網頁不看 blob 網址的 download 屬性，所以先把頁面上的 download 屬性拿掉再點，
    檔名只剩伺服器的標頭這個來源；頁面又改回抓 blob 的話，這裡會存成一串編號。"""
    device = f"{'手機' if mobile else '電腦'}（{entry}）"
    folder = tempfile.mkdtemp(prefix="dl-", dir=data)
    ws.cdp("Browser.setDownloadBehavior", behavior="allow", downloadPath=folder)
    js("""(() => { if (window.__noName) return; window.__noName = true;
        const strip = a => a?.removeAttribute("download"), click = HTMLAnchorElement.prototype.click;
        HTMLAnchorElement.prototype.click = function () { strip(this); return click.call(this); };
        addEventListener("click", e => strip(e.target.closest?.("a")), true); })()""")

    def press(sel):
        js(f"document.querySelector({json.dumps(sel)})?.scrollIntoView({{block:'center'}})"); settle(0.5)
        if not visible(sel):
            return
        # 視窗剛開好、畫面還在排時，算好的座標可能還不是它：等那一點真的是目標再按。只按一次，不重試
        until(f"""(() => {{ const n = document.querySelector({json.dumps(sel)}), b = n.getBoundingClientRect();
            return n.contains(document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2)); }})()""", 3)
        if mobile:
            tap(sel)
        else:
            mouse("mouseMoved", *center(sel)); click(*center(sel))
        settle(0.5)

    def saved(name, content):
        path, end = os.path.join(folder, name), awake.now + 6
        while awake.now < end and not os.path.exists(path):
            time.sleep(0.1)
        got = sorted(os.listdir(folder))
        ok = got == [name] and open(path, "rb").read() == content
        if not ok:
            print("  存下來的是", got)
        for n in got:
            os.unlink(os.path.join(folder, n))
        return ok

    room = call("POST", "/api/rooms", name="下載樣本")["room_id"]
    png = base64.b64decode(ws.cdp("Page.captureScreenshot", clip=dict(x=0, y=0, width=200, height=120, scale=1))["data"])
    files = {"測試 版本.apk": b"PK apk", "說明 一.txt": "說明".encode(), "現場 照片.png": png}
    metas = [call("POST", f"/api/rooms/{room}/upload", name=n, data=base64.b64encode(b).decode()) for n, b in files.items()]
    call("POST", f"/api/rooms/{room}/post", text="三個附件", files=metas)
    sync(); js(f"openWin('{room}')")
    win = f'.win[data-win="{room}"] '      # 別的視窗可能也開著、也有圖
    until(f"document.querySelector({json.dumps(win + '.att img')})?.naturalWidth > 0")
    press(win + ".att > a")
    check(device + "：點附件下載，檔名是原檔名", saved("測試 版本.apk", files["測試 版本.apk"]))
    press(win + ".att .savefile")
    check(device + "：看得到內容的附件旁邊有下載，檔名是原檔名", saved("說明 一.txt", files["說明 一.txt"]))
    shot("附件下載-" + device)
    press(win + ".att img"); press(".gallery nav a:nth-of-type(2)")
    check(device + "：圖片檢視器的下載，檔名是原檔名", saved("現場 照片.png", png))
    if visible(".gallery"):
        back()
    if mobile:
        js(f"mobileFolder('{room}')"); until("[...document.querySelectorAll('.mobilePanel a')].some(a => a.textContent.includes('.apk'))")
        js("[...document.querySelectorAll('.mobilePanel a')].find(a => a.textContent.includes('.apk')).id = 'dlrow'")
        press("#dlrow")
        check(device + "：資料夾裡點檔案下載，檔名是原檔名", saved("測試 版本.apk", files["測試 版本.apk"]))
    js(f"api('POST', '/api/files/delete', {{ rel: {json.dumps(metas[0]['rel'])} }})"); settle(0.5)
    if mobile:
        press("#dlrow")
        check(device + "：資料夾裡下載失敗寫在面板上", "下載失敗" in (js("document.querySelector('.mobilePanel')?.innerText") or ""))
        back()
    press(win + ".att > a")
    check(device + "：檔案不在了會說下載失敗，畫面留在原處", "下載失敗" in (js("$('toast').textContent") or "") and visible(win + ".att"))
    js(f"closeWin('{room}')"); settle()
    call("POST", f"/api/rooms/{room}/delete"); sync()


def check_context_panel(mobile):
    """設定面板已經打開：成員上下文那段在畫面內、能存到核心。"""
    device = "手機" if mobile else "電腦"
    box = ".mobilePanel"
    js(f"document.querySelector('{box} [data-ctxsave]').scrollIntoView({{block: 'nearest'}})"); settle()   # 面板比手機畫面長：捲到這一段
    check(f"{device}：設定面板有成員上下文（怎麼算、固定分母、提醒門檻、儲存），捲過去一次看得到整段",
          visible(f"{box} [data-ctxmode=auto]") and visible(f"{box} [data-ctxwarn]") and visible(f"{box} [data-ctxsave]")
          and not visible(f"{box} [data-ctxwindow]")
          and js("""[...document.querySelectorAll('.mobilePanel [data-ctxmode], .mobilePanel [data-ctxwarn], .mobilePanel [data-ctxsave]')]
              .every(n => { const r = n.getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth && r.top >= 0 && r.bottom <= innerHeight; })"""))
    check(f"{device}：設定沒有「職位按鈕列」那項", js("!document.querySelector('.mobilePanel [data-bar]') && !document.querySelector('.mobilePanel').innerText.includes('職位按鈕列')"))
    press = tap if mobile else (lambda sel: (click(*center(sel)), settle()))
    lit = """(which) => { const bg = k => getComputedStyle(document.querySelector('.mobilePanel [data-ctxmode=' + k + ']')).backgroundColor;
        const other = which === 'auto' ? 'fixed' : 'auto';
        return document.querySelector('.mobilePanel [data-ctxmode=' + which + ']').getAttribute('aria-pressed') === 'true'
            && bg(which) !== bg(other); }"""
    check(f"{device}：預設選「自動」，自動那顆亮起來、固定分母沒亮", js(f"({lit})('auto')"))
    press(f"{box} [data-ctxmode=fixed]")
    check(f"{device}：選了固定分母，固定分母那顆亮起來、自動沒亮", js(f"({lit})('fixed')"))
    check(f"{device}：選固定分母才出現分母欄", visible(f"{box} [data-ctxwindow]"))
    js("""(() => { const set = (sel, v) => { const n = document.querySelector(sel); n.value = v; n.dispatchEvent(new Event('input', {bubbles: true})); };
        set('.mobilePanel [data-ctxwindow]', '200000'); set('.mobilePanel [data-ctxwarn]', '65'); })()""")
    shot(f"{device}設定面板")
    js(f"document.querySelector('{box} [data-ctxsave]').scrollIntoView({{block: 'nearest'}})"); settle()   # 面板比手機畫面長：捲到儲存鈕
    press(f"{box} [data-ctxsave]")
    until("document.querySelector('.mobilePanel [data-ctxmsg]').textContent === '已儲存'")
    saved = call("GET", "/api/settings/context")
    check(f"{device}：儲存後核心有這份設定", saved == {"mode": "fixed", "window": 200000, "warn": 65})
    call("POST", "/api/settings/context", settings=None)
    js("(S.ov.settings = S.ov.settings || {}).context = {}")


def check_hidden_actions(hidden):
    row = f'[data-hidden-room="{hidden}"]'
    for paused, first, second in ((False, "暫停", "顯示"), (True, "啟用", "啟用並顯示")):
        js(f"document.querySelector('{row}').scrollIntoView({{block:'center'}})")
        if not visible(row + ".open"):
            tap(row)
        js("document.querySelector('.hid-acts').scrollIntoView({block:'center'})")
        shot("手機隱藏的房間" + ("暫停中" if paused else "運作中"))
        buttons = js("[...document.querySelectorAll('.hid-acts button')].map(b => b.textContent)")
        check(f"手機：隱藏房有「{first}」「{second}」兩顆按鈕", buttons[-3:-1] == [first, second]
              and not visible(".hid-acts .split"))
        tap(".hid-acts > span:last-of-type > button:last-child")
        sync()
        state = call("GET", f"/api/rooms/{hidden}")
        check(f"手機：點「{second}」一次就顯示，沒有選單", not visible(".menu-pop") and not visible(row)
              and not state.get("hidden") and not state.get("paused"))
        if visible(".menu-pop"):
            back()
        call("POST", f"/api/rooms/{hidden}/hide", hidden=1, pause=int(paused)); sync()
        js("document.querySelector('.hid-acts').scrollIntoView({block:'center'})")
        tap(".hid-acts > span:last-of-type > button:first-child"); sync()
        state = call("GET", f"/api/rooms/{hidden}")
        check(f"手機：點「{first}」只切換暫停狀態，房間仍隱藏", state.get("hidden") and bool(state.get("paused")) != paused)


def check_notes_clamp(label, room):
    # 待處理三層：超過三則先收成一行 → 點開列清單（每則兩行、區塊不超過視窗 40%、可捲）→ 點某則看全文
    long_text = "很長的待處理訊息 " * 60
    W = f"S.wins['{room}']"
    def feed(n):
        # 暫時讓這間房的提醒清單回 n 則很長的 @你，同時記下「知道了」送出的關閉請求
        js(f"""(() => {{ if (!window.__realApi) window.__realApi = api; window.__closed = [];
            window.api = async (m, p, b) => {{
                if (m === 'GET' && p === '/api/rooms/{room}/threads') return Array.from({{length: {n}}}, (_, i) => ({{id: 'fake' + i, whose: S.ov.user.id, kind: 'mention', text: {long_text!r}, updated: Date.now() / 1000}}));
                if (m === 'POST' && p.endsWith('/close')) {{ window.__closed.push(p); return {{}}; }}
                return window.__realApi(m, p, b); }};
            delete {W}.notesOpen; {W}.notesExp = new Set(); fillNotes('{room}'); }})()""")
        settle(0.5)
    rows = lambda: js(f"{W}.notes.querySelectorAll('.nr').length")
    state = lambda: js(f"{W}.notes.querySelector('[data-notesfold]').dataset.notesfold")
    lines = lambda: js(f"(() => {{ const x = {W}.notes.querySelector('.nr .x'); return Math.round(x.getBoundingClientRect().height / parseFloat(getComputedStyle(x).lineHeight)); }})()")
    cap = lambda: js(f"(() => {{ const w = {W}; return w.notes.getBoundingClientRect().height <= w.el.getBoundingClientRect().height * 0.401; }})()")
    feed(3)
    check(f"{label}：剛好三則：不收成一行、三則都列、每則兩行", state() == "" and rows() == 3 and lines() == 2)
    feed(4)
    check(f"{label}：四則：預設收成一行「待處理 4 則」、不列任何一則", state() == "shut" and rows() == 0
          and "待處理 4 則" in js(f"{W}.notes.querySelector('.nh').textContent")
          and js(f"{W}.notes.getBoundingClientRect().height") < 60)
    feed(14)
    check(f"{label}：十四則也只佔一行", state() == "shut" and rows() == 0 and js(f"{W}.notes.getBoundingClientRect().height") < 60)
    shot(f"{label}待處理收成一行")
    js(f"{W}.notes.querySelector('[data-notesfold]').click()"); settle(0.4)
    check(f"{label}：點那一行展開清單、每則兩行", state() == "open" and rows() == 14 and lines() == 2)
    check(f"{label}：清單不超過對話視窗 40%、超過可捲", cap() and js(f"(() => {{ const n = {W}.notes; return n.scrollHeight > n.clientHeight; }})()"))
    shot(f"{label}待處理清單")
    js(f"{W}.notes.querySelector('.nr .x').click()"); settle(0.2)
    check(f"{label}：點某一則展開全文、區塊仍在上限內", lines() > 2 and cap())
    shot(f"{label}待處理展開一則")
    js(f"{W}.notes.querySelector('.nr .x').click()"); settle(0.2)
    check(f"{label}：再點收回兩行", lines() == 2)
    js(f"{W}.notes.querySelector('.nr .when').click()")
    check(f"{label}：點時間不展開", lines() == 2)
    js(f"{W}.notes.querySelector('.nr button').click()"); settle(0.3)
    check(f"{label}：按知道了只送關閉、不改展開狀態", js("window.__closed.length") == 1 and state() == "open")
    js(f"{W}.notes.querySelector('[data-notesfold]').click()"); settle(0.4)
    check(f"{label}：再點那一行收回成一行", state() == "shut" and rows() == 0)
    js(f"window.api = window.__realApi; delete window.__realApi; fillNotes('{room}')"); settle(0.5)   # 還原成真實的提醒


def check_buttons(mobile):
    """點房間、點成員的按鈕分層（docs/room-buttons.md）：外面只有指定的幾顆，其他的一顆不少地在管理面板和「更多」。
    手機和電腦同一組；紅點出現時字和寬度不變。"""
    device = "手機" if mobile else "電腦"
    texts = lambda box: js(f"[...document.querySelectorAll({json.dumps(box + ' button')})].map(b => b.textContent.split('：')[0])") or []
    has = lambda sel: js(f"!!document.querySelector({json.dumps(sel)})")
    sections = lambda: js("[...document.querySelectorAll('.mobilePanel .sect')].map(n => n.textContent)")
    press = lambda sel: (js(f"document.querySelector({json.dumps(sel)})?.click()"), settle(.6))
    def fits(sel):
        return js(f"""(() => {{ const r = document.querySelector({json.dumps(sel)})?.getBoundingClientRect();
            return !!r && r.width > 0 && r.left >= 0 && r.top >= 0 && r.right <= innerWidth && r.bottom <= innerHeight; }})()""")
    def select(rid):
        js(f"while (S.layers.length) closeTop(); S.mode = null; S.addRooms = false; S.multi.clear(); S.sel = '{rid}'; render()"); settle()
    one, two = [call("POST", "/api/rooms", name=n)["room_id"] for n in ("按鈕甲" + device, "按鈕乙" + device)]
    who = "btn-" + ("m" if mobile else "d")
    call("POST", "/api/register", session=who, name="按鈕員" + device, kind="claude")
    call("POST", "/api/move", session=who, room_id=one)
    call("POST", f"/api/rooms/{one}/pos", x=3000, y=0); call("POST", f"/api/rooms/{two}/pos", x=3600, y=0)
    call("POST", "/api/desk", session="m"); sync()
    js("""window.__btnView = {...S.view}; window.__btnLocal = [S.local, S.local && {...S.local}];
        S.local = { open: true, acc: true, window_accounts: { claude: ['claude', 'claude2'] } }""")
    js("if (mobileLayout() && !document.body.classList.contains('mobileMap')) $('fit').click()"); settle()
    js("S.view = {x: -3000 * .5 + 40, y: 220, k: .5}; applyView()")
    host = "私訊" + js("OWNER()")
    outside = ["房間對話", "白板", "資料夾", "隱藏", "▾", "管理"]
    select(one)
    check(f"{device}：點房間外面只有這幾顆", texts("#roombar") == outside and fits("#roombar"))
    shot(f"按鈕整理-{device}-點房間")
    press("#roomManage")
    check(f"{device}：管理面板的房間設定一顆不少", texts("#roomSettings") == ["改房名", "互相 @ 上限", "工具把關", "暫停", "多選", "刪除"])
    check(f"{device}：管理先放房間設定，成員在最後、有換主持", sections() == ["房間設定", "成員"]
          and has(f".mobilePanel [data-member={who}]") and has("#changeOwner") and not has("#roleSettings"))
    shot(f"按鈕整理-{device}-管理面板")
    press("#roomSettings [data-gate]")
    check(f"{device}：一般房的工具把關點開直接選模式", len(texts(".menu-pop")) == 3 and not has(".mobilePanel"))
    # 只在開面板時換成 30 人，避免測試核心的其他清單也多出 29 人。
    select(one)
    js("""(() => {
        const r = roomOf(S.sel), saved = r.members;
        r.members = Array.from({length:30}, (_, i) => ({...saved[0], session:'many'+i, name:'成員 '+(i+1)}));
        try { $('roomManage').click(); } finally { r.members = saved; }
    })()"""); settle()
    check(f"{device}：30 人房打開管理，不用捲動就看見所有房間設定按鈕", fits("#roomSettings") and js("""(() => {
        const box = $('roomSettings');
        return !box.closest('.mobilePanel').scrollTop && document.querySelectorAll('.mobilePanel [data-member]').length === 30
            && [...box.querySelectorAll('button')].every(b => {
                const r = b.getBoundingClientRect();
                return b.contains(document.elementFromPoint(r.x + r.width/2, r.y + r.height/2));
            });
    })()"""))
    shot(f"按鈕整理-{device}-30人管理面板")
    check(f"{device}：清單可捲到第 30 人，房間設定留在原位", js("""(() => {
        const list = document.querySelector('.mobilePanel [data-member]').parentElement;
        const top = $('roomSettings').getBoundingClientRect().top;
        list.scrollTop = list.scrollHeight;
        return list.scrollTop > 0 && list.lastElementChild.getBoundingClientRect().bottom <= list.getBoundingClientRect().bottom + 1
            && $('roomSettings').getBoundingClientRect().top === top;
    })()"""))
    select(one); press("#roomManage"); press("#roomPause"); sync()
    paused = bool(call("GET", f"/api/rooms/{one}").get("paused"))
    select(one); press("#roomManage")
    check(f"{device}：暫停後面板換成解除暫停", paused and "解除暫停" in texts("#roomSettings"))
    press("#roomPause"); sync()
    check(f"{device}：解除暫停存進核心", paused and not call("GET", f"/api/rooms/{one}").get("paused"))
    select(one); press("#roomManage"); press("#addRooms")
    on = js("S.addRooms"); press("#roomManage")
    check(f"{device}：多選中，面板那顆變成取消多選", on and "取消多選" in texts("#roomSettings"))
    js("while (document.querySelector('.mobilePanel')) closeTop()"); settle()
    roof = f'#svg [data-room="{two}"] [data-roof]'
    js(f"S.view = {{x: -3600 * .5 + 60, y: 220, k: .5}}; applyView()"); settle()
    if has(roof):
        x, y = center(roof)
        if mobile:
            for kind, points in (("touchStart", [dict(x=x, y=y)]), ("touchEnd", [])):
                ws.cdp("Input.dispatchTouchEvent", type=kind, touchPoints=points)
        else:
            click(x, y)
        settle()
    check(f"{device}：按了多選再點另一間，兩間都選起來", sorted(js("[...S.multi]") or []) == sorted([one, two]))
    js("setMulti([])"); settle()
    js("S.view = {x: -3000 * .5 + 40, y: 220, k: .5}; applyView()")
    call("POST", "/api/move", session="m", room_id=one)
    call("POST", f"/api/rooms/{one}/owner", session="m"); sync()
    select(one)
    owned = call("GET", f"/api/rooms/{one}")["owner"] == "m"
    check(f"{device}：維修當主持的房多一顆私訊主持", (texts("#roombar") == [outside[0], host, *outside[1:]]) == owned)
    shot(f"按鈕整理-{device}-點維修當主持的房")
    call("POST", f"/api/rooms/{one}/owner", session="user"); call("POST", "/api/move", session="m", room_id=""); sync()
    # 專屬管道
    js("while (S.layers.length) closeTop(); S.sel = null; S.mode = 'm'; render()"); settle()
    check(f"{device}：點維修外面只有這幾顆", texts("#roombar") == ["房間對話", host, "白板", "資料夾", "管理"] and fits("#roombar"))
    shot(f"按鈕整理-{device}-點維修")
    press("#roomManage")
    check(f"{device}：專屬管道依序是房間設定、職位、成員", sections() == ["房間設定", "職位", "成員"]
          and texts("#roomSettings") == ["改房名", "互相 @ 上限", "工具把關", "暫停"]
          and texts("#roleSettings") == ["改職位", "改名", "卸任"])
    shot(f"按鈕整理-{device}-維修管理面板")
    press("#roomSettings [data-gate]")
    scopes = texts(".menu-pop")
    check(f"{device}：維修的工具把關先選這間房或全域", scopes == ["這間房", "全域"])
    press(".menu-pop button:last-child")
    check(f"{device}：選了範圍再選模式", len(scopes) == 2 and len(texts(".menu-pop")) == 3)
    js("while (S.layers.length) closeTop()"); settle()
    call("POST", "/api/desk", session="r"); sync()
    js("S.mode = 'r'; render()"); settle(); press("#roomManage")
    check(f"{device}：常駐的職位一組多一顆權限", texts("#roleSettings") == ["改職位", "權限", "改名", "卸任"])
    js("while (S.layers.length) closeTop()"); settle()
    # 成員
    member = f"dotMenu(S.ov.rooms.find(r => r.room_id === '{one}').members.find(m => m.session === '{who}'), S.ov.rooms.find(r => r.room_id === '{one}'), innerWidth, innerHeight)"
    js(member); settle()
    check(f"{device}：點成員外面只有這幾顆", texts("#memberMenu") == ["私訊", "開視窗", "▾", "改名", "在做什麼", "⋯ 更多"] and fits("#memberMenu")
          and js("getComputedStyle(document.querySelector('#memberMenu .acctarrow'), '::before').content") == "none")
    shot(f"按鈕整理-{device}-點成員")
    width = js(f"document.querySelector('#memberMenu [data-dm={who}]').offsetWidth")
    press("#memberMore")
    check(f"{device}：更多裡一顆不少", texts("#memberMenu") == ["@ 他", "移房", "勿擾", "標下線", "做事中先不打擾", "acc"] and fits("#memberMenu"))
    shot(f"按鈕整理-{device}-更多")
    js("while (S.layers.length) closeTop()"); settle()
    dm = call("POST", "/api/dm", session=who)["room_id"]
    call("POST", f"/api/rooms/{dm}/post", text="在嗎")
    call("POST", "/api/ack", session=who, room_id=dm, seq=call("GET", f"/api/rooms/{dm}/history")[-1]["seq"])
    call("POST", "/api/dm/answer", session=who, text="在。"); sync()
    js(member); settle()
    check(f"{device}：私訊有新訊息時掛紅點，字和寬度不變", js(f"agentBy('{who}').dm?.unread") and has(f"#memberMenu [data-dm={who}] .dmred")
          and js(f"(b => [b.textContent, b.offsetWidth])(document.querySelector('#memberMenu [data-dm={who}]'))") == ["私訊", width])
    shot(f"按鈕整理-{device}-紅點")
    js("while (S.layers.length) closeTop(); S.sel = S.mode = null; S.local = __btnLocal[0]; S.view = __btnView; applyView(); render()"); settle()
    call("POST", "/api/move", session=who, room_id="")
    call("POST", "/api/off", session=who, on=1)
    for rid in (one, two):
        call("POST", f"/api/rooms/{rid}/delete")
    sync()


def check_mobile_controls():
    role = '#outside [data-global="m"]'

    def layout(label):
        rows = []
        for y in (45, 445):  # 第二個位置的房間會碰到按鈕列
            js(f"S.view = {{x:70, y:{y}, k:.55}}; applyView()"); settle()
            tap(role)
            rows.append(js("""(() => {
                const bar = $('roombar');
                return bar.offsetWidth > 0 && getComputedStyle(bar).flexWrap === 'wrap'
                    && bar.scrollHeight <= bar.clientHeight && bar.scrollWidth <= bar.clientWidth;
            })()"""))
            if y == 45:
                shot("手機按鈕列" + label)
            tap(role)
        check("手機：" + label + "，兩個地圖位置都完整顯示按鈕列", rows == [True, True])

    symmetric = """(() => {
        const [l, i, r, t] = ['clip','input','send','target'].map(id => $(id).getBoundingClientRect());
        return $('clip').querySelector('svg')?.getBoundingClientRect().width > 0 &&
            l.width === r.width && l.height === r.height && l.height >= 40 && l.top === r.top &&
            l.bottom === i.bottom && l.right < i.left && r.left > i.right &&
            Math.abs(i.left + i.right - innerWidth) <= 1 && t.bottom <= i.top && t.width < i.width;
    })()"""
    check("手機：迴紋針和送出在輸入框兩側對稱、同高", js(symmetric))
    layout("點職位")
    check("手機：工具、＋、問號分三格，設定在問號正上方", js("""(() => {
        const [t, n, s, h] = ['mobileTools', 'newRoom', 'mobileSettings', 'mobileHelp'].map(id => $(id).getBoundingClientRect());
        return $('mobileSettings').innerText === '設定' && $('mobileTools').innerText === '工具' &&
            t.width > 0 && t.right < n.left && n.right < h.left && t.top === n.top && n.top === h.top &&
            s.bottom < h.top && s.left === h.left &&
            s.height === h.height && Math.abs(s.width - h.width) < 1;
    })()"""))
    if visible("#mobileSettings"):
        js("fitMobileMap()"); settle()
        tap("#mobileSettings")
        shot("手機設定面板")
        check("手機：設定有成員上下文", js("!!document.querySelector('.mobilePanel [data-ctxmode]')")
              and not visible(".mobilePanel #mobileTools"))
        check_context_panel(True)
        js("document.querySelector('.mobilePanel').scrollTop = 0")
        back()
        check("手機：返回關設定", not visible(".mobilePanel") and visible("#mobileSettings"))
        js("store.set('compactBar', true)")          # 拿掉的「一排」設定：這台瀏覽器還記著也不理它
        ws.cdp("Page.reload"); until("typeof S !== 'undefined' && !!S.ov")
        layout("舊的一排設定不生效")

    # 前一頁用不同網址，確實按到離開，不能靠檢查程式自己的層數判定。
    ws.cdp("Page.navigate", url=BASE + "/?back-test")
    until("location.search === '?back-test' && typeof S !== 'undefined' && !!S.ov")
    tap("#target")
    tap(f'[data-destination="{r1}"]')
    check("手機：點送到可換房間", js("targetInfo().room") == r1 and visible("#roombar"))
    shot("手機輸入區")
    tap("#viewChat")
    check("手機：滿版對話也保留對稱輸入區", visible(".activeChat") and js(symmetric))
    check("手機：滿版對話不顯示送到（就是這間）", not visible("#target") and js("targetInfo().room") == r1)
    shot("手機滿版對話輸入區")
    js("""$('input').value = '甲的草稿'; addFiles([new File(['a'], 'a.txt')])""")
    js("chooseTarget()")                      # 滿版時畫面上沒有送到那行，換房走同一個選單
    tap(f'[data-destination="{r2}"]')
    check("手機：滿版換房不帶走原房草稿和附件", js("targetInfo().room") == r2 and js("!$('input').value && !S.attach.length"))
    back()
    check("手機：返回上間對話恢復草稿和附件", js("targetInfo().room") == r1 and
          js("$('input').value === '甲的草稿' && S.attach[0]?.name === 'a.txt'"))
    back()
    check("手機：返回關對話，留下房間按鈕列", js("location.search") == "?back-test"
          and visible("#roombar") and not visible(".activeChat"))
    if visible("#roombar"):
        tap("#roombar .split-arrow")
        menu = visible(".menu-pop")
        back()
        check("手機：返回先收隱藏下拉", menu and visible("#roombar") and not visible(".menu-pop"))
        tap("#mobileNotes")
        tap("#mobileMenu")
        tap("#quota [data-mecard]")
        back()
        check("手機：返回關個人面板後抽屜還在", not visible(".mep") and visible("#quota"))
        back()
        check("手機：返回收起抽屜後還在提醒", not visible("#quota") and visible("#mobileRooms"))
        back()
        check("手機：返回從提醒回到房間選取", visible("#roombar") and not visible("#mobileRooms"))
        tap("#mobileSettings")
        touch_at(*js("""(() => { const r = document.querySelector('.mobilePanel').getBoundingClientRect();
            return [Math.max(2, r.left / 2), r.bottom - 20]; })()"""))
        check("手機：點設定面板外關閉", not visible(".mobilePanel"))
        tap("#mobileMenu")
        opened = visible("#quota")
        tap("#mobileMenu")
        check("手機：用同一顆按鈕收起抽屜", opened and not visible("#quota"))
        back()
        check("手機：抽屜收起後返回直接關按鈕列", js("location.search") == "?back-test" and not visible("#roombar"))
        back()
        until("location.search === '' && typeof S !== 'undefined' && !!S.ov")
        check("手機：全部關完再返回才離開", js("location.href") == BASE + "/")
    if js("location.search"):
        ws.cdp("Page.navigate", url=BASE + "/")
        until("location.search === '' && typeof S !== 'undefined' && !!S.ov")


def check_blank_tap(mobile):
    device = "手機" if mobile else "電腦"
    blank = """(() => { const b = $('stage').getBoundingClientRect();
        const orbs = [...document.querySelectorAll('#svg .dot > .orb')].map(o => o.getBoundingClientRect());
        for (let y = b.bottom - 30; y > b.top + 30; y -= 20) for (let x = b.left + 30; x < b.right - 30; x += 20)
            if (['stage', 'svg'].includes(document.elementFromPoint(x, y)?.id) &&
                orbs.every(o => Math.hypot(x - o.x - o.width / 2, y - o.y - o.height / 2) > 40)) return [x, y]; })()"""
    typing = "document.activeElement === $('input')"
    press = (lambda: touch_at(*js(blank))) if mobile else (lambda: (click(*js(blank)), settle()))

    def state():
        return js("[S.sel, S.mode, S.multi.size]")

    js("Object.keys(S.wins).forEach(closeWin); setMulti([]); $('input').blur()"); settle()
    js("if (mobileLayout()) fitMobileMap(); else fitAll()"); settle()
    for name, pick in (("選了房", f"selectRoom('{r1}')"), ("職位選項開著", "S.mode = 'm'; render()")):
        # 手機從對話退回地圖時焦點常還留在輸入框（鍵盤只是收起來）：先放焦點重現
        js(pick + ("; $('input').focus()" if mobile else "")); settle()
        press()
        if not mobile:
            check(f"{device}：{name}時點空白照舊、不聚焦輸入框", js("S.sel") is None and js("S.multi.size") == 0 and not js(typing))
            continue
        check(f"{device}：{name}時第一下點空白只取消選取、不叫鍵盤", state() == [None, None, 0] and not js(typing))
        press()
        check(f"{device}：{name}取消後再點一下空白，聚焦輸入框、送到常駐", js(typing) and state() == [None, None, 0]
              and js("targetInfo().sid === (globals().find(g => g.kind === 'resident') || globals()[0]).sid"))
        js("$('input').blur()"); settle()
    if mobile:
        press()
        check("手機：沒選東西時點空白叫出鍵盤", js(typing))
        js("$('input').blur()"); settle()
    if not mobile:
        press()
        check("電腦：沒選東西時點空白不聚焦輸入框", not js(typing))
    js("setMulti([]); $('input').blur()"); settle()


def stop_core():
    core.terminate(); core.wait(timeout=10)


def start_core():
    global core
    core = spawn_core()
    end = awake.now + 15
    while True:
        try:
            return call("GET", "/api/overview")
        except OSError:
            if awake.now > end:
                raise
            time.sleep(0.1)


def check_link(mobile, room):
    """核心停掉再開（重建核心那十秒）：最上面出提示、很久沒回來改寫原因、回來後自己消失，並補抓總覽、開著的房間和私訊；
    打到一半的字都還在，頁面沒有重新載入。最後是中間轉送回 502（核心沒回、電腦連得到）。"""
    device = "手機" if mobile else "電腦"
    who = "a3" if mobile else "a2"
    banner = "(() => { const b = $('linkbar'); return getComputedStyle(b).display !== 'none' && b.getBoundingClientRect().height > 0; })()"
    text = lambda: js("$('linkbar').textContent")
    js("""(() => { window.testEventStream = new AbortController();           // 前一段中止過串流，換一個新的
        if (window.__linkWrapped) return; window.__linkWrapped = true;
        const inner = window.fetch;
        window.fetch = (u, o) => {
            const url = String(u);
            if (window.__failing && url.startsWith(window.__failing)) return Promise.reject(new TypeError('Failed to fetch'));
            if (window.__gateway && url.startsWith('/api/')) return Promise.resolve(new Response('Bad Gateway', { status: 502 }));
            if (url === '/api/overview?slim=1') window.__probes?.push(performance.now());     // 不帶身分的是重連的那一下
            else if (url.startsWith('/api/overview?')) window.__polls?.push(performance.now());
            const got = inner(u, o);
            if (url === '/api/events') got.then(r => { if (r.ok) window.__streams = (window.__streams || 0) + 1; }, () => {});
            return got;
        }; })()""")
    js(f"openDm({{ session: '{who}' }})"); until("Object.values(S.wins).some(w => w.dm)")
    dm = js(f"Object.keys(S.wins).find(id => S.wins[id].dm?.session === '{who}')")
    dm_box = f"S.wins[{json.dumps(dm)}].el.querySelector('.wform textarea')"
    # 手機的對話共用底下那一欄（各房各存草稿）；電腦的視窗各有自己的輸入框
    js(f"(() => {{ const n = {'$(\'input\')' if mobile else dm_box}; n.value = '私訊打到一半'; }})()")
    js(f"openWin({json.dumps(room)})"); until(f"!!S.wins[{json.dumps(room)}]")
    drafts = {"底下那欄": "$('input')"}
    if not mobile:
        drafts.update({"房間視窗": f"S.wins[{json.dumps(room)}].el.querySelector('.wform textarea')", "私訊視窗": dm_box})
    for i, box in enumerate(drafts.values()):
        if box != dm_box:
            js(f"(() => {{ const n = {box}; n.value = '打到一半{i}'; n.dispatchEvent(new Event('input')); }})()")
    typed = {name: js(f"{box}.value") for name, box in drafts.items()}
    settle()
    check(f"{device}：核心連得到時沒有斷線提示", not js(banner))
    js("window.__still = true; window.__probes = []; window.__polls = []")
    stop_core()
    down = js("performance.now()")
    until(banner, 5)
    check(f"{device}：核心一停，幾秒內出現「連線中斷，重新連線中…」", js(banner) and text() == "連線中斷，重新連線中…")
    check(f"{device}：提示是最上面一條細的", js("(() => { const r = $('linkbar').getBoundingClientRect(); return r.top <= 1 && r.left <= 0 && r.right >= innerWidth && r.height < 30; })()"))
    # 對話開著（手機滿版）時看對話的標題列，電腦看頂列：都要往下讓，按鈕不被蓋住
    head = f"S.wins[{json.dumps(room)}].el.querySelector('header')" if mobile else "$('top')"
    clear = f"{head}.getBoundingClientRect().top >= $('linkbar').getBoundingClientRect().bottom - 0.5"
    check(f"{device}：提示不蓋住上面那排按鈕", js(banner) and js(clear))
    check(f"{device}：提示不擋輸入列", js("""(() => { const i = $('input').getBoundingClientRect(), c = document.elementFromPoint(i.x + i.width / 2, i.y + i.height / 2);
        return c === $('input') || $('input').contains(c); })()""") or not mobile)
    shot(f"斷線提示-{device}")
    until("$('linkbar').textContent.includes('核心可能沒在跑')", 25)
    check(f"{device}：一直連不回來，提示改成可能的原因", js(banner) and "核心可能沒在跑" in text())
    check(f"{device}：原因的字換行也不蓋住上面那排", js(clear))
    shot(f"斷線原因-{device}")
    check(f"{device}：從 tailnet 名稱開的頁面，原因寫 Tailscale；轉送回錯誤頁的寫核心", "Tailscale" in js("linkText('pc.tailnet.ts.net')")
          and "核心可能沒在跑" in js("linkText('pc.tailnet.ts.net', true)"))
    probes = js("window.__probes")
    gaps = [b - a for a, b in zip([down] + probes, probes)]
    print(f"  重連間隔（毫秒）：{[round(g) for g in gaps]}")
    check(f"{device}：第一次重連在幾秒內，之後間隔逐次拉長", len(gaps) >= 3 and gaps[0] < 3000
          and all(b >= a - 200 for a, b in zip(gaps, gaps[1:])) and gaps[-1] > gaps[0] * 2)
    check(f"{device}：斷線中不再每幾秒輪詢總覽", js("!!window.__polls && window.__polls.length <= 2"))
    js("window.__streams = 0")          # 核心起來之前歸零：頁面可能在下面幾個請求送完前就接回來了
    start_core()
    newroom = call("POST", "/api/rooms", name="斷線期間新房" + device)["room_id"]
    missed, private = f"斷線補抓{device}", f"斷線時的私訊{device}"
    call("POST", f"/api/rooms/{room}/post", text=missed, **{"as": "user"})
    call("POST", f"/api/rooms/{dm}/post", text=private, **{"as": "user"})
    until(f"!{banner}", 22)
    check(f"{device}：連回來後提示自動消失", not js(banner))
    has_room = f"S.ov.rooms.some(r => r.room_id === {json.dumps(newroom)})"
    until(has_room, 3)
    check(f"{device}：連回來後重抓總覽", js(has_room))
    for name, win, words in (("開著的房間對話", room, missed), ("開著的私訊", dm, private)):
        seen = f"!!S.wins[{json.dumps(win)}]?.log.textContent.includes({json.dumps(words)})"
        until(seen, 3)
        check(f"{device}：連回來後補抓{name}", js(seen))
    until("window.__streams > 0", 3)
    check(f"{device}：連回來馬上重接事件串流", js("window.__streams > 0"))
    check(f"{device}：沒有整頁重新載入", js("window.__still === true"))
    for name, box in drafts.items():
        check(f"{device}：{name}打到一半的字還在", bool(typed[name]) and js(f"{box}?.value") == typed[name])
    if mobile:
        js(f"openWin({json.dumps(dm)})"); settle()
        check(f"{device}：私訊打到一半的字還在", js("$('input').value") == "私訊打到一半")
    # 轉送回 502：tailscale serve 在核心重啟時就是這樣
    js("window.__gateway = true; refresh(); 1")
    until(banner, 5)
    check(f"{device}：轉送回 502 一樣出現提示", js(banner) and text() == "連線中斷，重新連線中…")
    js("window.__gateway = false")
    until(f"!{banner}", 8)
    check(f"{device}：502 過了提示消失", not js(banner))
    # 只有一支請求一直失敗、其他都通：提示可以時有時無，不能變成「連回來→補抓→又失敗」停不下來
    js(f"window.__polls = []; window.__failing = '/api/rooms/{room}/history'; refresh(); 1")
    time.sleep(4)
    count = js("window.__polls.length")
    check(f"{device}：只有一支請求一直失敗時不會停不下來地重抓（4 秒內 {count} 次）", count <= 10)
    js("window.__failing = ''; window.__polls = null"); until(f"!{banner}", 8)
    check(f"{device}：那支請求好了提示消失", not js(banner))
    js(f"(() => {{ for (const n of document.querySelectorAll('textarea')) n.value = ''; for (const id of Object.keys(S.wins)) closeWin(id); }})()"); settle()


class Relay(socketserver.BaseRequestHandler):
    """像 tailscale serve 那樣擋在核心前面：核心在就原樣轉，核心沒在就自己回 502。"""

    def handle(self):
        try:
            core_side = socket.create_connection(("127.0.0.1", PORT), timeout=5)
        except OSError:
            self.request.recv(65536)
            self.request.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/plain\r\nContent-Length: 11\r\n"
                                 b"Connection: close\r\n\r\nBad Gateway")
            return
        other = {self.request: core_side, core_side: self.request}
        try:
            with core_side:
                core_side.settimeout(None)
                while True:
                    for end in select.select(list(other), [], [])[0]:
                        data = end.recv(65536)
                        if not data:
                            return
                        other[end].sendall(data)
        except OSError:
            pass


def check_gateway_page(mobile):
    """裝成 App、經轉送連進來的人，剛好在核心重啟時打開：拿到的是快取的畫面和斷線提示，核心回來自己接上。"""
    device = "手機" if mobile else "電腦"
    relay = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Relay)
    relay.daemon_threads = True
    threading.Thread(target=relay.serve_forever, daemon=True).start()
    target = ws.cdp("Target.createTarget", url="about:blank")["targetId"]
    other = TcpWS(next(t for t in json.loads(urllib.request.urlopen(f"http://127.0.0.1:{DEBUG}/json").read())
                       if t["id"] == target)["webSocketDebuggerUrl"])
    there = lambda expr: other.cdp("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True).get("result", {}).get("value")

    def wait(expr, cap):
        end = awake.now + cap
        while not there(expr) and awake.now < end:
            time.sleep(0.1)
        return bool(there(expr))

    banner = "!!document.getElementById('linkbar')?.classList.contains('on')"
    try:
        other.cdp("Emulation.setDeviceMetricsOverride", width=412 if mobile else 1400, height=860 if mobile else 900, deviceScaleFactor=1, mobile=mobile)
        other.cdp("Page.navigate", url=f"http://127.0.0.1:{relay.server_address[1]}/")
        ready = wait("typeof S === 'object' && !!S.ov && !!navigator.serviceWorker.controller", 15)
        check(f"{device}：經轉送打開，service worker 裝好", ready)
        if not ready:                      # 偶爾整頁沒載入（12-24 完整跑遇過一次，單獨跑 84 次沒重現）：留下查得到原因的東西
            print("  頁面狀態", there("""(async () => { const r = await navigator.serviceWorker?.getRegistration();
                return JSON.stringify([location.href, document.readyState, document.body?.innerText.slice(0, 200), typeof S, typeof S === 'object' && !!S.ov,
                    !!navigator.serviceWorker?.controller, r && [r.installing?.state, r.waiting?.state, r.active?.state]]); })()"""))
        stop_core()
        try:
            other.cdp("Page.reload")
            time.sleep(0.5)
            check(f"{device}：核心停著時重開，拿到快取的畫面而不是轉送的 502 頁",
                  wait("document.readyState === 'complete' && !!document.getElementById('bar') && !!document.getElementById('linkbar')", 8))
            check(f"{device}：快取的畫面上出現斷線提示", wait(banner, 8))
        finally:
            start_core()
        room = call("POST", "/api/rooms", name="重開後的房" + device)["room_id"]
        check(f"{device}：核心回來後提示消失、房間出現",
              wait(f"!({banner}) && !!S.ov?.rooms.some(r => r.room_id === {json.dumps(room)})", 20))
    finally:
        ws.cdp("Target.closeTarget", targetId=target)
        relay.shutdown(); relay.server_close()
    js("probeLink()"); until("!$('linkbar').classList.contains('on')", 20)      # 主頁面也跟著斷過，等它接回來再往下


def check_dm(mobile):
    """成員對話：下線的成員按「私訊」標回線上、沒有視窗也直接能打字、「開視窗」是選用的、來回、地圖標記、私訊裡的 @ 不流到別房。
    開視窗那一段用假的小幫手回應；視窗狀態照轉送程式的方式回報給測試核心。"""
    device = "手機" if mobile else "電腦"
    who, name = ("a3", "工人B") if mobile else ("a2", "工人A")
    box, send = ("#input", "#send") if mobile else (".win[data-win^=D] textarea", ".win[data-win^=D] .wform button")

    def press(selector):
        (tap if mobile else lambda s: (click(*center(s)), settle()))(selector)

    def windows(*sids):
        call("POST", "/api/windows", sessions=list(sids), windows=list(sids)); sync()

    def bar():
        return js("document.querySelector('.win[data-win^=D] .dmbar')?.textContent")

    def said():
        return [e["text"] for e in call("GET", f"/api/rooms/{room}/history") if e["type"] == "post"]

    rooms_before = len(call("GET", "/api/overview")["rooms"])
    windows()
    call("POST", "/api/off", session=who, on=1)
    js("""(() => { window.__chat = []; window.__realLocal = local; window.__hadLocal = S.local; window.__reply = { state: 'opening' };
        S.local = { open: true, window_accounts: {} };
        local = async (method, path, data) => { if (path === '/local/chat') { __chat.push(data.session); return __reply; } return {}; }; })()""")
    sync()
    js(f"goneMenu(S.ov.rooms.find(r => r.room_id === '{r1}'), 100, 200)"); until(f"!!document.querySelector('.pop [data-dm={who}]')")
    check(f"{device}：下線的成員也有「私訊」鈕", js(f"!!document.querySelector('.pop [data-dm={who}]')"))
    press(f".pop [data-dm={who}]")
    until("!!document.querySelector('.win[data-win^=D]')"); settle()
    room = js("document.querySelector('.win[data-win^=D]').dataset.win")
    me = next(a for a in call("GET", "/api/overview")["agents"] if a["session"] == who)
    locked, opener = lambda: js(f"document.querySelector('{box}').disabled"), ".win[data-win^=D] [data-act=window]"
    check(f"{device}：按私訊就標回線上，不請小幫手開視窗", not me["off"] and js("__chat") == [])
    check(f"{device}：沒有視窗也直接能打字，狀態列不佔位", not locked() and not js(f"document.querySelector('{send}').disabled") and not bar())
    check(f"{device}：對話框沒有白板、資料夾、管理", not js("!!document.querySelector('.win[data-win^=D] :is([data-act=board],[data-act=folder],[data-act=manage])')"))
    check(f"{device}：對話框上面有選用的「開視窗」", visible(opener) and js(f"document.querySelector('{opener}').textContent") == "開視窗")
    shot(f"成員對話-{device}-沒有視窗")
    press(opener); until("__chat.length")
    check(f"{device}：按了才請小幫手開，開的時候照樣能打字", js("__chat") == [who] and "正在開視窗" in bar() and not locked() and not visible(opener))
    shot(f"成員對話-{device}-正在開視窗")
    windows(who)
    until("!document.querySelector('.win[data-win^=D] .dmbar').textContent")
    check(f"{device}：視窗開好，狀態列和鈕都收起", not locked() and not bar() and not visible(opener))
    js(f"document.querySelector('{box}').focus()")
    type_text("@主持甲 這句只給你看"); settle()
    check(f"{device}：私訊裡打 @ 不跳名單", not visible("#suggest"))
    before = len(call("GET", f"/api/rooms/{r1}/history"))
    press(send); until("document.querySelector('.win[data-win^=D] .log').textContent.includes('這句只給你看')")
    check(f"{device}：私訊裡寫 @ 別人也只送進這個對話", said() == ["@主持甲 這句只給你看"] and len(call("GET", f"/api/rooms/{r1}/history")) == before)
    check(f"{device}：還沒送進去時寫等它收到，不跳蓋住標題的提示", "等它收到" in bar() and not js("$('toast').offsetHeight"))
    seq = call("GET", f"/api/rooms/{room}/history")[-1]["seq"]
    call("POST", "/api/ack", session=who, room_id=room, seq=seq); sync()
    check(f"{device}：送進去後寫正在回答", "正在回答" in bar())
    call("POST", "/api/dm/answer", session=who, text="收到。\n\n- 第一步改好了\n- **第二步**在跑測試"); sync()
    check(f"{device}：回答貼進對話框、狀態列收起", js("document.querySelector('.win[data-win^=D] .log').textContent.includes('第一步改好了')") and not bar())
    if mobile:
        check("手機：對話框滿版", js("""(() => { const w = document.querySelector('.win[data-win^=D]').getBoundingClientRect(), b = $('bar').getBoundingClientRect();
            return w.left === 0 && w.right === innerWidth && w.top <= 1 && Math.abs(w.bottom - b.top) <= 1 && !document.querySelector('#top').offsetHeight; })()"""))
    check_sides(f"{device}對話框", ".win[data-win^=D]")
    shot(f"成員對話-{device}-來回")
    windows()
    check(f"{device}：視窗關了照樣能打字，「開視窗」回來", not locked() and visible(opener) and not bar())
    js("__reply = { state: 'failed', why: '這台電腦找不到這個對話' }")
    press(opener); until("document.querySelector('.win[data-win^=D] .dmbar').textContent.includes('這台電腦找不到這個對話')")
    check(f"{device}：開不了時寫出原因、給重試，照樣能打字", "這台電腦找不到這個對話" in bar() and "再試一次" in bar() and not locked())
    js("__reply = { state: 'queued' }"); press(".win[data-win^=D] .dmbar button")
    until("document.querySelector('.win[data-win^=D] .dmbar').textContent.includes('做完就開視窗')")
    check(f"{device}：背景正在跑一輪時寫做完就開，照樣能打字", "做完就開視窗" in bar() and not locked())
    windows(who)
    js(f"closeWin('{room}')"); settle()
    if mobile:
        check("手機：關掉對話後，底下的輸入框照常能用", not js("$('input').disabled || $('send').disabled") and "找人" in js("$('input').placeholder"))
        if not js("document.body.classList.contains('mobileMap')"):
            js("$('fit').click()"); settle()
    call("POST", "/api/dm/answer", session=who, text="")      # 沒有在等的，不會貼
    mark, red = f"[data-dm-mark={who}]", f"[data-dm-unread={who}]"
    has = lambda sel: js(f"!!document.querySelector('{sel}')")
    sync()
    check(f"{device}：關掉對話框回到地圖，私訊標記和紅點都沒有，房間數不變", not has(mark) and not has(red)
          and len(call("GET", "/api/overview")["rooms"]) == rooms_before and not js(f"S.ov.rooms.some(r => r.room_id === '{room}')"))
    js(f"openWin('{room}')"); until(f"!!document.querySelector('{mark}')")
    check(f"{device}：開著對話框時成員旁有私訊標記", has(mark))
    leave_dm_unanswered(device, room, who, mark)
    call("POST", "/api/dm/viewing", session=who, client="other", on=True); sync()
    check(f"{device}：另一台裝置開著也顯示", has(mark))
    call("POST", "/api/dm/viewing", session=who, client="other", on=False); sync()
    check(f"{device}：另一台關掉就消失", not has(mark))
    call("POST", f"/api/rooms/{room}/post", text="再一件")
    call("POST", "/api/ack", session=who, room_id=room, seq=call("GET", f"/api/rooms/{room}/history")[-1]["seq"])
    call("POST", "/api/dm/answer", session=who, text="這件也好了。"); sync()
    check(f"{device}：人不在對話框時它回了，成員點上有紅點、沒有泡泡", has(red) and not has(mark))
    js("fitAll()"); settle(); shot(f"成員對話-{device}-地圖紅點")
    js(f"openWin('{room}')"); until(f"!document.querySelector('{red}') && !!document.querySelector('{mark}')")
    check(f"{device}：打開看過紅點就消", not has(red) and has(mark))
    shot(f"成員對話-{device}-開著時的標記")
    js(f"closeWin('{room}')"); until(f"!document.querySelector('{mark}')")
    check(f"{device}：看過後關掉，地圖上什麼都不掛", not has(mark) and not has(red))
    js(f"openPushedRoom('{room}')"); until("!!document.querySelector('.win[data-win^=D]')")
    check(f"{device}：點通知開得到對話框", js(f"!!S.wins['{room}']") and "跟 " + name in js("document.querySelector('.win[data-win^=D] .t').textContent"))
    js(f"closeWin('{room}'); local = __realLocal; S.local = __hadLocal;"); windows(); settle()


def leave_dm_unanswered(device, room, who, mark):
    """關掉對話框時「關了」一直送不到核心：這一頁的標記照樣當下就拿掉、重抓總覽也不回來；通了之後心跳補送，不必等核心過期。"""
    core_open = lambda: next(a for a in call("GET", "/api/overview")["agents"] if a["session"] == who)["dm"]["open"]
    has = lambda: js(f"!!document.querySelector('{mark}')")
    check(f"{device}：關掉之前標記在、核心也算開著", has() and core_open())
    js("""(() => { window.__dmFetch = fetch; window.fetch = (url, o) => String(url).includes('/api/dm/viewing')
        ? Promise.reject(new TypeError('斷線')) : __dmFetch(url, o); })()""")
    check(f"{device}：退回地圖的當下標記就不見，不等核心", js(f"(() => {{ closeWin('{room}'); return !document.querySelector('{mark}'); }})()"))
    sync()
    check(f"{device}：核心還以為開著，重抓總覽後這一頁也不畫回來", core_open() and not has())
    js("window.fetch = __dmFetch; dmPresence(true)"); settle(); sync()
    check(f"{device}：連線恢復後的下一次心跳補報關了", not core_open() and not has())


def check_dm_elsewhere(mobile):
    """另一頁（ui_check 的主頁面）看得到的標記，只跟著真的在眼前的對話框：那一頁切到背景、失去焦點就消失，回來再出現。"""
    device, who = ("手機", "a3") if mobile else ("電腦", "a2")
    if mobile and not js("document.body.classList.contains('mobileMap')"):
        js("$('fit').click()"); settle()
    mark = f"!!document.querySelector('[data-dm-mark={who}]')"
    beat = js("DM_BEAT") / 1000
    target = ws.cdp("Target.createTarget", url="about:blank")["targetId"]
    other = TcpWS(next(t for t in json.loads(urllib.request.urlopen(f"http://127.0.0.1:{DEBUG}/json").read()) if t["id"] == target)["webSocketDebuggerUrl"])
    there = lambda expr: other.cdp("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True).get("result", {}).get("value")

    def gone(cap):
        """主頁面的標記幾秒後消失；過了 cap 還在就回 None。"""
        start = time.monotonic()
        while time.monotonic() - start < cap:
            if not js(mark):
                return time.monotonic() - start
            time.sleep(0.1)

    try:
        other.cdp("Emulation.setDeviceMetricsOverride", width=412 if mobile else 1400, height=860 if mobile else 900, deviceScaleFactor=1, mobile=mobile)
        other.cdp("Page.navigate", url=BASE + "/")
        end = awake.now + 8
        while awake.now < end and not there("document.readyState === 'complete' && typeof S === 'object' && !!S.ov"):
            time.sleep(0.1)
        there(f"openDm({{ session: '{who}' }}).then(() => 1, () => 1)")
        until(mark)
        check(f"{device}：另一頁開著對話框，這一頁有標記", js(mark))
        there("Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' }); document.dispatchEvent(new Event('visibilitychange'))")
        check(f"{device}：那一頁切到背景，這一頁的標記在一個心跳內消失", gone(beat) is not None)
        there("delete document.visibilityState; document.dispatchEvent(new Event('visibilitychange'))"); until(mark)
        check(f"{device}：那一頁回到眼前，標記回來", js(mark))
        there("document.hasFocus = () => false; dispatchEvent(new Event('blur'))")
        check(f"{device}：那一頁還看得到但人切到別的視窗，標記一樣消失", gone(beat) is not None)
        there("delete document.hasFocus; dispatchEvent(new Event('focus'))"); until(mark)
        check(f"{device}：切回那一頁，標記回來", js(mark))
        other.cdp("Page.setWebLifecycleState", state="frozen")      # 瀏覽器真的把那一頁藏起來並凍結：之後它什麼都送不出來
        check(f"{device}：瀏覽器把那一頁藏起來、凍結，標記在一個心跳內消失", gone(beat) is not None)
        rows = [json.loads(line) for line in open(os.path.join(data, "dm_view_log.jsonl"), encoding="utf-8")] if os.path.exists(os.path.join(data, "dm_view_log.jsonl")) else []
        mine = [r for r in rows if r["session"] == who][-6:]
        check(f"{device}：核心記下這三次開關是哪台裝置", [r["op"] for r in mine] == ["open", "close"] * 3 and len({r["client"] for r in mine}) == 1
              and {r["sent_from"] for r in mine} == {"phone" if mobile else "desktop"})
    finally:
        ws.cdp("Target.closeTarget", targetId=target)
    sync()


def dm_open(who, mobile):
    """開一個對話框、假的小幫手（記下叫了誰開視窗），給下面幾段共用。回 (頻道編號, 收拾用的函式)。"""
    js("""(() => { window.__realLocal = local; window.__hadLocal = S.local; window.__chat = [];
        S.local = { open: true, window_accounts: {} };
        local = async (method, path, data) => { if (path === '/local/chat') { __chat.push(data.session); return { state: 'opening' }; }
          return path === '/local/doing' ? { found: true, running: true, skipped: 0, partial: false,
            steps: [{ kind: 'tool', name: 'Bash', text: '還在跑的那一步', state: 'run' }] } : {}; }; })()""")
    js(f"openDm({{ session: '{who}' }})"); until("!!document.querySelector('.win[data-win^=D]')")
    room = js("document.querySelector('.win[data-win^=D]').dataset.win")

    def done():
        call("POST", "/api/ack", session=who, room_id=room, seq=call("GET", f"/api/rooms/{room}/history")[-1]["seq"])
        call("POST", "/api/dm/answer", session=who, text="好了")
        js(f"closeWin('{room}'); local = __realLocal; S.local = __hadLocal"); call("POST", "/api/windows", sessions=[], windows=[]); sync()
    return room, done


def dm_bar():
    return js("document.querySelector('.win[data-win^=D] .dmbar')?.textContent") or ""


def check_dm_background(mobile):
    """背景成員沒有視窗：按「私訊」直接能打字，不請小幫手開視窗；下線的叫回來就好。"""
    device, who = ("手機", "a3") if mobile else ("電腦", "a2")
    box = "#input" if mobile else ".win[data-win^=D] textarea"
    press = tap if mobile else (lambda s: (click(*center(s)), settle()))
    locked = lambda: js(f"document.querySelector('{box}').disabled")
    call("POST", "/api/windows", sessions=[], windows=[])
    call("POST", "/api/accounts", accounts={}, settings={who: {"model": "", "effort": ""}})      # 轉送程式回報：這個是背景成員
    call("POST", "/api/off", session=who, on=1); sync()
    room, done = dm_open(who, mobile); settle()
    check(f"{device}：背景成員按「私訊」直接能打字，不開視窗也不報錯", not locked() and js("__chat") == [] and not dm_bar())
    call("POST", f"/api/rooms/{room}/post", text="背景也收得到"); sync()
    check(f"{device}：背景成員還沒收到時寫等它收到", "等它收到" in dm_bar() and not locked())
    call("POST", "/api/off", session=who, on=1); sync()
    check(f"{device}：背景成員下線時說下線了，鈕不提開視窗", locked() and "它下線了" in dm_bar() and "視窗" not in dm_bar())
    press(".win[data-win^=D] .dmbar button:last-child"); until(f"!document.querySelector('{box}').disabled")
    check(f"{device}：背景成員叫回來就能打字，一樣不開視窗", not locked() and js("__chat") == [])
    call("POST", "/api/accounts", accounts={}, settings={})
    done()


def press_dm_busy(mobile, press, selector, who, label):
    """私訊建立後這輪總覽還沒結束又來一次推送。扣住後一輪，確認私訊不用等它。"""
    device = "手機" if mobile else "電腦"
    js("""(() => {
        const send = api, run = refreshOverview;
        window.__resumeOverview = null;
        window.__restoreOverview = () => { api = send; refreshOverview = run; window.__resumeOverview?.(); };
        api = async (...args) => {
            const result = await send(...args);
            if (args[1] === '/api/dm') refreshOverview = async () => {
                await run();
                refreshOverview = () => new Promise(resolve => { window.__resumeOverview = resolve; });
                refresh();
            };
            return result;
        };
    })()""")
    try:
        press(selector)
        opened = f"Object.values(S.wins).some(w => w.dm?.session === '{who}' && w.el.offsetWidth && (!mobileLayout() || w.el.classList.contains('activeChat')))"
        until(f"window.__resumeOverview && {opened}")
        check(f"{device}：{label}按「私訊」在下一輪總覽回來前就打開私訊", js(f"!!window.__resumeOverview && {opened}"))
    finally:
        js("__restoreOverview()")


def check_dm_remote(mobile):
    """雲端成員：選單裡一樣有「私訊」鈕，按了直接能打字、不請小幫手開視窗；狀態列寫送到哪一步、回答貼回來；沒有路送得到的，按了講原因。"""
    device = "手機" if mobile else "電腦"
    press = tap if mobile else (lambda s: (click(*center(s)), settle()))
    has = lambda sel: js(f"!!document.querySelector({json.dumps(sel)})")
    menu = lambda sid: (js(f"dotMenu(agentBy('{sid}'), S.ov.rooms.find(r => r.room_id === agentBy('{sid}').room_id), 200, 200)"), settle())
    box = "#input" if mobile else ".win[data-win^=D] textarea"
    call("POST", "/api/register", session="c-lost", kind="other", name="沒接線")
    call("POST", f"/api/rooms/{r2}/owner", session="c1")
    call("POST", "/api/windows", sessions=[], windows=[], relayed={"c1": "slack"}); sync()
    js("""(() => { window.__chat = []; window.__realLocal = local; window.__hadLocal = S.local; S.local = null;
        local = async (method, path, data) => { if (path === '/local/chat') __chat.push(data.session); return {}; }; })()""")
    for sid, name in (("c1", "雲端成員"), ("a4", "小幫手沒開時的本機成員")):
        menu(sid)
        check(f"{device}：{name}的選單有「私訊」鈕", has(f"#memberMenu [data-dm={sid}]:not(.blocked)"))
        if sid == "c1":
            shot(f"雲端成員私訊-{device}-選單")
        js("closeTop()"); settle()
    menu("c1")
    if has("#memberMenu [data-dm=c1]"):
        press_dm_busy(mobile, press, "#memberMenu [data-dm=c1]", "c1", "雲端主持")
        until("!!document.querySelector('.win[data-win^=D]')")
    settle()
    check(f"{device}：雲端成員按「私訊」直接能打字，不開視窗", has(box) and not js(f"document.querySelector('{box}').disabled") and js("__chat") == [] and not dm_bar())
    room = js("document.querySelector('.win[data-win^=D]')?.dataset.win")
    if room:
        call("POST", "/api/touch", session="c1"); call("POST", f"/api/rooms/{room}/post", text="在嗎"); sync()
        check(f"{device}：雲端成員還沒收到時寫等它收到", "等它收到" in dm_bar() and not has(".win[data-win^=D] .dotoggle"))
        call("POST", "/api/ack", session="c1", room_id=room, seq=call("GET", f"/api/rooms/{room}/history")[-1]["seq"]); sync()
        check(f"{device}：雲端成員收到後寫等它回", "等它回" in dm_bar())
        shot(f"雲端成員私訊-{device}-等它回")
        status, _ = call_raw("POST", f"/api/rooms/{room}/post", text="在，什麼事？", **{"as": "c1"}); sync()
        check(f"{device}：雲端成員的回答貼進對話框、狀態列收起", status == 200 and "在，什麼事？" in js("document.querySelector('.win[data-win^=D] .log').textContent") and not dm_bar())
        js(f"closeWin('{room}')"); settle()
    menu("c-lost")
    check(f"{device}：沒有路送得到的成員，「私訊」鈕還在、標成送不到", has("#memberMenu [data-dm=c-lost].blocked"))
    if has("#memberMenu [data-dm=c-lost]"):
        press("#memberMenu [data-dm=c-lost]")
    check(f"{device}：按了講出原因，不開空的對話框", "沒有接上收訊息的方式" in js("$('toast').textContent") and not has(".win[data-win^=D]"))
    shot(f"雲端成員私訊-{device}-送不到的原因")
    js("while (document.querySelector('#memberMenu')) closeTop(); local = __realLocal; S.local = __hadLocal"); settle()


def check_dm_queue(mobile):
    """它還在回答前一則時又傳一則：「正在回答…」那顆鈕留著、點開的步驟不會收掉。"""
    device, who = ("手機", "a3") if mobile else ("電腦", "a2")
    toggle, steps = ".win[data-win^=D] .dotoggle", ".win[data-win^=D] .dmdo"
    press = tap if mobile else (lambda s: (click(*center(s)), settle()))
    shown = lambda: js(f"!!document.querySelector('{steps}')?.offsetHeight && document.querySelector('{steps}').textContent.includes('還在跑的那一步')")
    call("POST", "/api/windows", sessions=[who], windows=[who]); sync()
    room, done = dm_open(who, mobile)
    ack = lambda: call("POST", "/api/ack", session=who, room_id=room, seq=call("GET", f"/api/rooms/{room}/history")[-1]["seq"])
    call("POST", f"/api/rooms/{room}/post", text="第一則"); ack(); sync()
    press(toggle); until(f"document.querySelector('{steps}').textContent.includes('還在跑的那一步')")
    call("POST", f"/api/rooms/{room}/post", text="第二則"); sync()
    check(f"{device}：還在回答時又傳一則，步驟照樣開著", "正在回答" in dm_bar() and shown())
    check(f"{device}：也看得出新的那則還沒收到", "新的那則等它收到" in dm_bar())
    shot(f"成員對話-{device}-連傳兩則")
    if visible(toggle):
        press(toggle)
        check(f"{device}：這時一樣收得起來", not shown())
        press(toggle); until(f"!!document.querySelector('{steps}').offsetHeight")
        check(f"{device}：再點又打開", shown())
    call("POST", "/api/dm/answer", session=who, text="第一則好了"); sync()
    check(f"{device}：前一則答完、新的還沒收到，步驟還是點得開", "等它收到" in dm_bar() and visible(toggle))
    ack(); call("POST", "/api/dm/answer", session=who, text="第二則好了"); sync()
    check(f"{device}：都答完就收起來", not dm_bar() and not shown())
    done()


def check_send_now(mobile):
    """「立刻送」：還沒收到的時候才有；做不到的說原因；房間訊息標在那則下面。"""
    device, who, name = ("手機", "a3", "工人B") if mobile else ("電腦", "a2", "工人A")
    press = lambda s: center(s) and (tap(s) if mobile else (click(*center(s)), settle()))
    bar, row = ".win[data-win^=D] .dmbar", f".win[data-win={r1}] .queued"
    now = lambda: next(a for a in call("GET", "/api/overview")["agents"] if a["session"] == who).get("now") or {}
    size = lambda sel: js(f"(() => {{ const b = document.querySelector('{sel}')?.getBoundingClientRect(); return b ? [b.width, b.height, b.left >= 0 && b.right <= innerWidth] : [0, 0, false]; }})()")
    big = lambda sel: size(sel)[0] >= (88 if mobile else 72) and size(sel)[1] >= (44 if mobile else 30) and size(sel)[2]
    call("POST", "/api/windows", sessions=[], windows=[])
    call("POST", "/api/accounts", accounts={}, settings={who: {"model": "", "effort": ""}}); sync()
    # 私訊，背景成員：送得進去
    room, done = dm_open(who, mobile); settle()
    ack = lambda rid: call("POST", "/api/ack", session=who, room_id=rid, seq=call("GET", f"/api/rooms/{rid}/history")[-1]["seq"])
    call("POST", f"/api/rooms/{room}/post", text="先停一下"); sync()
    check(f"{device}：等它收到旁邊有立刻送，按得到", js(f"document.querySelector('{bar} [data-act=sendnow]')?.textContent") == "立刻送" and big(f"{bar} [data-act=sendnow]"))
    check(f"{device}：狀態列變高，剛送出的那則還看得到", js("""(() => { const l = document.querySelector('.win[data-win^=D] .log').getBoundingClientRect(),
        m = document.querySelector('.win[data-win^=D] .log > :last-child').getBoundingClientRect(); return m.bottom <= l.bottom + 1 && m.top >= l.top; })()"""))
    shot(f"立刻送-{device}-私訊")
    press(f"{bar} [data-act=sendnow]"); sync()
    check(f"{device}：按了立刻送，核心收到、鈕寫正在送", now().get("asked") is True and "正在送" in dm_bar())
    js("S.nowAt && (S.nowAt[%s] -= 60000, nowSync())" % json.dumps(who)); settle()
    check(f"{device}：太久沒下文就說，可以再送", "轉送程式沒有回應" in dm_bar() and "再送一次" in dm_bar())
    call_raw("POST", "/api/not_now", session=who, why="它的帳號額度用完了"); sync()
    check(f"{device}：送不了寫原因", "它的帳號額度用完了" in dm_bar() and "再送一次" in dm_bar())
    ack(room); sync()
    check(f"{device}：收到了就沒有立刻送", "正在回答" in dm_bar() and "送" not in dm_bar())
    # 私訊，開著視窗的 Claude：做不到，點開說原因
    call("POST", "/api/windows", sessions=[who], windows=[who])
    call("POST", f"/api/rooms/{room}/post", text="視窗的"); sync()
    check(f"{device}：視窗成員寫不能立刻送", js(f"document.querySelector('{bar} [data-act=nowwhy]')?.textContent") == "不能立刻送" and big(f"{bar} [data-act=nowwhy]")
          and not js(f"!!document.querySelector('{bar} [data-act=sendnow]')"))
    press(f"{bar} [data-act=nowwhy]")
    check(f"{device}：點開說明為什麼，沒有超出畫面", "直接打字" in dm_bar() and js(f"document.querySelector('{bar}').scrollWidth <= document.querySelector('{bar}').clientWidth"))
    shot(f"立刻送-{device}-視窗成員的原因")
    press(f"{bar} [data-act=nowwhy]")
    check(f"{device}：再點收起來", "不能立刻送" in dm_bar() and "直接打字" not in dm_bar())
    # 知道它在跑什麼：那裡改寫指令、跑了多久、大約還要多久
    js("""(() => { const old = local; window.__run = { running: true, now: { name: 'Bash', text: 'pytest -q', since: 100, ran: 130.2 } };
        local = async (method, path, data) => path === '/local/busy' ? __run : old(method, path, data); window.__t0 = Date.now(); })()""")
    run = f"{bar} .nowrun"
    # 寫出來的秒數，和換上假資料到現在頁面自己過了幾秒，同一刻讀：電腦忙時兩個一起慢，差不會變
    both = f"""(() => {{ const m = /正在跑：pytest -q（已 (\\d+) 分 (\\d+) 秒）/.exec(document.querySelector('{bar}')?.textContent || '');
        return m ? [m[1] * 60 + +m[2], (Date.now() - __t0) / 1000] : [-1, 0]; }})()"""
    until(f"!!document.querySelector('{run}')", 6)
    first, gone = js(both)
    counts = f"(([n, t]) => n >= {first} + 3 && Math.abs(n - {first} - (t - {gone})) < 1.3)({both})"
    until(counts, 8)
    check(f"{device}：等它收到時寫正在跑什麼、跑了多久，每秒往上數，不再寫不能立刻送", 130 <= first <= 131.5 + gone and js(counts) and "不能立刻送" not in dm_bar())
    fits = f"(() => {{ const b = document.querySelector('{bar}'), t = b.querySelector('.nowrun .t').getBoundingClientRect(), r = b.getBoundingClientRect(); return b.scrollWidth <= b.clientWidth && t.right <= r.right + 1 && t.width > 0; }})()"
    shot(f"正在跑-{device}-沒估")
    if visible(run):
        press(run)
    check(f"{device}：點那一行看得到為什麼不能立刻送", "直接打字" in dm_bar() and big(run))
    js(f"document.querySelector('{run}')?.click()")
    js("__run = { running: true, now: { name: 'Shell', text: 'python3 -m pytest -q tests/test_something.py '.repeat(6), since: 200, ran: 130, usual: 310 } }")
    until(f"document.querySelector('{bar}').textContent.includes('大約還要')", 6)
    check(f"{device}：以前跑過同一條就寫大約還要多久，指令太長也看得到時間", "，大約還要 3 分）" in dm_bar() and js(fits))
    shot(f"正在跑-{device}-有估")
    js("__run = { running: true, now: { name: 'Shell', text: 'make', since: 300, ran: 400, usual: 100 } }"); until(f"document.querySelector('{bar}').textContent.includes('平常約')", 6)
    check(f"{device}：超過平常的時間就寫平常多久，不寫還要多久", "（已 6 分 4" in dm_bar() and "，平常約 2 分）" in dm_bar() and "還要" not in dm_bar())
    js("__run = { running: true }"); until(f"document.querySelector('{bar}').textContent.includes('正在想下一步')", 6)
    check(f"{device}：在忙但沒在跑指令也說得出來", "沒有在跑指令" in dm_bar() and "已 " not in dm_bar())
    ack(room); sync()
    check(f"{device}：收到了就不寫正在跑什麼", "正在回答" in dm_bar() and "正在跑" not in dm_bar() and "沒有在跑指令" not in dm_bar())
    js("__run = { running: false }"); until("!Object.values(S.wins).some(w => w.dm?.busy)", 6)
    done()
    # 房間訊息
    call("POST", "/api/windows", sessions=[], windows=[])
    js(f"openWin('{r1}')"); until(f"!!document.querySelector('.win[data-win={r1}] .log .msg')")
    seq = call("POST", f"/api/rooms/{r1}/post", text=f"@{name} 換做另一件")["seq"]; sync()
    check(f"{device}：房間訊息剛送出先不標，免得閃一下", not js(f"!!document.querySelector('{row}')"))
    until(f"!!document.querySelector('{row}')", 7)
    text = js(f"document.querySelector('.win[data-win={r1}] .msg[data-seq=\"{seq}\"] .queued')?.textContent") or ""
    check(f"{device}：那則訊息下面寫誰還沒收到、有立刻送", f"{name} 還沒收到" in text and "立刻送" in text and big(f"{row} [data-act=sendnow]"))
    check(f"{device}：標出來以後，最後一則還在畫面最底下", js(f"(() => {{ const l = document.querySelector('.win[data-win={r1}] .log'); return l.scrollHeight - l.scrollTop - l.clientHeight < 30; }})()"))
    shot(f"立刻送-{device}-房間")
    press(f"{row} [data-act=sendnow]"); sync()
    check(f"{device}：房間的按了也送到核心", now().get("asked") is True and "正在送" in (js(f"document.querySelector('{row}')?.textContent") or ""))
    ack(r1); sync()
    check(f"{device}：收到就拿掉", bool(text) and not js(f"!!document.querySelector('{row}')"))
    js(f"closeWin('{r1}')")
    call("POST", "/api/accounts", accounts={}, settings={}); sync()


def check_app_pages():
    """從地圖翻進常駐私訊。先建私訊，確認翻頁沿用同一頻道。"""
    js("""window.__oldLocal = local; window.__pageChat = [];
        local = async (method, path, data) => {
          if (path === '/local/chat') { __pageChat.push(data.session); return {state:'opening'}; }
          throw Error();
        };""")
    call("POST", "/api/windows", sessions=["r"], windows=["r"]); sync()
    dm = call("POST", "/api/dm", session="r")["room_id"]; sync()
    def no_page():
        if js("!!$('pagePeek')"):
            until("!$('pagePeek')", 1)  # 未開啟減少動態時，放手後的收尾動畫
        return js("!appPage && !flip && !chatId && !document.querySelector('.win,#pagePeek')")
    def swipe(d, end="touchEnd"):
        x, y = center("#input")
        for i in range(9):
            ws.cdp("Input.dispatchTouchEvent", type="touchMove" if i else "touchStart",
                   touchPoints=[dict(x=x, y=y-d*i/8)])
            time.sleep(.025)
        if end == "touchEnd":
            check("上滑途中只有預覽，還沒開私訊", visible("#pagePeek.ready") and js("!__pageChat.length"))
            shot("獨立頁面-412-上滑中")
        ws.cdp("Input.dispatchTouchEvent", type=end, touchPoints=[]); settle()
    if not js("document.body.classList.contains('mobileMap')"):
        tap("#fit")
    js("fitMobileMap()"); settle()
    check("手機隱藏電腦翻頁鈕", not visible("#flipPage"))
    shot("獨立頁面-412-上滑前")
    tap("#input")
    check("輕點仍可打字", no_page() and js("document.activeElement === $('input')"))
    type_text("留在地圖的草稿")
    tap("#target")
    check("點送到只開選單", visible(".targetList") and no_page())
    key("Escape"); settle()
    gesture((*center("#input"), 0, -36))
    check("短滑不翻頁", no_page())
    gesture((*center("#input"), 100, -90))
    check("斜滑不翻頁", no_page())
    gesture((*center("#input"), 0, -125), (*center("#target"), 0, -130))
    check("雙指不翻頁", no_page())
    swipe(140, "touchCancel")
    check("取消手勢不翻頁", no_page() and js("!__pageChat.length"))
    js(r"""$('input').value='aaa\n'.repeat(20); fitInput(); $('input').scrollTop=0""")
    gesture((*center("#input"), 0, -136))
    check("多行文字在輸入框裡捲動", no_page() and js("$('input').scrollTop > 0"))
    js("$('input').value='留在地圖的草稿'; fitInput(); $('fit').click()"); settle()
    gesture((*center("#input"), 0, -136))
    check("清單底下滑動不翻頁", no_page() and not js("document.body.classList.contains('mobileMap')"))
    js("$('fit').click()"); settle()
    swipe(235)
    until("!!chatId && !!S.wins[chatId]?.fromPage")
    check("上滑開現任常駐的同一個私訊", dm and js("chatId") == dm and js("__pageChat.splice(0)") == [])
    check("不帶入地圖草稿", js("!$('input').value"))
    shot("獨立頁面-412-上滑後")
    gesture((*center("#input"), 0, -136))
    check("私訊裡的輸入欄不再翻頁", js("chatId") == dm and js("!__pageChat.length"))
    gesture((*center(".activeChat header .t"), 0, 125))
    check("下滑回地圖並還原草稿", no_page() and js("$('input').value === '留在地圖的草稿'"))
    js("$('input').value=''; fitInput()")
    gesture((*center("#target"), 0, -160))
    until("!!chatId")
    check("從送到上滑只開私訊", js("chatId") == dm and not visible(".targetList"))
    tap(".activeChat header button:last-child")
    check("左上箭頭回地圖", no_page())
    # 字級放大：空框的提示字比框高，不能當成可捲動的草稿
    js("$('input').style.fontSize = '20.8px'"); settle()
    tall = js("!$('input').value && $('input').scrollHeight > $('input').clientHeight + 1")
    gesture((*center("#input"), 0, -160))
    until("!!chatId", 3)
    check("字級放大時，從空的打字框上滑照樣開私訊", tall and js("chatId") == dm)
    if js("!!chatId"):
        tap(".activeChat header button:last-child")
    js(r"$('input').value='aaa\n'.repeat(20); fitInput(); $('input').scrollTop=0")
    gesture((*center("#input"), 0, -136))
    check("字級放大時，長草稿照舊在框裡捲動、不翻頁", no_page() and js("$('input').scrollTop > 0"))
    js("$('input').style.fontSize = ''; $('input').value = ''; fitInput()"); settle()
    call("POST", "/api/global", session="r", kind=""); sync()
    js("__pageChat.length = 0")
    gesture((*center("#input"), 0, -160))
    until("$('toast').textContent.includes('還沒指定常駐')")
    check("沒指定常駐時提示、不開維修或專屬管道", no_page() and js("!__pageChat.length") and "還沒指定常駐" in js("$('toast').textContent"))
    call("POST", "/api/global", session="r", kind="resident", alias="總管"); sync()
    ws.cdp("Emulation.setTouchEmulationEnabled", enabled=False)
    ws.cdp("Emulation.setDeviceMetricsOverride", width=1400, height=900, deviceScaleFactor=1, mobile=False)
    js("$('toast').style.display='none';fitAll()"); settle()
    check("電腦輸入框旁有翻頁鈕", visible("#flipPage") and center("#clip")[0] < center("#flipPage")[0] < center("#input")[0])
    shot("獨立頁面-1400-翻頁鈕")
    click(*center("#flipPage")); until("!!document.querySelector('.win')")
    check("電腦按鈕開同一個私訊", dm and js("document.querySelector('.win')?.dataset.win") == dm and js("__pageChat.splice(0)") == [])
    shot("獨立頁面-1400-私訊")
    key("Escape"); settle()
    check("電腦關閉回地圖", no_page())
    # 加一個測試頁面。確認內容在隔離框內執行，收到的只有白名單上的資料。
    js("""appPages.push({ name: '測試頁', icon: '+', html: `<script>
        addEventListener('message', e => {
          const report = { ready: e.data };
          try { void parent.document; report.parent = true; } catch {}
          try { void localStorage; report.storage = true; } catch {}
          e.ports[0].onmessage = m => parent.postMessage({...report, update: m.data}, '*');
        });
        </script>` });
        window.__pageReport = null;
        window.__report = e => { if (e.source === document.querySelector('#appPage iframe')?.contentWindow) __pageReport = e.data; };
        addEventListener('message', __report)""")
    click(*center("#flipPage")); settle()
    check("多頁先列出名稱", js("document.querySelectorAll('#appPage nav button').length") == 2)
    click(*center("#appPage nav button:last-child")); until("!!__pageReport")
    check("隔離頁面無法讀外層或瀏覽器儲存，僅收到語言與常駐摘要",
          js("__pageReport") == {"ready": {"type": "ready", "lang": "zh-Hant"},
            "update": {"type": "update", "resident": {"name": js("nameOf('r')"), "unread": False}}})
    js("openPushedRoom(agentBy('r').dm.room_id)"); settle()
    check("點通知離開自訂頁、開原私訊", not visible("#appPage") and js("document.querySelector('.win')?.dataset.win") == dm)
    js("removeEventListener('message', __report); appPages.pop(); closeTop(); local = __oldLocal")
    call("POST", "/api/windows", sessions=[], windows=[]); sync()
    ws.cdp("Emulation.setDeviceMetricsOverride", width=412, height=860, deviceScaleFactor=1, mobile=True)
    ws.cdp("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5); settle()


def check_dm_attach():
    """手機選好的附件：狀態列、步驟、對話最後一則、房間按鈕列都停在附件上面，不互相蓋住。"""
    who = "a3"
    call("POST", "/api/windows", sessions=[who], windows=[who]); sync()
    room, done = dm_open(who, True)
    for i in range(12):
        call("POST", f"/api/rooms/{room}/post", text=f"墊高的第 {i} 則")
    call("POST", "/api/ack", session=who, room_id=room, seq=call("GET", f"/api/rooms/{room}/history")[-1]["seq"]); sync()
    pick = """(async () => { const c = Object.assign(document.createElement('canvas'), { width: 60, height: 120 }); c.getContext('2d').fillRect(0, 0, 60, 120);
        const b = await new Promise(r => c.toBlob(r)); addFiles([new File([b], '一張檔名很長很長很長的截圖.png', { type: 'image/png' })]); })()"""
    js(pick); settle()
    clear = """(sel) => { const n = document.querySelector(sel), r = n.getBoundingClientRect(), a = $('attach').getBoundingClientRect(), t = document.elementFromPoint(r.left + 20, r.top + r.height / 2);
        return a.height > 0 && r.height > 0 && r.bottom <= a.top && a.bottom <= $('bar').getBoundingClientRect().top && !!t && (n === t || n.contains(t)); }"""
    check("手機：附件和狀態列都看得到，沒有互相蓋住", js(f"({clear})('.win[data-win^=D] .dotoggle')"))
    check("手機：附件沒有蓋住對話最後一則", js(f"({clear})('.win[data-win^=D] .log > :last-child')"))
    shot("成員對話-手機-附件和狀態列")
    tap(".win[data-win^=D] .dotoggle"); until("document.querySelector('.win[data-win^=D] .dmdo').textContent.includes('還在跑的那一步')")
    check("手機：附著檔案時點得開步驟，也沒被蓋住", js(f"({clear})('.win[data-win^=D] .dmdo > div')"))
    tap("#attach .chip b"); settle()
    check("手機：拿掉附件，對話回到貼著輸入列", js("""Math.abs(document.querySelector('.win[data-win^=D]').getBoundingClientRect().bottom - $('bar').getBoundingClientRect().top) <= 1"""))
    done()
    if not js("document.body.classList.contains('mobileMap')"):
        js("$('fit').click()"); settle()
    js(f"setMulti(['{r1}'])"); settle(); js(pick); settle()
    check("手機：地圖上選了房，按鈕列也不被附件蓋住", js(f"({clear})('#roombar')"))
    js("S.attach = []; drawAttach(); setMulti([])"); settle()


def has(sel):
    return js(f"!!document.querySelector({json.dumps(sel)})")


def check_pick_once():
    """手機附檔：迴紋針先問相片或檔案；選檔視窗還沒收起來又點，只叫一次（叫第二次時 Chrome 會丟掉第一次選的檔案）；選好、取消、久等之後都能再叫。"""
    js("""(() => { window.__picks = []; window.__stop = e => { __picks.push(e.target.id); e.preventDefault(); };
        for (const n of document.querySelectorAll('#bar input[type=file]')) n.addEventListener('click', __stop); $('input').blur(); })()""")
    tap("#clip")
    check("手機：點附檔先出相片、檔案兩個選項，還沒叫選檔視窗", js("[...document.querySelectorAll('.typing-pop button')].map(b => b.textContent)") == ["相片", "檔案"]
          and js("__picks.length") == 0)
    check("手機：選單在附檔鈕上方、整個看得到，輸入區還在", js("""(() => { const m = document.querySelector('.typing-pop')?.getBoundingClientRect();
        return !!m && m.top >= 0 && m.left >= 0 && m.bottom <= $('clip').getBoundingClientRect().top && $('bar').offsetHeight > 0; })()"""))
    shot("手機附檔選單")
    touch_at(300, 300)
    check("手機：點選單外面就收起來，沒叫選檔視窗", not has(".typing-pop") and js("__picks.length") == 0)

    def pick(kind):
        """點附檔、點選項，緊接著再點一輪；回叫了哪幾個。"""
        js("__picks = []")
        for _ in range(2):
            tap("#clip")
            if has(f"[data-item={kind}]"):
                tap(f"[data-item={kind}]")
        return js("__picks")
    check("手機：相片開的是只收圖片、可以多選的選檔", pick("photo") == ["photopick"] and js("[$('photopick').accept, $('photopick').multiple]") == ["image/*", True])
    js("$('photopick').dispatchEvent(new Event('cancel')); $('input').focus()")
    check("手機：取消後可以再叫；檔案什麼都收、連點也只叫一次", pick("file") == ["filepick"] and js("[$('filepick').accept, $('filepick').multiple]") == ["", True])
    js("$('filepick').dispatchEvent(new Event('cancel'))"); tap("#clip")
    check("手機：打字時開選單，輸入框還拿著焦點（鍵盤不收）", has(".typing-pop") and js("document.activeElement === $('input')"))
    tap("[data-item=photo]")
    check("手機：打字時點選項，焦點也還在", js("document.activeElement === $('input')") and not has(".typing-pop"))
    doc = ws.cdp("DOM.getDocument")["root"]["nodeId"]
    node = ws.cdp("DOM.querySelector", nodeId=doc, selector="#photopick")["nodeId"]
    pngs = sorted(glob.glob(OUT + "-*.png"))[:2]
    ws.cdp("DOM.setFileInputFiles", nodeId=node, files=pngs); settle()
    check("手機：一次選兩張相片都附上、有縮圖", js("S.attach.length") == 2 and js("document.querySelectorAll('#attach img').length") == 2)
    js("S.attach = []; drawAttach()"); settle()
    check("手機：選好之後可以再叫", pick("file") == ["filepick"])
    js("pickingAt -= PICK_WAIT")
    check("手機：瀏覽器沒通知取消時，過一陣子也能再叫", pick("file") == ["filepick"])
    js("""for (const n of document.querySelectorAll('#bar input[type=file]')) { n.removeEventListener('click', __stop); n.dispatchEvent(new Event('cancel')); }
        $('input').blur()"""); settle()


def check_win_files(room):
    """電腦：對話視窗自己的輸入框能附檔、貼上、拖檔，房間和私訊相同；各視窗和底下那欄的附件互不相混。"""
    # 真的剪貼簿、真的拖曳要系統配合，這裡用瀏覽器收到的同一種事件
    event = """((sel, kind) => { const dt = new DataTransfer(); dt.items.add(new File([Uint8Array.from(atob('%s'), c => c.charCodeAt(0))], 'image.png', { type: 'image/png' }));
        const n = document.querySelector(sel), opt = { bubbles: true, cancelable: true };
        const e = kind === 'paste' ? new ClipboardEvent('paste', { ...opt, clipboardData: dt }) : new DragEvent(kind, { ...opt, dataTransfer: dt });
        n.dispatchEvent(e); return e.defaultPrevented; })""" % PIXEL
    call("POST", "/api/windows", sessions=["a3"], windows=["a3"]); sync()
    js(f"openDm({{ session: 'a3' }})"); until("!!document.querySelector('.win[data-win^=D]')")
    dm = js("document.querySelector('.win[data-win^=D]').dataset.win")
    call("POST", "/api/ack", session="a3", room_id=dm, seq=10**6); call("POST", "/api/dm/answer", session="a3", text="在")
    js(f"openWin('{room}')"); until(f"!!S.wins['{room}']"); sync()
    until(f"!document.querySelector('.win[data-win={dm}] textarea').disabled")
    js(f"S.wins['{dm}'].el.style.left = '60px'; S.wins['{room}'].el.style.left = '700px'"); settle(0.3)      # 並排：疊著點不到後面那個
    chips = lambda rid: js(f"document.querySelectorAll('.win[data-win={rid}] .wform .chip img').length") or 0
    for rid, label in ((dm, "私訊"), (room, "房間")):
        win = f".win[data-win={rid}]"
        other = room if rid == dm else dm
        js(f"document.querySelector('{win} textarea').focus()")
        check(f"電腦{label}視窗：在輸入框貼上截圖就附在這個視窗", js(f"{event}('{win} textarea', 'paste')") is True and chips(rid) == 1)
        check(f"電腦{label}視窗：附件沒跑到底下那欄或別的視窗", js("S.attach.length") == 0 and chips(other) == 0)
        js(f"{event}('{win} .log', 'paste')"); settle(0.3)
        check(f"電腦{label}視窗：點過對話內容再貼也附在這個視窗，游標回輸入框", chips(rid) == 2 and js("S.attach.length") == 0
              and js(f"document.activeElement === document.querySelector('{win} textarea')"))
        over = js(f"{event}('{win} .log', 'dragover')") and js(f"document.querySelector('{win}').classList.contains('drop')")
        dropped = js(f"{event}('{win} .log', 'drop')")
        check(f"電腦{label}視窗：檔案拖進來有外框提示、放開就附上", over is True and dropped is True and chips(rid) == 3
              and not js(f"document.querySelector('{win}').classList.contains('drop')"))
        js("window.__picks = 0; $('filepick').addEventListener('click', e => { __picks++; e.preventDefault(); }, { once: true })")
        if has(f"{win} .wclip"):
            click(*center(f"{win} .wclip")); settle(0.3)
        node = ws.cdp("DOM.querySelector", nodeId=ws.cdp("DOM.getDocument")["root"]["nodeId"], selector="#filepick")["nodeId"]
        ws.cdp("DOM.setFileInputFiles", nodeId=node, files=[__file__]); settle(0.3)
        check(f"電腦{label}視窗：附檔鈕開選檔視窗，選好的附在這個視窗", js("__picks") == 1 and js(f"document.querySelectorAll('{win} .wform .chip').length") == 4)
        if has(f"{win} .chip b"):
            click(*center(f"{win} .chip b")); settle(0.3)
        check(f"電腦{label}視窗：✕ 拿掉一個，輸入框、按鈕和附件都在視窗裡", js(f"""(() => {{ const w = document.querySelector('{win}').getBoundingClientRect();
            return document.querySelectorAll('{win} .wform .chip').length === 3 && [...document.querySelectorAll('{win} .wform :is(textarea, button, .tray)')].every(n => {{
              const r = n.getBoundingClientRect(); return r.width > 20 && r.left >= w.left && r.right <= w.right && r.bottom <= w.bottom; }}); }})()"""))
        shot(f"電腦{label}視窗附檔")
        js(f"S.attach = []; drawAttach(); document.querySelector('{win} .wform button').click()")
        until(f"!document.querySelectorAll('{win} .wform .chip').length && !document.querySelector('{win} .wform .wclip')?.disabled"); sync()
        said = ([e for e in call("GET", f"/api/rooms/{rid}/history") if e["type"] == "post"] or [{}])[-1]
        check(f"電腦{label}視窗：沒打字也能送，三個檔都到", len(said.get("files") or []) == 3 and js(f"document.querySelectorAll('{win} .wform .chip').length") == 0)
    js("document.activeElement.blur()")
    js(f"{event}('body', 'paste')"); settle(0.3)
    check("電腦：不在視窗裡貼，照舊附在底下那欄", js("S.attach.length") == 1 and visible("#attach .chip"))
    js("S.attach = []; drawAttach(); Object.keys(S.wins).forEach(closeWin)")
    call("POST", "/api/ack", session="a3", room_id=dm, seq=10**6); call("POST", "/api/dm/answer", session="a3", text="收到")
    call("POST", "/api/windows", sessions=[], windows=[]); sync()


PIXEL = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
ANDROID = "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/%d.0.0.0 Mobile Safari/537.36"
KEYBOARD_IMAGE = """(async () => { const c = Object.assign(document.createElement('canvas'), { width: 60, height: 120 }); c.getContext('2d').fillRect(0, 0, 60, 120);
    const dt = new DataTransfer(); dt.items.add(new File([await new Promise(r => c.toBlob(r))], 'image.png', { type: 'image/png' }));
    const at = document.activeElement; at.dispatchEvent(new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true })); })()"""


def check_rich_input():
    """安卓 Chrome：輸入框換成鍵盤認得能收圖片的那種，鍵盤插入的圖片變附件；打字、換行、組字、貼上、草稿、@ 名單都跟 textarea 一樣。"""
    val = lambda: js("$('input').value")
    at = lambda: js("[$('input').selectionStart, $('input').selectionEnd]")

    def load(ua):
        ws.cdp("Emulation.setUserAgentOverride", userAgent=ua)
        ws.cdp("Page.navigate", url=BASE + "/"); wait_load(); sync()
        js(f"openWin('{r1}')"); until(f"!!S.wins['{r1}'] && chatId === '{r1}'")

    def enter():
        """真的會換行的 Enter（key() 只送按鍵，不帶字）。"""
        ws.cdp("Input.dispatchKeyEvent", type="keyDown", key="Enter", code="Enter", windowsVirtualKeyCode=13, text="\r")
        ws.cdp("Input.dispatchKeyEvent", type="keyUp", key="Enter", code="Enter", windowsVirtualKeyCode=13)
    plain = js("navigator.userAgent")
    load(ANDROID % 130)
    check("手機：舊版安卓 Chrome 照舊用 textarea", js("$('input').tagName") == "TEXTAREA")
    load(ANDROID % 149)
    # Chrome 只替 contenteditable=true 向鍵盤宣告收圖片；plaintext-only 和 textarea 都不算
    check("安卓輸入框：是鍵盤肯給圖片的那種", js("$('input').isContentEditable && $('input').contentEditable === 'true'"))
    check("安卓輸入框：空的時候有提示字、一行高", js("getComputedStyle($('input'), '::before').content").strip('"') == "輸入訊息，@名字 找人"
          and js("$('input').offsetHeight") == 42)
    tap("#input")
    js(KEYBOARD_IMAGE); settle()
    check("安卓輸入框：鍵盤插入的圖片變成附件，不留在文字裡", js("S.attach.length") == 1 and visible("#attach img") and val() == "" and not js("$('input').childElementCount"))
    shot("安卓鍵盤插入圖片")
    js("S.attach = []; drawAttach()")
    type_text("第一行"); enter(); settle(0.3)
    check("安卓輸入框：Enter 換行、不送出，游標在新的一行", val() == "第一行\n" and at() == [4, 4])
    type_text("第二行"); enter(); enter(); type_text("第四行"); settle(0.3)
    check("安卓輸入框：連續換行算得對、只有純文字", val() == "第一行\n第二行\n\n第四行" and not js("$('input').childElementCount"))
    check("安卓輸入框：多行自己長高，有上限", 100 <= js("$('input').offsetHeight") <= 140)
    js("$('input').selectionStart = $('input').selectionEnd = 3"); type_text("尾"); settle(0.3)
    check("安卓輸入框：游標能移到中間再打", val().startswith("第一行尾\n第二行") and at() == [4, 4])
    js("""(() => { const dt = new DataTransfer(); dt.setData('text/plain', '貼<b>上\\n下'); dt.setData('text/html', '<h1>貼<img src=x>上</h1>');
        $('input').value = ''; $('input').dispatchEvent(new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true })); })()"""); settle(0.3)
    check("安卓輸入框：貼上網頁內容只留純文字", val() == "貼<b>上\n下" and not js("$('input').childElementCount"))
    js("$('input').value = ''")
    ws.cdp("Input.imeSetComposition", text="ㄓㄨㄥ", selectionStart=3, selectionEnd=3)
    mid = val()
    type_text("中"); settle(0.3)
    check("安卓輸入框：組字中看得到注音，選字後換成那個字", mid == "ㄓㄨㄥ" and val() == "中" and at() == [1, 1])
    js("$('input').value = '草稿\\n兩行'; Object.keys(S.wins).forEach(closeWin)"); settle()
    check("安卓輸入框：離開這間房，草稿收著", val() == "")
    js(f"openWin('{r1}')"); until(f"chatId === '{r1}'")
    check("安卓輸入框：回來草稿還在", val() == "草稿\n兩行" and at() == [5, 5])
    js("$('input').blur(); $('input').focus()")
    check("安卓輸入框：重新拿到焦點，游標接在原來的位置", at() == [5, 5] and js("getSelection().focusOffset") == 5)
    tap("#send"); until("!$('input').value")
    said = [e for e in call("GET", f"/api/rooms/{r1}/history") if e["type"] == "post"]
    check("安卓輸入框：送出去的文字帶著換行，框清空、焦點還在", said[-1].get("text") == "草稿\n兩行" and val() == ""
          and js("document.activeElement === $('input')"))
    js("$('input').disabled = true")
    check("安卓輸入框：鎖住時不能打字，解開又可以", js("$('input').disabled && !$('input').isContentEditable") and js("$('input').disabled = false, $('input').isContentEditable"))
    check_at_order(True, r1, r2)
    # App 殼（APK）：原生那邊讀出圖片後呼叫 keyboardImage，輸入框照舊是 textarea
    ws.cdp("Emulation.setUserAgentOverride", userAgent=plain)
    ws.cdp("Page.navigate", url=BASE + "/"); wait_load(); sync()
    js(f"openWin('{r1}')"); until(f"chatId === '{r1}'"); tap("#input")
    js("""typeof keyboardImage === 'function' && keyboardImage('image/png', '%s')""" % PIXEL); settle()
    check("App 殼交來的鍵盤圖片變成附件", js("S.attach.length === 1 && S.attach[0].file.type === 'image/png' && S.attach[0].name.endsWith('.png')")
          and js("document.querySelector('#attach img')?.naturalWidth") == 1)
    js("S.attach = []; drawAttach(); $('input').blur(); keyboardImage('image/png', 'iVBORw0KGgo=')"); settle()
    check("App 殼：游標不在訊息欄時不附，說明原因", js("S.attach.length") == 0 and "圖片只能附在" in js("$('toast').textContent"))
    js("$('toast').style.display = 'none'; Object.keys(S.wins).forEach(closeWin)"); settle()


def check_speech(mobile):
    """三個入口都用真實的送達、收尾與紀錄。只模擬這台沒有的成員 transcript。"""
    width = 412 if mobile else 1400
    for label, who in (("私訊", "a2"), ("房間", "a3"), ("常駐頁", "r")):
        prefix = f"即時發言-{width}-{label}"
        room = label == "房間"
        call("POST", "/api/windows", sessions=[who], windows=[who])
        rid = r1 if room else call("POST", "/api/dm", session=who)["room_id"]
        sync()
        js("""S.local = {open:true, window_accounts:{}};
          window.__speech = [{text:"我先確認失敗的測試。"}]; window.__steps=[];
          local = async (method, path) => {
            if (path === "/local/chat") return {state:"open"};
            if (path === "/local/busy") return {running:!!__speech, speech:__speech};
            if (path === "/local/doing") return {found:true,running:true,steps:__steps};
            return {};
          }""")
        if who == "r":
            js("showAppPage()")
            until(f"!!S.wins['{rid}']?.fromPage")
        else:
            js(f"openWin('{rid}')")
        win = f".win[data-win={rid}]"
        log = f"document.querySelector('{win} .log')"
        tools = f"document.querySelector('{win} .dmdo')"
        event = call("POST", f"/api/rooms/{rid}/post", text=("@工人B " if room else "") + "幫我確認這次修改。")
        call("POST", "/api/ack", session=who, room_id=rid, seq=event["seq"])
        sync()
        until(f"{log}?.querySelector('.live')?.textContent.includes('我先確認')", 7)
        check(prefix + "：第一段在提問後、工具預設收合", js(f"""{log}.querySelector('.live')?.textContent.includes('進行中') &&
          {log}.textContent.includes('幫我確認這次') && {log}.textContent.indexOf('幫我確認這次') < {log}.textContent.indexOf('我先確認') &&
          {tools}.hidden"""))
        js("""__steps.push({kind:"tool",name:"Bash",text:"python3 tests/run.py",state:"run"},
          {kind:"text",text:"我先確認失敗的測試。"}, {kind:"think",text:"不可顯示"})""")
        tap(win+" .dotoggle") if mobile else click(*center(win+" .dotoggle"))
        until(f"{tools}.textContent.includes('Bash')")
        js("""__speech.push({text:"已找到原因，正在複查。"})""")
        until(f"{log}.querySelectorAll('.live').length === 2", 7)
        check(prefix + "：展開只有工具、兩段都看得到", js(f"""!{tools}.hidden && {tools}.textContent === 'Bash python3 tests/run.py' &&
          !{log}.textContent.includes('Bash') && {log}.querySelectorAll('.live').length === 2 && !{log}.textContent.includes('不可顯示')"""))
        shot(prefix+"-回答中")
        final = "檢查完成，測試已通過。"
        parts = js("__speech")
        js("window.__speech = null")
        if room:
            call("POST", f"/api/rooms/{rid}/post", text=final, **{"as":who})
        call("POST", "/api/dm/answer", session=who, text=final, parts=parts+[{"text":final}])
        sync()
        once = f"""(() => {{const l={log}, t=l?.textContent || '';
          return !!l && !l.querySelector('.live') && {tools}.hidden && !t.includes('進行中') &&
          ['我先確認','已找到原因','檢查完成'].every(x=>t.split(x).length===2) &&
          t.indexOf('我先確認') < t.indexOf('已找到原因') && t.indexOf('已找到原因') < t.indexOf('檢查完成') &&
          t.split('過程紀錄').length === 3; }})()"""
        until(once, 6)
        check(prefix + "：收尾後都只出現一次", js(once))
        ws.cdp("Page.reload"); wait_load()
        js(f"openWin('{rid}')")
        until(once)
        check(prefix + "：重整後兩段與正式回答都還在", js(once))
        shot(prefix+"-重整")
        js(f"closeWin('{rid}')")
        call("POST", "/api/windows", sessions=[], windows=[])


def check_background(mobile):
    """私訊裡的背景：單獨一則一行、連續幾則合成一組，點開看全文；新的進來、往上補舊的都併得起來，不亮未讀。"""
    label, who = ("手機" if mobile else "電腦"), "a2"
    press = (lambda s: (tap(s), settle())) if mobile else (lambda s: (click(*center(s)), settle()))
    call("POST", "/api/windows", sessions=[who], windows=[who])
    room = call("POST", "/api/dm", session=who)["room_id"]
    win = f".win[data-win={room}]"
    log = f"document.querySelector('{win} .log')"
    shown = lambda sel: js(f"[...document.querySelectorAll('{win} {sel}')].filter(n => n.offsetHeight).length")
    text = lambda sel: js(f"document.querySelector('{win} {sel}')?.textContent")
    turns = iter(range(1000))

    def ask(question, answer):
        seq = call("POST", f"/api/rooms/{room}/post", text=question)["seq"]
        call("POST", "/api/ack", session=who, room_id=room, seq=seq)
        call("POST", "/api/dm/answer", session=who, text=answer, turn=f"t{next(turns)}")

    def work(words, by="a1"):
        if by:
            seq = call("POST", f"/api/rooms/{r1}/post", text="@工人A 看一下", **{"as": by})["seq"]
            call("POST", "/api/ack", session=who, room_id=r1, seq=seq)
        call("POST", "/api/dm/answer", session=who, text=words, turn=f"t{next(turns)}")

    long = "**測試跑完了**，三個檔都改好，等主持看過就可以合併，這一句故意寫得比四十個字還要長一點才看得到截短。\n\n- 第一點\n- 第二點"
    ask("現在做到哪？", "做到第二步。")
    call("POST", "/api/dm/viewing", session=who, client="x", on=False, seen=99)
    work(long); sync()
    check(f"{label}：背景不亮未讀", not js(f"dmUnread(agentBy('{who}'))"))
    js(f"openWin('{room}')"); until(f"!!{log}?.querySelector('.bg')")
    line = text(".bgline") or ""
    check(f"{label}：單獨一則是一行，有時間、原因、前 40 字", shown(".bgline") == 1 and not shown(".bghead") and not shown(".bg .body")
          and line.startswith("▸ 背景・") and f"・主持甲 在 {r1} 發言・測試跑完了，三個檔都改好" in line and line.endswith("…") and "第一點" not in line)
    check(f"{label}：一行不折、不撐寬", js(f"(() => {{ const n = document.querySelector('{win} .bgline'), l = {log}; return n.offsetHeight < 45 && l.scrollWidth <= l.clientWidth; }})()"))
    shot(f"背景-{label}-單則收合")
    press(f"{win} .bgline")
    check(f"{label}：點開看得到全文和排版", shown(".bg .body") == 1 and shown(".bg .body li") == 2 and "第一點" in text(".bg .body"))
    shot(f"背景-{label}-單則展開")
    press(f"{win} .bgline")
    check(f"{label}：再點一次收起來", not shown(".bg .body"))
    work("第二件也看過了，沒有要改的。"); work("排程跑完，結果正常。", by=None); sync()
    until(f"!!{log}.querySelector('.bgrun[data-n=\"3\"]')")
    check(f"{label}：連續三則合成一組，只剩一行", shown(".bghead") == 1 and not shown(".bgline") and (text(".bghead") or "").startswith("▸ 背景 3 則・"))
    ask("好，還有嗎？", "沒有了，都做完了。"); sync()
    until(f"{log}.textContent.includes('都做完了')")
    shot(f"背景-{label}-多則合組")
    press(f"{win} .bghead")
    lines = js(f"[...document.querySelectorAll('{win} .bgline')].map(n => n.textContent)")
    check(f"{label}：點開那一組，一則一行；沒有原因的只寫背景", shown(".bgline") == 3 and not shown(".bg .body") and lines[2].count("・") == 2 and lines[2].endswith("排程跑完，結果正常。"))
    press(f"{win} .bg:nth-of-type(1) .bgline"); shot(f"背景-{label}-多則展開")
    work("之後的新一輪。"); sync(); until(f"{log}.querySelectorAll('.bgrun').length === 2")
    check(f"{label}：中間隔著對話就是另一組，前面那組照樣開著", js(f"[...{log}.querySelectorAll('.bgrun')].map(n => n.dataset.n + n.classList.contains('open')).join()") == "3true,1false")
    check(f"{label}：回答使用者的那幾則照舊不收合", js(f"[...{log}.querySelectorAll('.msg:not(.bg)')].filter(n => n.offsetHeight).length") == 4)
    js(f"jumpMessage('{room}', {log}.querySelector('.bgrun:last-child .bg').dataset.seq, new Date().toISOString())"); until(f"!!{log}.querySelector('.bgrun:last-child .bg.open')")
    check(f"{label}：訊息連結跳到收合的那則會打開它", js(f"!!{log}.querySelector('.bgrun:last-child .bg.open .body')?.offsetHeight"))
    js(f"closeWin('{room}')")
    for n in range(170):
        work(f"第 {n} 輪", by=None)
    sync(); js(f"openWin('{room}')"); until(f"{log}?.textContent.includes('現在做到哪')", 10)
    check(f"{label}：最新一頁全是背景時自動往上補，前後頁併成一組", js(f"[...{log}.querySelectorAll('.bgrun')].map(n => n.dataset.n).join()") == "3,171" and "現在做到哪" in js(f"{log}.textContent"))
    js(f"closeWin('{room}')"); call("POST", "/api/windows", sessions=[], windows=[]); sync()


def check_doing(mobile):
    """「正在回答…」點開看它這一輪在做什麼：預設收著、一步一行、有高度上限、跟著最新的捲、收得回去、這一輪結束自動收。"""
    device = "手機" if mobile else "電腦"
    who = "a3" if mobile else "a2"
    press = (lambda s: tap(s)) if mobile else (lambda s: (click(*center(s)), settle()))
    toggle, box = ".win[data-win^=D] .dotoggle", ".win[data-win^=D] .dmdo"
    text = lambda: js(f"document.querySelector('{box}').textContent")
    shown = lambda: js(f"!!document.querySelector('{box}')?.offsetHeight")
    js("""(() => { window.__realLocal = local; window.__hadLocal = S.local; window.__asked = 0;
        S.local = { open: true, window_accounts: {} };
        const long = 'cd /home/user/project && ' + 'python3 -m pytest -q tests/test_something.py && '.repeat(8);
        window.__doing = { found: true, running: true, skipped: 0, partial: false, steps: [
          { kind: 'think', name: '', text: '先看失敗的測試在哪', state: 'done' }, { kind: 'text', name: '', text: '我先跑一次測試。', state: 'done' },
          { kind: 'tool', name: 'Read', text: 'tests.py', state: 'done' }, { kind: 'tool', name: 'Grep', text: 'test_', state: 'done' },
          { kind: 'tool', name: 'Bash', text: long.slice(0, 200) + '…', full: long + '\\n第二行到底', since: 1, state: 'done' }, { kind: 'tool', name: 'Read', text: '/home/user/<b>x</b>.py', state: 'bad' },
          { kind: 'tool', name: 'Edit', text: 'rooms/core.py', state: 'run' }] };
        local = async (method, path, data) => { if (window.__helperOff) throw new Error('Failed to fetch');      // 沒開：每條路徑都連不上，30 秒一次的重問也一樣
          if (path === '/local/doing') { __asked++; if (window.__doingFail) throw new Error(__doingFail); return data?.have && data.have === __doing.rev ? (window.__same = true, { same: true }) : __doing; }
          return path === '/local/chat' ? { state: 'open' } : {}; }; })()""")
    call("POST", "/api/windows", sessions=[who], windows=[who])
    room = call("POST", "/api/dm", session=who)["room_id"]; sync()
    js(f"openWin('{room}')"); settle()

    def ask(words):
        call("POST", f"/api/rooms/{room}/post", text=words)
        call("POST", "/api/ack", session=who, room_id=room, seq=call("GET", f"/api/rooms/{room}/history")[-1]["seq"]); sync()

    ask("幫我修測試")
    check(f"{device}：預設收著，沒點開不去讀紀錄", js(f"document.querySelector('{toggle}').textContent") == "▸ 正在回答…" and not shown() and js("__asked") == 0)
    press(toggle); until(f"document.querySelectorAll('{box} > div').length === 5")
    check(f"{device}：點開看到它這一輪的步驟", all(t in text() for t in ("Read tests.py", "Grep test_", "Bash cd /home/user/project", "Edit rooms/core.py"))
          and "先看失敗" not in text() and "我先跑" not in text()
          and js(f"document.querySelector('{toggle}').getAttribute('aria-expanded')") == "true")
    check(f"{device}：一步一行，長的截斷、不撐寬", js(f"""(() => {{ const b = document.querySelector('{box}'), h = [...b.children].map(n => n.offsetHeight);
        return new Set(h).size === 1 && h[0] < 36 && b.scrollWidth <= b.clientWidth && b.children[2].scrollWidth > b.children[2].clientWidth; }})()"""))
    long_row = f"{box} > div:nth-child(3)"
    tail = lambda: js(f"""(() => {{ const n = document.querySelector('{long_row}'), t = n.lastChild, r = document.createRange();
        r.setStart(t, t.length - 5); r.setEnd(t, t.length); const a = r.getBoundingClientRect(), b = document.querySelector('{box}').getBoundingClientRect();
        return [r.toString(), a.left >= b.left && a.right <= b.right && a.top >= b.top && a.bottom <= b.bottom]; }})()""")
    x, y = center(long_row)
    for _ in range(12):
        if tail()[1]:
            break
        if mobile:
            gesture((360, y, -320, 0))
        else:
            ws.cdp("Input.dispatchMouseEvent", type="mouseWheel", x=x, y=y, deltaX=400, deltaY=0)
        time.sleep(.25)
    check(f"{device}：長指令左右滑看得到最後面的字，別行不跟著動", tail() == ["第二行到底", True] and js(f"document.querySelector('{box}').scrollLeft + document.querySelector('{box} > div').scrollLeft") == 0)
    shot(f"在做什麼-{device}-滑到底")
    slid = js(f"document.querySelector('{long_row}').scrollLeft")
    js("__doing = { ...__doing, steps: [...__doing.steps, { kind: 'tool', name: 'Read', text: '滑到一半進來的新步驟', state: 'done' }] }")
    until(f"document.querySelector('{box}').textContent.includes('滑到一半進來的新步驟')", 6)
    check(f"{device}：新的一步進來，滑到一半的那行留在原地", slid > 0 and js(f"document.querySelector('{long_row}').scrollLeft") == slid)
    js("__doing.steps.pop()"); until(f"document.querySelectorAll('{box} > div').length === 5", 6)
    high = js(f"document.querySelector('{box}').offsetHeight")
    press(long_row)
    whole = js(f"""(() => {{ const b = document.querySelector('{box}'), n = document.querySelector('{long_row}'), one = b.children[0].offsetHeight;
        return [n.offsetHeight > one * 3, n.scrollWidth <= n.clientWidth, getComputedStyle(n).whiteSpace, n.getAttribute('aria-expanded'), b.offsetHeight / innerHeight, b.children[0].offsetHeight === b.children[1].offsetHeight]; }})()""")
    check(f"{device}：點一下展開成多行全文，換行照原樣，清單還是有高度上限", whole[:4] == [True, True, "pre-wrap", "true"] and whole[4] <= .33 and whole[5])
    js(f"(() => {{ const b = document.querySelector('{box}'), n = document.querySelector('{long_row}'); b.scrollTop += n.getBoundingClientRect().bottom - b.getBoundingClientRect().bottom + 8; }})()"); settle()
    check(f"{device}：展開後上下捲看得到最後面的字", tail() == ["第二行到底", True])
    shot(f"在做什麼-{device}-展開")
    js("__doing = { ...__doing, steps: __doing.steps.map((s, i) => i === 6 ? { ...s, state: 'done' } : s) }"); until(f"!document.querySelector('{box} .run')", 6)
    if mobile:
        js(f"(() => {{ const t = document.querySelector('{long_row}').lastChild, r = document.createRange(); r.setStart(t, 5); r.setEnd(t, 12); const s = getSelection(); s.removeAllRanges(); s.addRange(r); }})()"); settle()
        css = lambda sel: js(f"getComputedStyle(document.querySelector('{sel}')).userSelect")
        check("手機：選展開那步的字，別步和對話都選不到", css(long_row) == "text" and css(f"{box} > div") == "none" and css(".win[data-win^=D] .log .body") == "none")
        js("getSelection().removeAllRanges()"); settle()
    check(f"{device}：更新時展開的那步還是展開的", js(f"document.querySelector('{long_row}').classList.contains('open')"))
    js(f"document.querySelector('{box}').scrollTop = 0; document.querySelector('{long_row}').scrollIntoView({{ block: 'nearest' }})"); settle()
    js(f"document.querySelector('{box}').scrollTop = 0"); settle()
    press(f"{box} > div:nth-child(1)"); press(f"{box} > div:nth-child(1)")
    js(f"document.querySelector('{long_row}').click()")
    check(f"{device}：再點收回一行", js(f"new Set([...document.querySelectorAll('{box} > div')].map(n => n.offsetHeight)).size") == 1 and js(f"document.querySelector('{box}').offsetHeight") == high)
    js("__doing = { ...__doing, steps: __doing.steps.map((s, i) => i === 6 ? { ...s, state: 'run' } : s) }"); until(f"!!document.querySelector('{box} .run')", 6)
    check(f"{device}：內容只當文字，跑到一半和出錯看得出來", "<b>x</b>" in text() and js(f"!!document.querySelector('{box} .run') && !!document.querySelector('{box} .bad')"))
    shot(f"在做什麼-{device}-點開")
    js("""__doing = { ...__doing, skipped: 7, steps: Array.from({ length: 60 }, (_, i) => ({ kind: 'tool', name: 'Bash', text: '第 ' + i + ' 步', state: 'done' })) }""")
    until(f"document.querySelector('{box}').textContent.includes('第 59 步')", 6)
    limits = js(f"""(() => {{ const b = document.querySelector('{box}'), w = b.closest('.win').getBoundingClientRect(), log = b.closest('.win').querySelector('.log');
        return [b.offsetHeight / innerHeight, b.scrollHeight > b.clientHeight, b.scrollHeight - b.scrollTop - b.clientHeight, log.offsetHeight]; }})()""")
    check(f"{device}：步驟多時有高度上限、自己捲、停在最新一步，對話還看得到", limits[0] <= .33 and limits[1] and limits[2] < 3 and limits[3] > 80 and "前面還有 7 步" in text())
    shot(f"在做什麼-{device}-很多步")
    js(f"document.querySelector('{box}').scrollTop = 40; __doing.steps.push({{ kind: 'tool', name: 'Bash', text: '新的一步', state: 'run' }})")
    until(f"document.querySelector('{box}').textContent.includes('新的一步')", 6)
    check(f"{device}：往上捲著看時，新的一步進來不搶位置", js(f"document.querySelector('{box}').scrollTop") == 40)
    js("__doing.rev = '1-2'"); until("window.__same === true", 6)
    check(f"{device}：紀錄沒變就不重傳，清單照舊", js("window.__same === true") and "新的一步" in text())
    press(toggle)
    asked = js("__asked"); time.sleep(2.6)
    check(f"{device}：收得回去，收起來就不再讀", not shown() and js("__asked") == asked and js(f"document.querySelector('{toggle}').textContent") == "▸ 正在回答…")
    press(toggle); until(f"document.querySelectorAll('{box} > div').length > 5")
    call("POST", "/api/dm/answer", session=who, text="修好了，測試都過。"); sync()
    check(f"{device}：這一輪結束自動收起，只留最後的回答", not shown() and not js(f"!!document.querySelector('{toggle}')")
          and "修好了，測試都過。" in js("document.querySelector('.win[data-win^=D] .log').textContent") and "第 59 步" not in js("document.querySelector('.win[data-win^=D]').textContent"))
    ask("再一件")
    check(f"{device}：下一輪從收著開始", not shown() and js(f"document.querySelector('{toggle}').textContent") == "▸ 正在回答…")
    js("__doingFail = 'not found'"); press(toggle); until(f"document.querySelector('{box}').textContent.includes('舊版')")
    check(f"{device}：小幫手是舊版時說得出原因", "重啟" in text())
    js("S.local = null; __helperOff = true"); until(f"document.querySelector('{box}').textContent.includes('要開著')", 6)
    check(f"{device}：小幫手沒開時說得出原因", "本機小幫手要開著" in text())
    call("POST", "/api/dm/answer", session=who, text="好了")
    js(f"closeWin('{room}'); local = __realLocal; S.local = __hadLocal; delete window.__doingFail; delete window.__helperOff"); call("POST", "/api/windows", sessions=[], windows=[]); sync()


def check_busy(mobile):
    """對方在忙別的（使用者在它視窗講話、房間叫醒）：私訊框底下寫「正在做…」，點開是同一份步驟，做完自動收起；
    使用者打在視窗裡的那句也看得到，標「電腦視窗」。"""
    device, who = ("手機", "a3") if mobile else ("電腦", "a2")
    press = tap if mobile else (lambda s: (click(*center(s)), settle()))
    toggle, steps = ".win[data-win^=D] .dotoggle", ".win[data-win^=D] .dmdo"
    shown = lambda: js(f"!!document.querySelector('{steps}')?.offsetHeight")
    call("POST", "/api/windows", sessions=[who], windows=[who]); sync()
    room, done = dm_open(who, mobile)
    js("""(() => { const old = local; window.__busy = false;
        local = async (method, path, data) => { if (path !== '/local/busy') return old(method, path, data);
          if (__busy === 'old') throw new Error('not found'); return { running: __busy }; }; })()""")
    until("!document.querySelector('.win[data-win^=D] .dmbar').textContent", 6)
    check(f"{device}：對方閒著時私訊框底下沒有狀態", not dm_bar())
    js("__busy = true"); until(f"!!document.querySelector('{toggle}')", 6)
    check(f"{device}：對方在忙別的，私訊框底下寫正在做…，預設收著", dm_bar() == "▸ 正在做…" and not shown())
    if visible(toggle):
        press(toggle); until(f"document.querySelector('{steps}').textContent.includes('還在跑的那一步')")
        check(f"{device}：點開看得到它在做什麼", shown())
        shot(f"正在做-{device}-點開")
        press(toggle)
        check(f"{device}：收得回去", not shown() and dm_bar() == "▸ 正在做…")
        press(toggle); until(f"!!document.querySelector('{steps}').offsetHeight")
    try:
        call("POST", "/api/dm/typed", session=who, text="在視窗裡打的這句")
    except urllib.error.HTTPError:
        pass                                      # 舊版核心沒有這個入口：下一項會失敗
    sync()
    check(f"{device}：在視窗裡講的話也出現，標電腦視窗", js("""[...document.querySelectorAll('.win[data-win^=D] .msg.mine')]
        .some(m => m.textContent.includes('在視窗裡打的這句') && m.querySelector('.sentFrom')?.textContent.includes('電腦視窗'))"""))
    check(f"{device}：視窗裡那句不當成還沒收到", dm_bar() == "▾ 正在做…")
    call("POST", f"/api/rooms/{room}/post", text="手機又問一句"); sync()
    check(f"{device}：它在忙時傳的那則，看得出還沒收到", "正在做…" in dm_bar() and "新的那則等它收到" in dm_bar())
    call("POST", "/api/ack", session=who, room_id=room, seq=call("GET", f"/api/rooms/{room}/history")[-1]["seq"]); sync()
    check(f"{device}：收到了就寫正在回答", "正在回答" in dm_bar())
    call("POST", "/api/dm/answer", session=who, text="兩句一起答"); sync()
    js("__busy = false"); until("!document.querySelector('.win[data-win^=D] .dmbar').textContent", 6)
    check(f"{device}：這一輪做完就收起來", not dm_bar() and not shown())
    js("__busy = true"); until(f"!!document.querySelector('{toggle}')", 6)
    js("__busy = 'old'"); until("!document.querySelector('.win[data-win^=D] .dmbar').textContent", 6)
    check(f"{device}：小幫手是舊版、問不到時不亂寫", not dm_bar())
    done()


COPY_RAW = "整則複製 **粗體** 和 `程式`\n1. 第一項\n   - 子項 $x `y`!"


def check_copy_msg(room, dm_with):
    """手機：點一下複製整則原文（房間、私訊、自己的都算）；選字只留在一則裡，換另一則、別處重畫都不會弄丟。電腦沒有這顆鈕。"""
    log = ".win.activeChat .log"
    ws.cdp("Emulation.setDeviceMetricsOverride", width=412, height=860, deviceScaleFactor=1, mobile=True)
    ws.cdp("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
    ws.cdp("Page.navigate", url=BASE + "/"); wait_load()
    js("while (document.querySelector('.layer')) closeTop()"); settle()
    dm = call("POST", "/api/dm", session=dm_with)["room_id"]
    call("POST", f"/api/rooms/{dm}/post", text="私訊 " + COPY_RAW)
    call("POST", "/api/ack", session=dm_with, room_id=dm, seq=call("GET", f"/api/rooms/{dm}/history")[-1]["seq"])
    call("POST", "/api/dm/answer", session=dm_with, text="它說 " + COPY_RAW)
    call("POST", f"/api/rooms/{room}/post", text="房間 " + COPY_RAW, **{"as": "nb"})
    call("POST", f"/api/rooms/{room}/post", text="@點名甲 @點名丙丁戊己 房間最後一則", **{"as": "nb"}); sync()
    for where, rid, words in (("私訊", dm, ("私訊 ", "它說 ")), ("房間", room, ("房間 ",))):
        js(f"openWin('{rid}')"); until(f"document.querySelectorAll('{log} .msg .body.md').length > 1")
        for word in words:
            js(f"""(() => {{ document.querySelector('[data-row=copy]')?.removeAttribute('data-row');
                const m = [...document.querySelectorAll('{log} .msg')].findLast(m => m.querySelector('.body').dataset.raw === {json.dumps(word + COPY_RAW)});
                m.dataset.row = 'copy'; m.scrollIntoView({{ block: 'center' }}); }})()"""); settle()
            btn = "[data-row=copy] .copymsg"
            if js(f"!!document.querySelector('{btn}')"):
                tap(btn)
            js("(() => { const t = document.createElement('textarea'); t.id = 'pastehere'; document.body.append(t); t.focus(); })()")     # 私訊的輸入框可能鎖著
            ws.cdp("Input.dispatchKeyEvent", type="keyDown", key="v", code="KeyV", windowsVirtualKeyCode=86, commands=["paste"])
            ws.cdp("Input.dispatchKeyEvent", type="keyUp", key="v", code="KeyV", windowsVirtualKeyCode=86); settle(0.5)
            got = js("(() => { const t = $('pastehere'), v = t.value; t.remove(); return v; })()")
            check(f"手機：{where}「{word.strip()}」那則點一下，剪貼簿是整則原文，沒有名字和時間", got == word + COPY_RAW)
        if where == "私訊":
            shot("複製鈕-私訊")
        check(f"手機：{where}的複製鈕手指點得到（44px 高），不蓋到名字", js(f"""(() => {{
            const seen = [...document.querySelectorAll('{log} .copymsg')].filter(b => {{ const r = b.getBoundingClientRect(), l = document.querySelector('{log}').getBoundingClientRect();
                return r.top - 16 > l.top && r.bottom + 16 < l.bottom; }});
            const mid = r => [r.left + r.width / 2, r.top + r.height / 2];
            return seen.length > 0 && seen.every(b => {{ const [x, y] = mid(b.getBoundingClientRect());
                const hit = d => document.elementFromPoint(x, y + d);          // 標題列換行時，最外圈可以讓給上一行的名字
                return [-14, 0, 14].every(d => b.contains(hit(d))) && [-21, 21].every(d => b.contains(hit(d)) || hit(d).matches('.mname'))
                    && [...b.parentElement.querySelectorAll('.mname')].every(n => {{ const [a, c] = mid(n.getClientRects()[0]); return document.elementFromPoint(a, c) === n; }}); }}); }})()"""))
        got = js(f"""(async () => {{
            const all = [...document.querySelectorAll('{log} .msg .body.md')], a = all.at(-2), b = all.at(-1), sel = getSelection();
            const text = n => document.createTreeWalker(n, 4).nextNode(), wait = () => new Promise(r => setTimeout(r, 120));
            sel.setBaseAndExtent(text(a), 1, text(a), 3); await wait();
            sel.extend(text(b), 2); await wait(); const down = String(sel);
            sel.setBaseAndExtent(text(b), 2, text(b), 1); await wait();
            sel.extend(text(a), 1); await wait(); const up = String(sel);
            const inside = (n, s) => s.length > 0 && n.textContent.replace(/\\s/g, '').includes(s.replace(/\\s/g, ''));
            sel.setBaseAndExtent(text(b), 0, text(b), 2); await wait();
            return [inside(a, down), inside(b, up), String(sel) === text(b).data.slice(0, 2), down, up]; }})()""")
        check(f"手機：{where}選字往下拉到別則、往上拉到別則，都只有原本那一則的字", got[0] and got[1])
        check(f"手機：{where}選字之後可以改選另一則", got[2])
        # 太短的上下滑：瀏覽器會當成點一下、清掉選取
        def swipe(dy):
            js(f"""(() => {{ const t = document.createTreeWalker([...document.querySelectorAll('{log} .msg .body.md')].at(-1), 4).nextNode();
                getSelection().setBaseAndExtent(t, 0, t, 2); }})()"""); settle(0.3)
            x, y = js(f"(() => {{ const r = document.querySelector('{log}').getBoundingClientRect(); return [r.right - 8, r.top + r.height / 2]; }})()")
            ws.cdp("Input.dispatchTouchEvent", type="touchStart", touchPoints=[dict(x=x, y=y)]); time.sleep(0.03)
            if dy:
                ws.cdp("Input.dispatchTouchEvent", type="touchMove", touchPoints=[dict(x=x, y=y + dy)]); time.sleep(0.03)
            ws.cdp("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[]); settle(0.5)
            return js("String(getSelection())")
        kept = [swipe(6), swipe(-6), swipe(0)]
        check(f"手機：{where}有字選著時，短短滑一下不會取消選取，點一下才會", kept[0] and kept[1] and not kept[2])
        js("getSelection().removeAllRanges()"); settle()
        js(f"closeWin('{rid}')"); settle()
    check("手機：長按按鈕不會選到上面的字", js("['send', 'clip'].every(i => getComputedStyle($(i)).userSelect === 'none')"))
    ws.cdp("Emulation.setTouchEmulationEnabled", enabled=False)
    ws.cdp("Emulation.setDeviceMetricsOverride", width=1400, height=900, deviceScaleFactor=1, mobile=False); settle()
    js(f"openWin('{room}')"); until("document.querySelectorAll('.win .msg .body.md').length > 1")
    check("電腦：沒有複製鈕，選字照舊可以跨訊息", not visible(".win .copymsg") and js("""(async () => {
        const all = [...document.querySelectorAll('.win .msg .body.md')], text = n => document.createTreeWalker(n, 4).nextNode(), sel = getSelection();
        sel.setBaseAndExtent(text(all.at(-2)), 0, text(all.at(-1)), 3); await new Promise(r => setTimeout(r, 120));
        const s = String(sel); sel.removeAllRanges(); return s.includes(text(all.at(-1)).data.slice(0, 3)) && s.includes(text(all.at(-2)).data.slice(0, 3)); })()"""))
    js(f"closeWin('{room}')"); settle()


def load_apk():
    """412px 手機：在網頁載入前放好安卓 App 的介面。"""
    device(True)
    fake = """window.roomsAndroid = { marker: "app", version: 1 }; window.__calls = [];
        window.Capacitor = { Plugins: { Rooms: new Proxy({}, { get: (_, name) => async args => { __calls.push(name); window.__args = args; } }) } };"""
    ws.cdp("Page.enable")             # 沒開的話，預先放的程式不會執行
    script = ws.cdp("Page.addScriptToEvaluateOnNewDocument", source=fake)["identifier"]
    ws.cdp("Page.reload"); wait_load(); settle()
    ws.cdp("Page.removeScriptToEvaluateOnNewDocument", identifier=script)
    ws.cdp("Page.disable")


def check_apk(room):
    """網頁永遠是核心最新的，App 可能比較舊。"""
    load_apk()
    row = "[...document.querySelectorAll('.layer .line')].some(l => l.textContent.includes('連線與通知'))"
    js("openSettings(); 0"); until(row)
    check("App：設定裡有「連線與通知」", js(row) and not visible("#appCard, [data-install], #pushOn"))
    js(f"closeTop(); openWin('{room}'); 0"); until("!!document.querySelector('.win .msg .body.md')")
    if js("!!document.querySelector('.win .copymsg')"):
        js("[...document.querySelectorAll('.win .msg:has(.copymsg)')].at(-1).id = 'copyrow'; $('copyrow').scrollIntoView(); 0"); settle()
        js("document.querySelector('#copyrow .copymsg').click()"); until("__calls.includes('copy')", 3)
    check("App：訊息的複製鈕走原生的 Rooms.copy，內容是整則原文", js("__calls.includes('copy') && __args.text === document.querySelector('#copyrow .body').dataset.raw"))
    js(f"closeWin('{room}'); openSettings(); 0"); until(row)
    js("closeTop(); APK_SINCE.settings = 2; openSettings(); 0"); settle(0.5)
    check("App 比網頁舊：沒有的功能不顯示入口", js("!!apk && !!document.querySelector('.layer .line')") and not js(row) and not visible("#appCard, [data-install], #pushOn"))
    js("closeTop(); window.__calls.length = 0; APK_SINCE.copy = 2; copyText('x').then(() => { window.__copied = 1; }); 0"); until("window.__copied")
    check("App 比網頁舊：不去叫它沒有的功能", js("!!apk && __calls.length === 0"))
    bar = "$('updatebar').classList.contains('on')"
    check("App：網頁沒變就不提示有新版本", js("!!apk") and not js(bar))
    js("""(() => { const inner = window.fetch, now = Date.now;
        window.fetch = (u, o) => u === "/sw.js" ? Promise.resolve(new Response('const BUILD = "0123456789ab";')) : inner(u, o);
        Date.now = () => now() + 6 * 60e3; document.dispatchEvent(new Event("visibilitychange")); })(); 0""")
    until(bar)
    check("App：核心換了網頁，回到 App 時提示有新版本", js(bar))


def check_name_tap(mobile, room):
    """訊息標題列的名字（發言人、叫醒名單）：點了開成員選單、裡面的「私訊」開對話框；全域職位直接開私訊；
    使用者自己和不存在的成員是純文字；手指的感應範圍夠大，拖曳和長按不開選單。"""
    device = "手機" if mobile else "電腦"
    press = tap if mobile else (lambda s: (click(*center(s)), settle()))
    ws.cdp("Emulation.setDeviceMetricsOverride", width=412 if mobile else 1400, height=860 if mobile else 900, deviceScaleFactor=1, mobile=mobile)
    ws.cdp("Emulation.setTouchEmulationEnabled", enabled=mobile, maxTouchPoints=5 if mobile else 1)
    ws.cdp("Page.navigate", url=BASE + "/"); wait_load()
    js("""(() => { window.__chat = []; S.local = { open: true, window_accounts: {} };
        local = async (method, path, data) => { if (path === '/local/chat') { __chat.push(data.session); return { state: 'opening' }; } return {}; }; })()""")
    # 前面幾段留下「整房下線，要刪嗎」這類一進頁面就跳的詢問：先關掉，不然第一下點在它的遮罩上
    js("while (document.querySelector('.layer')) closeTop()"); settle()
    js(f"openWin('{room}')"); until(f"!!document.querySelector('.win[data-win={room}] .msg .wake')")
    row = f".win[data-win={room}] [data-row=names]"
    js(f"""(() => {{ const m = [...document.querySelectorAll('.win[data-win={room}] .msg')].findLast(m => m.textContent.includes('看一下這份'));
        m.dataset.row = 'names'; m.scrollIntoView({{ block: 'center' }}); }})()"""); settle()
    dm_title = "document.querySelector('.win[data-win^=D] .t')?.textContent || ''"
    has = lambda sel: js(f"!!document.querySelector({json.dumps(sel)})")

    def close_all():
        js("while (document.querySelector('#memberMenu')) closeTop(); Object.keys(S.wins).filter(id => id.startsWith('D')).forEach(closeWin)"); settle()

    for label, sid, sel in (("發言人", "nb", f"{row} .meta b[data-who=nb]"), ("叫醒名單裡的名字", "na", f"{row} .meta .wake [data-who=na]")):
        name = js(f"nameOf('{sid}')")
        if has(sel):
            press(sel)
        check(f"{device}：點{label}開出成員選單", js("document.querySelector('#memberMenu .name')?.textContent || ''").startswith(name + "（"))
        check(f"{device}：{label}的選單有「私訊」鈕、整個在畫面內", has(f"#memberMenu [data-dm={sid}]") and js("""(() => {
            const r = document.querySelector('#memberMenu').getBoundingClientRect();
            return r.left >= 0 && r.top >= 0 && r.right <= innerWidth && r.bottom <= innerHeight; })()"""))
        if label == "發言人":
            shot(f"標題列名字-{device}-選單")
        if has(f"#memberMenu [data-dm={sid}]"):
            press(f"#memberMenu [data-dm={sid}]"); until("!!document.querySelector('.win[data-win^=D]')")
        check(f"{device}：{label}的「私訊」開出對話框", name in js(dm_title) and "跟 " in js(dm_title))
        close_all()
    boss = js("globals().find(g => g.kind === 'maintainer').sid")
    for label, sel in (("叫醒名單", f"{row} .meta .wake [data-who={boss}]"), ("發言人", f".win[data-win={room}] .meta b[data-who={boss}]")):
        js(f"document.querySelector({json.dumps(sel)})?.scrollIntoView({{ block: 'center' }})"); settle()
        if has(sel):
            press(sel); until("!!document.querySelector('.win[data-win^=D]')")
        check(f"{device}：點{label}的全域職位直接開它的私訊", "跟 " in js(dm_title) and js(f"nameOf('{boss}')") in js(dm_title) and not has("#memberMenu"))
        close_all()
    check(f"{device}：使用者自己和不存在的成員是純文字", js("""(() => {
        const e = { type: 'post', seq: 1, at: new Date().toISOString(), text: '內文' };
        const gone = msgEl({ ...e, from: 'gone-a', from_name: '走掉的人', wake: ['gone-b', S.ov.user.id, 'na'] });
        const own = msgEl({ ...e, from: S.ov.user.id, from_name: S.ov.user.name, wake: [] });
        return [...gone.querySelectorAll('[data-who]')].map(n => n.dataset.who).join() === 'na' && !own.querySelector('[data-who]')
            && gone.querySelector('.meta').textContent.includes('走掉的人') && gone.querySelector('.wake').textContent.includes('gone-b'); })()"""))
    if mobile:
        js(f"document.querySelector('{row}').scrollIntoView({{ block: 'center' }})"); settle()
        check("手機：名字上下各偏 12px 仍點得到（感應範圍夠大）", js(f"""(() => {{
            const names = [...document.querySelectorAll('{row} .meta [data-who]')];
            return names.length > 2 && names.every(n => {{ const r = n.getClientRects()[0], x = r.left + r.width / 2, y = r.top + r.height / 2;
                return [-12, 0, 12].every(d => document.elementFromPoint(x, y + d) === n); }}); }})()"""))
        at = center(f"{row} .meta b")
        top = f"document.querySelector('.win[data-win={room}] .log').scrollTop"
        before = js(top)
        gesture((at[0], at[1], 0, 160))
        check("手機：從名字上往下滑是捲動對話、不開選單", js(top) < before - 40 and not has("#memberMenu"))
    js(f"document.querySelector('{row}').scrollIntoView({{ block: 'center' }})"); settle()
    at = center(f"{row} .meta b")
    js("window.__down = 0; addEventListener('pointerdown', () => { window.__down = performance.now(); }, { capture: true, once: true })")
    if mobile:
        ws.cdp("Input.dispatchTouchEvent", type="touchStart", touchPoints=[{"x": at[0], "y": at[1]}])
    else:
        mouse("mousePressed", *at)
    until("window.__down && performance.now() - window.__down > 900")
    if mobile:
        ws.cdp("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
    else:
        mouse("mouseReleased", *at)
    settle()
    check(f"{device}：在名字上長按不開選單", has(f"{row} .meta b[data-who]") and not has("#memberMenu"))
    press(f"{row} .meta b")
    check(f"{device}：長按之後再點一下照樣開選單", has("#memberMenu"))
    close_all()
    js(f"closeWin('{room}')"); settle()


def check_role_dm(mobile):
    """維修、常駐的「私訊主持」鈕：開的是跟它的私訊，不是它的專屬管道；標記掛在職位鈕上。"""
    device = "手機" if mobile else "電腦"
    press = (lambda s: tap(s)) if mobile else (lambda s: (click(*center(s)), settle()))
    has = lambda sel: js(f"!!document.querySelector('{sel}')")
    js("""(() => { window.__chat = []; window.__realLocal = local; window.__hadLocal = S.local;
        S.local = { open: true, window_accounts: {} };
        local = async (method, path, data) => { if (path === '/local/chat') { __chat.push(data.session); return { state: 'opening' }; } return {}; }; })()""")
    if mobile and not js("document.body.classList.contains('mobileMap')"):
        js("$('fit').click()"); settle()
    for who, kind in (("m", "維修"), ("r", "常駐")):
        chip = f'#outside [data-global="{who}"]'
        if not mobile:                             # 第二輪（手機）已經有私訊頻道，這兩條只在還沒私訊過時驗得到
            js("window.__fakeLocal = S.local; S.local = null"); press(chip)
            check(f"{device}：小幫手沒回應、也還沒私訊過，{kind}的「私訊主持」鈕照樣在", js(f"!agentBy('{who}').dm") and has(f"#roombar [data-dm={who}]"))
            press(chip); js("S.local = __fakeLocal")
        press(chip); until(f"!!document.querySelector('#roombar [data-dm={who}]')")
        names = js("[...$('roombar').querySelectorAll('button')].slice(0, 2).map(b => b.textContent)")
        check(f"{device}：{kind}的按鈕列有「房間對話」和「私訊主持」", names == ["房間對話", "私訊" + js("OWNER()")])
        width = js(f"document.querySelector('#roombar [data-dm={who}]').offsetWidth")
        if who == "m":
            shot(f"職位對話-{device}-按鈕列")
        press(f"#roombar [data-dm={who}]"); until("!!document.querySelector('.win[data-win^=D]')"); settle()
        room, desk = js("document.querySelector('.win[data-win^=D]').dataset.win"), js(f"S.ov.rooms.find(r => r.desk === '{who}')?.room_id")
        check(f"{device}：{kind}開的是私訊頻道，不是專屬管道", room.startswith("D") and room != desk and js("__chat") == []
              and "跟 " in js("document.querySelector('.win[data-win^=D] .t').textContent"))
        call("POST", "/api/windows", sessions=[who], windows=[who]); sync()
        call("POST", f"/api/rooms/{room}/post", text="在嗎")
        call("POST", "/api/ack", session=who, room_id=room, seq=call("GET", f"/api/rooms/{room}/history")[-1]["seq"])
        call("POST", "/api/dm/answer", session=who, text="在。"); sync()
        check(f"{device}：{kind}的回答進私訊，不進專屬管道", "在。" in js("document.querySelector('.win[data-win^=D] .log').textContent")
              and not any(e.get("text") == "在。" for e in (call("GET", f"/api/rooms/{desk}/history") if desk else [])))
        until(f"!!document.querySelector('{chip} [data-dm-mark]')")
        check(f"{device}：開著時職位鈕上有私訊標記", has(chip + " [data-dm-mark]") and not has(chip + " [data-dm-unread]"))
        leave_dm_unanswered(f"{device}：{kind}職位鈕", room, who, chip + " [data-dm-mark]")
        call("POST", f"/api/rooms/{room}/post", text="主動講一句", **{"as": who}); sync()
        check(f"{device}：{kind}主動私訊、人不在對話框時職位鈕和「私訊主持」都掛紅點，字和寬度不變", has(chip + " [data-dm-unread]") and not has(chip + " [data-dm-mark]")
              and has(f"#roombar [data-dm={who}] .dmred") and js(f"document.querySelector('#roombar [data-dm={who}]').textContent") == names[1]
              and js(f"document.querySelector('#roombar [data-dm={who}]').offsetWidth") == width)
        if who == "m":
            shot(f"職位對話-{device}-紅點")
        press_dm_busy(mobile, press, f"#roombar [data-dm={who}]", who, kind)
        until(f"!document.querySelector('{chip} [data-dm-unread]')")
        check(f"{device}：重開同一個私訊後紅點消失", js("__chat") == []
              and visible(f'.win[data-win="{room}"]') and not has(chip + " [data-dm-unread]"))
        if who == "m":
            shot(f"職位對話-{device}-重開私訊")
        js(f"closeWin('{room}')"); settle()
        press(chip)
    js("local = __realLocal; S.local = __hadLocal;"); call("POST", "/api/windows", sessions=[], windows=[]); sync()


def check_hold_drag(mobile):
    """拖拉的三件事：從人和職位鈕往下拉不是重新載入；放下的地方沒改變所在房就什麼都不做；職位鈕要長按才拿得起來，沒進房的人直接拖。"""
    device = "手機" if mobile else "電腦"
    call("POST", "/api/register", session="hold-a", name="試拖", kind="claude")
    call("POST", "/api/off", session="hold-a", on=0)
    call("POST", "/api/touch", session="hold-a")
    js("""(() => { window.__real = { api, toast, reloadPage };
        window.__sent = []; window.__said = []; window.__reloads = 0; window.__buzz = 0;
        api = (m, path, body) => { if (m === 'POST') __sent.push(path); return __real.api(m, path, body); };
        toast = text => { __said.push(text); __real.toast(text); };
        reloadPage = () => { __reloads++; };
        Object.defineProperty(navigator, 'vibrate', { configurable: true, value: () => { __buzz++; return true; } }); })()""")
    sync(); js("fitAll()"); settle()
    chip, role = '#loose [data-session="hold-a"]', '#outside [data-global="m"]'
    js(f"document.querySelector('{chip}').scrollIntoView({{inline: 'center', block: 'nearest'}})"); settle()
    room_of = lambda sid: next(a for a in call("GET", "/api/overview")["agents"] if a["session"] == sid)["room_id"]
    moves = lambda: open(os.path.join(data, "moves.jsonl"), encoding="utf-8").read().count("\n")
    left = lambda: [t for t in js("__said") or [] if "離開房間" in t]
    goal = js("rooms()[0].room_id")
    # 地圖上沒有房間、也沒有別的東西的一點
    blank = js("""(() => { const s = $('stage').getBoundingClientRect();
        for (let y = s.top + 30; y < s.bottom - 60; y += 15) for (let x = 25; x < innerWidth - 25; x += 15)
            if (['stage', 'svg', 'world'].includes(document.elementFromPoint(x, y)?.id)) return [x, y]; })()""")

    def carry(start, *stops, hold=HOLD_S, peek=None):
        """手指按住 hold 秒、依序滑過 stops 再放開；電腦用滑鼠。peek 是放開前要讀的 JS。"""
        def at(kind, x, y):
            if mobile:
                ws.cdp("Input.dispatchTouchEvent", type={"down": "touchStart", "move": "touchMove"}[kind], touchPoints=[dict(x=x, y=y)])
            else:
                mouse({"down": "mousePressed", "move": "mouseMoved"}[kind], x, y)
        at("down", *start); time.sleep(hold if mobile else .05)
        x, y = start
        for ex, ey in stops:
            for i in range(1, 9):
                at("move", x + (ex - x) * i / 8, y + (ey - y) * i / 8); time.sleep(.025)
            x, y = ex, ey
        got = js(peek) if peek else None
        if mobile:
            ws.cdp("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
        else:
            mouse("mouseReleased", x, y)
        settle(); sync()
        return got

    n = moves()
    js("__sent.length = __said.length = 0")
    seen = carry(center(chip), blank, hold=.03, peek="[!!$('memberDrag'), $('pullhint').classList.contains('on')]")
    check(device + "：房外的人拖到房外空白處，有拿起來", seen and seen[0])
    check(device + "：房外放房外不送移房、不說離開房間、核心沒有新紀錄",
          "/api/move" not in js("__sent") and not left() and moves() == n and room_of("hold-a") is None)
    if mobile:
        check("手機：從頂部拿起人往下拖，不出現重新載入", seen == [True, False] and js("__reloads") == 0)
        hint = "$('pullhint').classList.contains('on')"
        for name, sel in (("沒進房的人", chip), ("職位鈕", role)):
            x, y = center(sel)
            on = carry((x, y), (x, y + 150), hold=.03, peek=hint)
            check(f"手機：從{name}直接往下滑，不出現也不執行重新載入", on is False and js("__reloads") == 0)
        js("window.__reloads = 0")
        x, y = center("#outside .loose-label")
        on = carry((x, y), (x, y + 150), hold=.03, peek=hint)
        check("手機：從頂列空白處往下拉照常重新載入", on is True and js("__reloads") == 1)

        # 職位鈕：先放進一間房，看它什麼情形下會被帶走
        home = room_of("m")
        call("POST", "/api/move", session="m", room_id=goal); sync()
        still = lambda: room_of("m") == goal
        mode = js("S.mode"); n = moves()
        ghost = "!!$('memberDrag')"
        at = center(role)
        got = carry(at, blank, hold=.03, peek=ghost)
        check("手機：手指滑過職位鈕，不會拿起來也不會出房", got is False and still())
        got = carry(at, blank, hold=.35, peek=ghost)
        check("手機：短暫按住職位鈕再滑走，不會拿起來也不會出房", got is False and still())
        got = carry(at, (at[0] + 5, at[1] + 5), peek="document.querySelector('#memberDrag.held')?.textContent || ''")
        check("手機：長按職位鈕馬上看得到拿起來的樣子（還沒移動）", bool(got))
        check("手機：長按後手指微抖、原地放開，不會出房也不切模式", still() and js("S.mode") == mode)
        carry(at, (at[0] + 90, at[1] + 6))
        check("手機：拿起職位鈕放回頂列就取消", still() and moves() == n)
        ws.cdp("Input.dispatchTouchEvent", type="touchStart", touchPoints=[dict(x=at[0], y=at[1])]); time.sleep(HOLD_S)
        shot("手機 長按職位鈕拿起來")
        ws.cdp("Input.dispatchTouchEvent", type="touchCancel", touchPoints=[]); settle()
        check("手機：系統取消手勢時放下，不留東西", not js(ghost) and still())
        check("手機：震動預設關閉", js("__buzz") == 0)
        tap("#mobileSettings")
        check("手機：這裡不是安卓 App，沒有「這支手機」的剪貼簿開關", not js("!!document.querySelector('[data-clipphone]')"))
        check("手機：設定有震動開關，預設關", js("document.querySelector('[data-buzz=off]')?.getAttribute('aria-pressed')") == "true")
        shot("手機 設定的震動開關")
        tap("[data-buzz=on]"); tap(".mobilePanel h3 button"); js("window.__buzz = 0")
        carry(at, blank)
        check("手機：長按過門檻拖到空白處才出房", room_of("m") is None and moves() == n + 1)
        check("手機：開了震動，拿起來震一次", js("__buzz") == 1)
        js("store.set('holdBuzz', false)")
        call("POST", "/api/move", session="m", room_id=home or ""); sync()
        # 拿起來之後先橫著拖：瀏覽器不能把它當成那一排的左右捲動
        roof = f'#svg [data-room="{goal}"] [data-roof]'
        call("POST", "/api/move", session="m", room_id=""); sync()
        x, y = center(role)
        carry((x, y), (x + (60 if x < 200 else -60), y), center(roof))
        check("手機：拿起職位鈕先橫著拖再進房，進得去", room_of("m") == goal)
        call("POST", "/api/move", session="m", room_id=home or ""); sync()
        js(f"document.querySelector('{chip}').scrollIntoView({{inline: 'center', block: 'nearest'}})"); settle()
        x, y = center(chip)
        carry((x, y), (x, center(roof)[1]), center(roof), hold=.03)        # 真的先往下：一開始就偏橫的，是在捲那一排
        check("手機：沒進房的人不用長按，直接往下拖就進房", room_of("hold-a") == goal)
        # 拉起來的多指手勢仍是縮放：第二指落下就不算長按
        a, b = center(role), blank
        ws.cdp("Input.dispatchTouchEvent", type="touchStart", touchPoints=[dict(id=0, x=a[0], y=a[1])]); time.sleep(.1)
        ws.cdp("Input.dispatchTouchEvent", type="touchStart", touchPoints=[dict(id=0, x=a[0], y=a[1]), dict(id=1, x=b[0], y=b[1])]); time.sleep(HOLD_S)
        got = js(ghost)
        ws.cdp("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[]); settle()
        check("手機：按著時第二指落下，不會拿起來", got is False)
    else:
        carry(center(chip), center(f'#svg [data-room="{goal}"] [data-roof]'))
        check("電腦：房外的人照樣拖得進房", room_of("hold-a") == goal)
        n = moves(); js("__sent.length = __said.length = 0")
        dot = f'#svg [data-room="{goal}"] .dot[data-session="hold-a"] circle:last-of-type'
        x, y = center(dot)
        carry((x, y), (x + 14, y + 4))
        check("電腦：在同一間房裡放下不送移房也不提示", moves() == n and "/api/move" not in js("__sent") and not js("__said"))
        carry(center(dot), blank)
        check("電腦：房裡的人拖到空白處照樣出房", room_of("hold-a") is None and moves() == n + 1 and left())
        click(*center("#deskSettings")); settle()
        check("電腦：設定有震動開關，預設關", js("document.querySelector('[data-buzz=off]')?.getAttribute('aria-pressed')") == "true")
        shot("電腦 設定的震動開關")
        click(*center(".mobilePanel h3 button")); settle()
    js("""api = __real.api; toast = __real.toast; reloadPage = __real.reloadPage; delete navigator.vibrate; S.mode = null; render()""")
    call("POST", "/api/move", session="hold-a", room_id="")
    call("POST", "/api/off", session="hold-a", on=1)
    call("POST", "/api/shelve", session="hold-a", shelved=1); sync()


def check_member_floors(device, press, desk):
    device += "專屬管道" if desk else "一般房"
    selector = '#deskFloat [data-desk-room]' if desk else f'#svg [data-room="{r1}"]'
    # 只換頁面上的假名單，不讓大量新對話影響後面的檢查。
    fixture = """(count => {
      const {ov, selector, badges} = window.floorTest;
      const {room, deskRoom} = document.querySelector(selector).dataset;
      const r = ov.rooms.find(r => r.room_id === (room || deskRoom));
      const names = ['介面設計','專案排程','行動版面','資料整理','測試驗收','地圖定位','圖示設計','資料匯入測試超長名字','WWWWWW','編輯工作'];
      const members = Array.from({length:count}, (_, i) => ({session:'test'+i, name:names[i] || '成員'+(i+1), kind:i%3?'codex':'claude', online:!(i%2)}));
      const people = [{session:r.owner, name:'專案主持', kind:'claude', online:true}, ...members,
        ...[1,2,3].map(i => ({session:'off'+i,name:'備援'+i,off:true}))];
      // 滿層再加上左右角標，檢查名字、私訊泡泡和建議數字的空間。
      const marked = count === 5 || count === 10;
      const agents = marked ? ov.agents.concat(members.map(m => ({...m, room_id:r.room_id, dm:{open:true}}))) : ov.agents;
      S.badges = marked ? Object.fromEntries(members.map(m => [m.session, 12])) : badges;
      S.ov = {...ov, agents, rooms:ov.rooms.map(a => a === r ? {...a, members:people} : a)};
      render();
    })"""
    geometry = """(() => {
      const g = document.querySelector(window.floorTest.selector), floor = g.querySelector('polygon');
      const edges = [...g.querySelectorAll("polygon")].flatMap(p => [...p.points].map((a, i) => [a, p.points[(i+1)%p.points.length]]));
      // 投影至水平、垂直與線段法向量，看矩形與線段是否至少隔開 2px（原尺寸）。
      const gap = (b, [p, q]) => {
        const dx = q.x-p.x, dy = q.y-p.y, len = Math.hypot(dx, dy);
        const side = pt => ((pt.x-p.x)*dy - (pt.y-p.y)*dx)/len;
        const d = side({x:b.x+b.width/2, y:b.y+b.height/2});
        return Math.max(b.x-Math.max(p.x,q.x), Math.min(p.x,q.x)-b.x-b.width,
          b.y-Math.max(p.y,q.y), Math.min(p.y,q.y)-b.y-b.height,
          Math.abs(d)-(Math.abs(dy)*b.width+Math.abs(dx)*b.height)/(2*len));
      };
      // 圓用球心到線段的最短距離扣掉半徑。外接矩形的角會比球面更靠近斜線。
      const circleGap = (b, [p, q]) => {
        const x = b.x+b.width/2-p.x, y = b.y+b.height/2-p.y, dx = q.x-p.x, dy = q.y-p.y;
        const t = Math.max(0, Math.min(1, (x*dx+y*dy)/(dx*dx+dy*dy)));
        return Math.hypot(x-t*dx, y-t*dy) - b.width/2;
      };
      const items = [...g.querySelectorAll(".dot, .pile, .floors")];
      const pile = g.querySelector('.pile'), mid = g.querySelector('[data-roof]').getBBox();
      // 即使兩截中線之間有空隙，也不把下線堆放在中線的延長線上。
      const center = mid.x + mid.width/2;
      // 把球、名字和角標都換回房間座標，計入各自的 SVG 變換。
      const inverse = g.getScreenCTM().inverse();
      const bounds = n => {
        const box = n.getBBox(), m = inverse.multiply(n.getScreenCTM());
        return {x:box.x*m.a+m.e, y:box.y*m.d+m.f, width:box.width*m.a, height:box.height*m.d};
      };
      const errors = [];
      // 88f6389^1 的主持原本就在前方中線上，獨立鎖住座位、球心、金圈和名字的位置。
      const [sx, sy] = iso(W*.78, D*.78, 0);
      const at = (n, y) => {
        if (!n) return false;
        const b = bounds(n);
        return Math.abs(b.x+b.width/2-sx) < .01 && Math.abs(b.y+b.height/2-y) < .01;
      };
      const owner = g.querySelector('[data-owner]'), label = owner?.querySelector('.dot-label');
      if (!at(g.querySelector(':scope > ellipse'), sy) || !at(owner?.querySelector('.orb'), sy-12) ||
          !at(owner?.querySelector('ellipse:last-of-type'), sy+1) || !label ||
          Math.abs(label.x.baseVal[0].value-sx) > .01 || label.y.baseVal[0].value !== sy+22)
        errors.push("主持位置與分層前不同");
      if (g.querySelectorAll('.dot:not([data-owner])').length === 5 && S.badges.test0 &&
          (g.querySelectorAll('.dmark').length < 5 || g.querySelectorAll('.abadge-dot').length < 5))
        errors.push("缺少成員角標");
      if (!pile?.querySelector('.pile-n') || gap(bounds(pile), [{x:center,y:0},{x:center,y:250}]) < 2)
        errors.push("下線堆");
      // 有第二席時，原尺寸的球在那一席右側，文字留在名字下方。
      const second = g.querySelectorAll(".dot:not([data-owner])")[1];
      const [px, py] = second ? [238, 174] : iso(W*.86, D*.12, 0);
      const count = pile.querySelector(".pile-n"), balls = [...pile.querySelectorAll("circle")];
      if (parseFloat(getComputedStyle(count).fontSize) !== 11 || balls.length !== 3 ||
          balls.some(c => Math.abs(bounds(c).width - 10) > .01)) errors.push("下線堆尺寸");
      if (second) {
        const seat = bounds(second), name = bounds(second.querySelector(".dot-label"));
        if (balls.some(c => bounds(c).x <= seat.x + seat.width)) errors.push("下線堆不在第二席右邊");
        if (bounds(count).y < name.y + name.height + 2) errors.push("下線數字太靠近第二席名字");
      }
      const shadow = pile?.querySelector('ellipse');
      if (!shadow || Math.abs(shadow.cx.baseVal.value-px) > .01 || Math.abs(shadow.cy.baseVal.value-py-4) > .01 ||
          !floor.isPointInFill(new DOMPoint(px,py))) errors.push("下線堆不在預定地板位置");
      const id = n => n.dataset.session || n.getAttribute("class");
      // 角落的球和文字分開，量各自的範圍與引線，避免把中間的空白也當成下線堆。
      const link = pile.querySelector("path");
      const stroke = [];
      if (link) {
        const length = link.getTotalLength(), steps = Math.ceil(length * 2);
        for (let i=0; i<=steps; i++) {
          const {x,y} = link.getPointAtLength(i * length / steps);
          stroke.push({x:x-.4, y:y-.4, width:.8, height:.8});
        }
      }
      const boxes = n => n === pile && link ?
        [bounds(shadow), bounds(count), ...balls.map(bounds), ...stroke] : [bounds(n)];
      for (const [i, n] of items.entries()) {
        if (!n.matches('.floors, [data-owner]')) {
          if (n.matches('.dot')) {
            const orb = bounds(n.querySelector('.orb')), label = bounds(n.querySelector('.dot-label'));
            if (orb.y + orb.height >= label.y) errors.push([id(n), "球和名字重疊"]);
          }
          for (const child of n.querySelectorAll(':scope > :not(.abadge-dot), .abadge-dot > *')) {
            if (child.matches('title, [fill^="url(#glow-"]')) continue;
            const distance = child === link || child.matches('circle') ? circleGap : gap;
            for (const box of child === link ? stroke : [bounds(child)]) {
              const d = Math.min(...edges.map(e => distance(box,e)));
              if (d < 2) errors.push([id(n), child.tagName, d]);
              if (!floor.isPointInFill(new DOMPoint(box.x+box.width/2, box.y+box.height/2)))
                errors.push([id(n), child.tagName, "在地板外"]);
            }
          }
        }
        for (const other of items.slice(i+1)) {
          for (const a of boxes(other)) for (const b of boxes(n)) {
            if (b.x < a.x+a.width && a.x < b.x+b.width && b.y < a.y+a.height && a.y < b.y+b.height)
              errors.push([id(n), id(other)]);
          }
        }
      }
      return errors;
    })()"""
    # 等本輪更新結束，暫停背景重抓總覽，避免 30 秒輪詢在點按之間覆蓋假名單。
    js("""(async selector => {
        await refreshing;
        window.floorTest = {ov:S.ov, badges:S.badges, refreshOverview, selector};
        refreshOverview = async () => {};
    })""" + f"({json.dumps(selector)})")
    visible_ids = """[...document.querySelector(floorTest.selector).querySelectorAll('.dot:not([data-owner])')].map(n => n.dataset.session)"""

    def layout(count, start):
        errors = js(f"{fixture}({count}); {geometry}")
        if errors:
            print(device, count, errors)
        return errors == [] and js(visible_ids) == [f"test{i}" for i in range(start, min(start + 5, count))]

    # 量實際顯示的大小，光比 SVG 的 r 會漏掉外層元素的縮放。
    same_size = """(() => {
        const g = document.querySelector(floorTest.selector), diameter = 16 * g.getScreenCTM().a;
        const orbs = [...g.querySelectorAll('.dot:not([data-owner]) .orb')];
        return orbs.length === 5 && orbs.every(n => {
            const b = n.getBoundingClientRect();
            return Math.abs(b.width-diameter) < .01 && Math.abs(b.height-diameter) < .01;
        });
    })()"""
    for count in (0, 1, 2, 3, 4, 5, 8):
        check(f"{device}：{count} 人，主持在原位，成員在地板內，成員和下線堆距房線至少 2px 且互不重疊", layout(count, 0))
        shot(f"{device}成員{count}人")
    first_size = js(same_size)
    check(device + "：按中線留給搬房，點每顆球都選到本人", js("""(() => {
        const g = document.querySelector(window.floorTest.selector);
        const hit = (x, y, ref = g) => {
            const p = new DOMPoint(x, y).matrixTransform(ref.getScreenCTM());
            return mapTarget({target:document.elementFromPoint(p.x,p.y), clientX:p.x, clientY:p.y});
        };
        const picks = n => {
            const b = n.getBBox();
            return hit(b.x+b.width/2, b.y+b.height/2, n);
        };
        return hit(130,183).hasAttribute('data-edge') && picks(g.querySelector('.pile-n')).closest('.pile')
            && picks(g.querySelector('.pile circle')).closest('.pile')
            && [...g.querySelectorAll('.dot')].every(dot => picks(dot.querySelector('.orb')).closest('.dot') === dot
                && picks(dot.querySelector('.dot-label')).closest('.dot') === dot);
    })()"""))
    press(selector + ' [data-floor="next"]')
    second = []
    for count in range(6, 11):
        second.append(layout(count, 5))
        if count == 8:
            shot(device + "成員8人第2層")
    check(device + "：第一、二層每席球半徑相同，都是原尺寸 8", first_size and js(same_size))
    check(device + "：第 2 層重畫後只顯示該層，主持在原位，1 到 5 人都在地板內且不壓線", all(second))
    press(selector + ' [data-floor="prev"]')
    check(device + "：返回第 1 層", js(visible_ids) == [f"test{i}" for i in range(5)])
    js(f"{fixture}(91)")
    press(selector + ' [data-floor="list"]')
    check(device + "：全員名單含主持和下線的人", js("document.querySelectorAll('.floor-list button').length") == 95)
    shot(device + "全員名單")
    js("""(() => { const q = document.querySelector('.mobilePanel input[type=search]');
        q.value = '成員91'; q.dispatchEvent(new Event('input')); })()""")
    press(".floor-list button")
    check(device + "：搜尋最後一層的成員直接開選單並跳到該層", js(visible_ids) == ["test90"] and js(geometry) == [] and
          js("document.querySelector('#memberMenu .name')?.textContent.includes('成員91')"))
    key("Escape"); settle()
    js(f"{fixture}(2)")
    check(device + "：人數變少自動回到第 1 層且收起換層鈕", js(visible_ids) == ["test0", "test1"] and
          js("!document.querySelector(floorTest.selector).querySelector('.floors')"))
    js("S.ov = floorTest.ov; S.badges = floorTest.badges; refreshOverview = floorTest.refreshOverview; delete window.floorTest; render()")


def check_desk(mobile):
    device = "手機" if mobile else "電腦"
    role = '#outside [data-global="m"]'
    def press(selector):
        x, y = center(selector)
        if mobile:
            ws.cdp("Input.dispatchTouchEvent", type="touchStart", touchPoints=[dict(x=x, y=y)])
            time.sleep(.05)
            ws.cdp("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
        else:
            click(x, y)
        settle()

    # 手機兩間房排在右側，左側還有空位，但不足以放 0.7 倍的虛線房。
    if mobile:
        js("S.view = {x:144, y:10, k:.49}; applyView()"); settle()
    snapshot = """[S.view, store.get('view'), $('world').style.transform,
        [...document.querySelectorAll('#svg [data-room]')].map(n => n.getBoundingClientRect().toJSON())]"""
    clear = """(() => {
        const f = $('deskFloat').getBoundingClientRect(), s = $('stage').getBoundingClientRect();
        return f.width > 0 && f.left >= s.left && f.right <= s.right && f.top >= s.top && f.bottom <= s.bottom &&
          [...document.querySelectorAll('#svg [data-room], #roombar')].every(n => {
            const b = n.getBoundingClientRect();
            return f.right <= b.left || f.left >= b.right || f.bottom <= b.top || f.top >= b.bottom;
          });
    })()"""
    before = js(snapshot)
    press(role)
    check(device + "：開職位後視角及每間房的畫面位置不變，虛線房不擋房", before == js(snapshot) and js(clear))
    shot(device + "點維修")
    rect = js("$('roombar').getBoundingClientRect().toJSON()")
    shot(device + "維修按鈕列", clip={k: rect[k] for k in ("x", "y", "width", "height")} | {"scale": 2})
    labels = js("[...$('roombar').querySelectorAll('button')].map(b => b.textContent)")
    check(device + "：專屬管道外面跟房間同一組按鈕，沒有隱藏", labels == ["房間對話", "私訊" + js("OWNER()"), "白板", "資料夾", "管理"])
    if mobile:
        press("#roombar button:first-child")
        check("手機：專屬管道對話收起頂列，跟一般房同樣滿版", js("""(() => {
            const win = document.querySelector('.activeChat'), b = win.getBoundingClientRect();
            return !$('top').offsetHeight && b.top === 0 && b.width === innerWidth &&
                Math.abs(b.bottom - $('bar').getBoundingClientRect().top) < 2 &&
                ['find','board','folder','manage'].every(k => win.querySelector('[data-act=' + k + ']').offsetWidth);
        })()"""))
        shot("手機專屬管道滿版對話")
        press(".activeChat header > button:last-child")
    x, y = center("#deskFloat [data-roof]")
    tx, ty = center("#svg [data-room] [data-roof]")
    for i in range(9):
        px, py = x + (tx-x)*i/8, y + (ty-y)*i/8
        if mobile:
            ws.cdp("Input.dispatchTouchEvent", type="touchMove" if i else "touchStart", touchPoints=[dict(x=px, y=py)])
        else:
            mouse("mouseMoved" if i else "mousePressed", px, py)
        time.sleep(.03)
    check(device + "：放手前確實拖到房間上", js("""(() => {
        const f = $('deskFloat').getBoundingClientRect(), r = document.querySelector('#svg [data-room]').getBoundingClientRect();
        return S.dragging && f.left < r.right && f.right > r.left && f.top < r.bottom && f.bottom > r.top;
    })()"""))
    if mobile:
        ws.cdp("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
    else:
        mouse("mouseReleased", tx, ty)
    settle()
    saved = "mobileFloat:maintainer" if mobile else "deskFloat:maintainer"
    check(device + "：放開後虛線房自己避開，記住落點", js(clear) and before == js(snapshot)
          and js(f"store.get('{saved}')") == js("floatScreen()"))
    check(device + "：落在最近的左側空位", js("""(() => {
        const f = $('deskFloat').getBoundingClientRect(), r = document.querySelector('#svg [data-room]').getBoundingClientRect();
        return f.right <= r.left && r.left - f.right <= 6;
    })()"""))
    shot(device + "拖虛線房放開")
    # 兩房屋頂跟著同一個視角。用屋頂量，避開手機房名字級下限。
    bounds = """[S.view, ...['#deskFloat [data-roof]', '#svg [data-roof]'].map(sel => {
        const b = document.querySelector(sel).getBoundingClientRect(), s = $('stage').getBoundingClientRect();
        return [b.left - s.left, b.top - s.top, b.width];
    })]"""
    v, *start = js(bounds)
    x, y = center("#deskFloat [data-roof]")
    if mobile:
        gesture((x-10, y, -10, 12), (x+10, y, 10, 12))
    else:
        ws.cdp("Input.dispatchMouseEvent", type="mouseWheel", x=x, y=y, deltaX=0, deltaY=-120)
    time.sleep(.3)
    js("render()"); settle()
    now, *end = js(bounds)
    ratio = now['k'] / v['k']
    check(device + "：從虛線房開始縮放，兩房同比例放大", ratio > 1.05 and
          all(abs(a[2]*ratio - b[2]) < 1 for a, b in zip(start, end)))
    check(device + "：縮放重畫後兩房仍在原地圖座標", js("!S.dragging") and
          all(abs((a[i]-v[key])*ratio + now[key] - b[i]) < 1 for a, b in zip(start, end) for i, key in enumerate(("x", "y"))))
    shot(device + "虛線房跟地圖一起縮放")
    js(f"S.view = {json.dumps(v)}; applyView()"); settle()
    for desk in (False, True):
        check_member_floors(device, press, desk)
    if "管理" in labels:
        press("#roomManage")
        check(device + "：管理可改專屬管道設定，不提供換主持", js("""(() => {
            const p = document.querySelector('.mobilePanel');
            return p && !p.innerText.includes('換' + OWNER()) && p.querySelector('[data-hops]') && p.querySelector('[data-gate]') &&
                ['改職位', '卸任', '改房名', '改名', '暫停'].every(t => p.innerText.includes(t)) &&
                !['刪除', '隱藏', '多選'].some(t => p.innerText.includes(t));
        })()"""))
        shot(device + "專屬管道管理")
        key("Escape"); settle()
    press(role)
    js(f"store.set('{saved}', null)")
    if mobile:
        # 放大到一個房間完全填滿地圖，確實沒有空位。
        js("S.view = {x:-110, y:-180, k:2.5}; applyView()"); settle()
        packed = js(snapshot)
        press(role)
        check("手機：沒空位才暫時縮圖，不寫回原視角", js(clear) and js("S.view.k") < 2.5 and js("store.get('view')") == packed[1])
        press(role)
        check("手機：收起虛線房還原擠滿時的視角", js(snapshot) == packed)


def tour_fixture():
    """導覽會標到的東西各備一份：待處理、下線的人、雲端成員、接到房間的工具、私訊紅點、兩間以上的房。"""
    call("POST", "/api/desk", session="m")
    for sid, name in (("tl", "導覽主持"), ("tw", "導覽成員"), ("tx", "導覽下線")):
        call("POST", "/api/register", session=sid, kind="claude", name=name)
    room = call("POST", "/api/rooms", name="導覽房", owner="tl")["room_id"]
    cloud = call("POST", "/api/rooms", name="雲端房")["room_id"]
    for sid in ("tl", "tw", "tx"):
        call("POST", "/api/move", session=sid, room_id=room, **{"as": sid})
    call("POST", "/api/register", session="tc", kind="dots", name="雲端導覽", platform="ChatGPT")
    call("POST", "/api/move", session="tc", room_id=cloud, **{"as": "tc"})
    call("POST", "/api/off", session="tx", on=1)
    call("POST", "/api/register", session="tz", kind="claude", name="還沒進房"); call("POST", "/api/touch", session="tz")
    tool = call("POST", "/api/tools", name="導覽工具", category="dashboard", url=BASE + "/")["id"]
    call("POST", "/api/tools/link", id=tool, room_id=room)
    call("POST", f"/api/rooms/{room}/post", text="第一則")
    call("POST", f"/api/rooms/{room}/post", text=f"@user 這裡等你回，背景在 {room} #1", **{"as": "tw"})
    dm = call("POST", "/api/dm", session="tw")["room_id"]
    call("POST", f"/api/rooms/{dm}/post", text="好了嗎")
    call("POST", "/api/ack", session="tw", room_id=dm, seq=call("GET", f"/api/rooms/{dm}/history")[-1]["seq"])
    call("POST", "/api/dm/answer", session="tw", text="好了")
    call("POST", "/api/plan", title="導覽卡", rooms=[room], status="doing")
    return room


# 這一頁的本機小幫手資料用固定的，不看這台電腦真的帳號和 key
TOUR_LOCAL = """(() => {
    const clip = { on: true, why: '' };
    window.fetch = (f => (url, o) => String(url).includes('/local/clipboard/sync') ? Promise.resolve(new Response(JSON.stringify(clip))) : f(url, o))(window.fetch);
    window.toolPageUrl = async () => location.origin + '/';
    // 測試用 http 打開，設定裡不會有「切換核心」：放一行同樣的鈕，看導覽框不框得到
    languageSettings = (f => box => { box.append(el('div', { class: 'line' }, el('span', { text: location.host }), coreButton())); f(box); })(languageSettings);
    refreshLocal = refreshAccounts = refreshKeys = refreshToolStatus = async () => {};
    S.local = { acc: true, jl: true, open: true, window_accounts: {} };
    S.accounts = [{ name: 'claude', kind: 'claude', home: '/h', warn: 80, running: 0, usage: { five_hours: { used: 20 }, week: { used: 30 } } }];
    S.keys = { configured: true, checked: true, active: 'key1', keys: [{ name: 'key1', tail: 'abc' }], targets: [], pending: [], scan: {} };
    S.badges = { tw: 2 };
    S.loose = [{ id: 'x1', title: '記憶過期了', reason: '三週沒用到', subject: {}, evidence: [] }];
    S.dirty = true; render(); drawQuota();
})()"""


def check_tour(mobile, room):
    """「？」的導覽從頭走到尾：每一步要框的元件都在、看得到、在畫面裡，說明框也整個在畫面裡；結束後畫面還原。"""
    device = "手機" if mobile else "電腦"
    if mobile:
        js("localStorage.setItem('rooms.key', JSON.stringify('tour-test-key'))")
    js("localStorage.setItem('rooms.seen', '{}')")
    ws.cdp("Page.navigate", url=BASE + "/"); wait_load()
    call("POST", f"/api/rooms/{room}/post", text="剛到的新訊息", **{"as": "tl"})      # 打開頁面之後才有的才冒泡泡
    js(TOUR_LOCAL); sync()
    js("""(() => {
        const real = api, remote = !!store.get("key", "");      // 手機那趟演的是從網路帶鑰匙登入
        api = async (...args) => {
            const result = await real(...args);
            if (args[1] === '/api/overview') Object.assign(result, { remote });
            return result;
        };
        Object.assign(S.ov, { remote }); drawQuota();
    })()""")
    state = "JSON.stringify([S.sel, S.mode, [...S.multi], Object.keys(S.wins), S.layers.map(l => l.id), document.body.className, mobilePage, $('input').value, S.view, store.get('meTab', 'cal')])"
    js("store.set('meTab', 'todo'); S.view.x += 7; applyView()"); settle()       # 自己移過地圖：不然手機停在「全部」時，頂列高度一變就會自動重擺
    before = js(state)
    press = tap if mobile else (lambda sel: (click(*center(sel)), settle()))
    press("#mobileHelp" if mobile else "#help")
    listed = js("[...document.querySelectorAll('#helpPanel [data-topic]')].filter(n => n.offsetHeight).length")
    check(device + "「？」：打開的是主題清單和完整介紹", visible("#helpPanel #tourAll") and listed == js("TOUR_TOPICS.filter(t => tourSteps([t]).length).length"))
    shot(device + "導覽：主題清單")
    total = js("tourSteps(TOUR_TOPICS).length")
    js("document.getElementById('tourAll').click()")
    until("!!document.querySelector('.driver-popover-next-btn')", 10)
    bad, seen = [], []
    while js("!!document.querySelector('.driver-popover')") and len(seen) < total + 2:
        look = lambda: json.loads(js("""JSON.stringify((() => {
            const list = tourSteps(TOUR_TOPICS), at = parseInt(document.querySelector('.driver-popover-progress-text').textContent) - 1, s = list[at];
            const n = document.querySelector('.driver-active-element:not(#driver-dummy-element)'), p = document.querySelector('.driver-popover').getBoundingClientRect();
            const inside = r => r.left >= -1 && r.top >= -1 && r.right <= innerWidth + 1 && r.bottom <= innerHeight + 1;
            const why = [];
            if (document.querySelector('.driver-popover-title').textContent !== s.title) why.push('標題對不上');
            if (!inside(p)) why.push('說明框超出畫面');
            if (![...document.querySelectorAll('.driver-popover-footer button')].every(b => inside(b.getBoundingClientRect()))) why.push('按鈕超出畫面');
            const title = document.querySelector('.driver-popover-title').getBoundingClientRect();
            if (s.sel) {
                if (!n) why.push('沒有框到元件');
                else {
                    const r = n.getBoundingClientRect();
                    if (!r.width || !r.height || getComputedStyle(n).visibility === 'hidden') why.push('元件看不見');
                    if (!inside(r)) why.push('元件超出畫面 ' + [r.left, r.top, r.right, r.bottom].map(Math.round));
                    for (let q = n.parentElement; q && q !== document.body; q = q.parentElement) {      // 捲動區裡被捲掉的不算看得到
                        const b = q.getBoundingClientRect();
                        if (getComputedStyle(q).overflowY !== 'visible' && b.height && (r.bottom <= b.top + 4 || r.top >= b.bottom - 4)) why.push('元件捲在外面');
                    }
                    const covered = Math.max(0, Math.min(r.right, p.right) - Math.max(r.left, p.left)) * Math.max(0, Math.min(r.bottom, p.bottom) - Math.max(r.top, p.top));
                    if (covered > r.width * r.height * .7) why.push('元件被說明框蓋住');
                }
            } else if (n) why.push('不該有框');
            return { title: s.title, topic: s.topic, why, box: n ? n.id || n.className.baseVal || n.className || n.tagName : '' };
        })())"""))
        got, late = look(), awake.now + 3
        while got["why"] and awake.now < late:            # 內容還在載入時框會跟著挪，等它停下來
            time.sleep(0.2); got = look()
        seen.append(got["title"])
        if got["why"]:
            bad.append(f"{got['topic']}／{got['title']}：{'、'.join(got['why'])}")
            print("   ", bad[-1], got["box"]); shot(device + "導覽有問題-" + str(len(seen)))
        elif os.environ.get("TOUR_SHOTS"):
            shot(f"{device}導覽-{len(seen):02d}-{got['title'].replace('/', '')[:16]}")
        elif mobile and got["title"] in ("附檔", "開通知", "維修與常駐：兩個職位鈕", "直接翻到常駐私訊", "切換核心", "回覆某一則", "訊息裡的「R10 #1124」", "個人裡的公告", "個人裡的朋友", "成員站位"):
            shot("手機導覽：" + got["title"].split("：")[0])
        was = js("document.querySelector('.driver-popover-progress-text').textContent")
        press(".driver-popover-next-btn")
        until(f"(document.querySelector('.driver-popover-progress-text') || {{}}).textContent !== {json.dumps(was)}", 3)
    check(device + f"導覽：{total} 步都走到，每一步框的元件都在、看得到、在畫面內", len(seen) == total and not bad)
    settle()
    after = js(state)
    check(device + "導覽：走完還原選取、視窗、面板、視角和打到一半的字", after == before)
    if after != before:
        print("   ", before, "\n   ", after)
    # 一個主題：上一步、結束
    press("#mobileHelp" if mobile else "#help")
    js("document.querySelector('#helpPanel [data-topic=\"settings\"]').click()")
    until("!!document.querySelector('.driver-popover-next-btn')", 5)
    progress = "document.querySelector('.driver-popover-progress-text')?.textContent.split(' / ')[0]"
    press(".driver-popover-next-btn"); until(progress + " === '2'", 3)
    check(device + "導覽：通知那一步帶到通知開關", visible(".driver-active-element[data-notifyset] #pushOn"))
    press(".driver-popover-prev-btn"); until(progress + " === '1'", 3)
    check(device + "導覽：可以上一步", js(progress) == "1" and js("document.querySelector('.driver-active-element')?.id") == ("mobileSettings" if mobile else "deskSettings"))
    press(".tour-end"); settle()
    check(device + "導覽：「結束」收掉並還原", not js("tourActive()") and js(state) == before)
    if mobile:
        tap("#mobileHelp"); tap("#mobileHelp")
        check("手機「？」：再按一次收起主題清單", not visible("#helpPanel"))
        tap("#mobileHelp"); js("document.querySelector('#helpPanel [data-topic=\"view\"]').click()")
        until("!!document.querySelector('.driver-popover-next-btn')", 5)
        back()
        check("手機導覽：手機的返回鍵收掉導覽", not js("tourActive()") and js(state) == before)


@section("App", 13)
def _():
    check_app()


@section("重新載入", 12)
def _():
    check_reload()


@section("通知設定", 10)
def _():
    for mobile in (False, True):
        check_push_text(mobile)


@section("正在看不通知（電腦）", 20, slow=True)
def _():
    check_viewing(False)


@section("正在看不通知（手機）", 21, slow=True)
def _():
    check_viewing(True)


@section("安卓通知判斷", 13)
def _():
    """跟 MainActivity.viewing 一樣直接問正在看的網頁。面板和對話的開啟順序不一定等於實際遮蓋順序。"""
    dm, resident = (call("POST", "/api/dm", session=s)["room_id"] for s in ("m", "r"))
    load_apk()
    if not js("document.body.classList.contains('mobileMap')"):
        tap("#fit")

    rooms = [r1, r2, dm, resident]

    def viewing(expected=None):
        front = js("document.elementFromPoint(innerWidth / 2, innerHeight / 2)?.closest('.win')?.dataset.win")
        return front == expected and js(f"{json.dumps(rooms)}.map(viewingRoom)") == [rid == expected for rid in rooms]

    check("App：地圖不擋通知", js("!!apk && mobileLayout() && dmInFront()") and viewing())
    js("openToolPane({id:'test', name:'測試工具', url:'about:blank'})")
    js(f"openWin('{dm}')"); settle()                # 不從通知進（那會先收起面板），直接造出被蓋住的樣子
    check("App：工具頁蓋住維修私訊，通知照跳", visible("#toolpane") and js(f"chatId === '{dm}'") and viewing())
    tap("#toolpane header button:last-child")
    check("App：只擋眼前的維修私訊", visible(".activeChat") and viewing(dm))
    js(f"openPushedRoom('{r1}')")
    check("App：切房後底下的私訊照跳", viewing(r1))
    tap(".activeChat [data-act=board]"); until("!!document.querySelector('.layer .dialog')")
    check("App：白板蓋住房間，通知照跳", visible(".layer .dialog") and viewing())
    back()
    check("App：返回房間又只擋這間", viewing(r1))
    tap(".activeChat [data-act=manage]")
    check("App：管理面板蓋住房間，通知照跳", visible(".mobilePanel") and viewing())
    js(f"openWin('{r2}')"); settle()
    check("App：底下換了房仍被面板蓋住，通知照跳", visible(".mobilePanel") and js(f"chatId === '{r2}'") and viewing())
    js(f"closeWin('{r2}'); closeTop()"); settle()
    tap(".activeChat header > button:last-child")
    check("App：關房後回到私訊，只擋私訊", viewing(dm))
    js("appPages.push({name:'測試頁'}); showAppPage()"); settle()
    check("App：獨立頁面蓋住私訊，通知照跳", visible("#appPage") and viewing())
    js("closeTop(); appPages.pop()"); settle()
    tap(".activeChat header > button:last-child")
    check("App：關私訊回地圖，通知都照跳", not visible(".win") and viewing())
    gesture((*center("#input"), 0, -160))
    until("!!S.wins[chatId]?.fromPage")
    check("App：上滑進常駐私訊，只擋常駐私訊", viewing(resident))
    gesture((*center(".activeChat header .t"), 0, 130))
    check("App：下滑回地圖，常駐私訊也照跳", not visible(".win") and viewing())


# 會蓋在對話上的畫面：怎麼打開、打開後看得到什麼
COVERS = [
    ("待辦看板", "store.set('todoLayer','board'); mePanel('todo')", ".mep .plan-stage"),
    ("記事本", "store.set('todoLayer','note'); mePanel('todo')", ".mep textarea.notebook"),
    ("行程", "mePanel('cal')", ".mep .me-cal"),
    ("公告", "mePanel('notice')", ".mep .announcements"),
    ("設定", "openSettings()", ".mobilePanel"),
    ("左欄", "mobileDrawer(true)", "#drawerShade"),
    ("白板", "showBoard('{room}')", ".layer .dialog textarea"),
    ("管理", "mobileManage('{room}')", ".mobilePanel"),
    ("資料夾", "mobileFolder('{room}')", ".mobilePanel"),
    ("本機工具", "openToolPane({id:'test', name:'測試工具', url:'about:blank'})", "#toolpane header"),
    ("說明", "helpPanel()", "#helpPanel"),
    ("導覽", "tourStart([TOUR_TOPICS.find(t => t.id === 'top')])", ".driver-popover, .layer .dialog"),
]
OVER = ".layer, .pop, #toolpane header, .driver-popover, body.drawer #drawerShade"


@section("通知收面板", 65)
def _():
    dm = call("POST", "/api/dm", session="m")["room_id"]

    def push_to(rid):
        js(f"openPushedRoom('{rid}'); 0"); until(f"!!S.wins['{rid}'] && !document.querySelector('.layer')"); settle()

    def front(rid):
        """畫面正中央就是這個對話，上面沒有東西蓋著。"""
        return js("document.elementFromPoint(innerWidth / 2, innerHeight / 2)?.closest('.win')?.dataset.win") == rid and not visible(OVER)

    for name in ("手機", "App"):
        device(True) if name == "手機" else load_apk()
        # 照使用者的走法：左欄 → 個人 → 待辦看板的畫布 → 點通知
        js("store.set('meTab','todo'); store.set('todoLayer','board'); store.set('boardMode','canvas')")
        tap("#mobileMenu"); tap("#quota [data-mecard]"); until("!!document.querySelector('.mep .plan-stage.canvas')")
        opened = visible(".mep .plan-stage.canvas")
        push_to(dm); shot(f"通知收面板-{name}")
        check(f"{name}：開著待辦畫布點通知，畫布和左欄收起、停在私訊", opened and front(dm))
        check(f"{name}：瀏覽器的返回只剩私訊這一層", js("history.state?.roomsDepth === layerDepth() && S.layers.at(-1).id") == js(f"S.wins['{dm}'].layer"))
        js("mePanel('todo')"); settle()
        tap(".mep .me-close")
        check(f"{name}：在私訊上再開個人、按關閉，還在私訊", front(dm))
        js("mePanel('todo')"); settle(); push_to(dm)
        check(f"{name}：私訊本來就開著，點同一則私訊的通知也收起畫布", front(dm))
        js(f"openWin('{r1}'); mePanel('todo')"); settle(); push_to(dm)
        check(f"{name}：先開著別間房和畫布，點通知停在私訊", front(dm))
        back()
        check(f"{name}：按返回關掉看得見的私訊，回到底下那間房", front(r1))
        js(f"closeWin('{r1}')"); settle()

    for mobile in (True, False):
        device(mobile); size = "手機" if mobile else "電腦"
        for name, opener, shown in COVERS:
            if not mobile and name in ("左欄", "管理", "資料夾", "本機工具"):
                continue                      # 電腦沒有這幾層，或是開在旁邊不蓋住對話
            js(opener.replace("{room}", r1) + "; 0"); until(f"!!document.querySelector({json.dumps(shown)})")
            opened = visible(shown)
            push_to(dm); until(f"!document.querySelector({json.dumps(shown)})", 2)
            check(f"{size}：開著{name}點通知，收起來、停在私訊", opened and visible(f'.win[data-win="{dm}"]') and not visible(OVER) and js("S.layers.at(-1).id") == js(f"S.wins['{dm}'].layer"))
            js(f"closeWin('{dm}')"); settle()
            check(f"{size}：{name}收起後關私訊，沒有殘留的層", js("S.layers.length") == 0 and js("!history.state?.roomsDepth"))

    # 面板裡有還沒存的字：點通知時留著面板，對話開在後面，收掉面板就到
    for mobile in (True, False):
        device(mobile); size = "手機" if mobile else "電腦"
        press = tap if mobile else (lambda sel: (click(*center(sel)), settle()))
        field = ".layer textarea.board-edit"

        def board(text):
            js(f"openWin('{r1}'); 0"); until(f"!!S.wins['{r1}']")
            js(f"showBoard('{r1}'); 0"); until(f"!!document.querySelector('{field}')")
            press(field)
            if text:
                type_text(text); settle(0.3)

        def pushed():
            js(f"openPushedRoom('{dm}'); 0"); until(f"!!S.wins['{dm}']"); settle()

        def top():
            return js(f"document.querySelector('.layer') === null && S.layers.at(-1).id === S.wins['{dm}']?.layer")

        board("寫到一半的規矩"); pushed(); shot(f"白板沒存點通知-{size}")
        check(f"{size}：白板打字沒存點通知，白板和字都還在", visible(field) and "寫到一半的規矩" in js(f"document.querySelector('{field}').value"))
        press(".layer .dialog .row button:last-child"); until("!document.querySelector('.layer')")
        check(f"{size}：按存檔後真的存好，畫面停在通知的私訊", top() and "寫到一半的規矩" in json.dumps(call("GET", f"/api/rooms/{r1}/whiteboard"), ensure_ascii=False))
        js(f"closeWin('{dm}')"); settle()
        board("不要的字"); pushed(); back()
        check(f"{size}：按返回先收看得見的白板，不是後面的私訊", top())
        js(f"closeWin('{dm}')"); settle()
        board(""); pushed()
        check(f"{size}：白板只點進去沒改字，照樣收起", top())
        js(f"closeWin('{dm}'); closeWin('{r1}')"); settle()
        js("mePanel('notice'); 0"); until("!!document.querySelector('.announcements textarea')")
        press(".announcements textarea"); type_text("還沒送的公告"); pushed()
        check(f"{size}：公告寫到一半點通知，字也還在", js("document.querySelector('.announcements textarea')?.value") == "還沒送的公告")
        press(".mep .me-close")
        check(f"{size}：再按關閉只關個人面板，停在私訊", top())
        js(f"closeWin('{dm}')"); settle()

    # 對話裡的搜尋、電腦旁邊的工具窄窗不是蓋在上面的東西，照舊留著
    device(False)
    js("openToolPane({id:'test', name:'測試工具', url:'about:blank'}); 0"); settle()
    js(f"openWin('{r1}'); 0"); until(f"!!S.wins['{r1}']"); js(f"openFind('{r1}')"); settle()
    push_to(dm)
    check("電腦：點通知不收旁邊的工具窄窗和別間房的搜尋", visible("#toolpane header") and visible(f'.win[data-win="{r1}"] .find'))


@section("@ 名單", 10)
def _():
    for mobile in (False, True):
        device(mobile)
        check_at_order(mobile, r1, r2)


@section("底部框跟著視窗", 17)
def _():
    device(False)
    check_target_follows()


@section("私訊（電腦）", 32, slow=True)
def _():
    device(False)
    check_dm(False)


@section("私訊（手機）", 34, slow=True)
def _():
    device(True)
    check_dm(True)


@section("職位私訊（電腦）", 24, slow=True)
def _():
    device(False)
    check_role_dm(False)


@section("職位私訊（手機）", 22, slow=True)
def _():
    device(True)
    check_role_dm(True)


@section("按鈕", 38, slow=True)
def _():
    for mobile in (False, True):
        device(mobile)
        check_buttons(mobile)


@section("獨立頁面", 25)
def _():
    device(True)
    check_app_pages()


@section("附件跟著發到別房", 2)
def _():
    """@ 別房的人時，訊息在別房也記一份：附件要跟著過去，而且是那間房自己的檔（2026-12-30：圖只留在原房）。"""
    device(False)
    js(f"S.attach = []; addFiles([new File(['png bytes'], '截圖.png', {{type: 'image/png'}})])")
    js(f"deliver('{r1}', '@雲端甲 看這張', S.attach).then(x => window.__sent = x)")
    until("!!window.__sent")
    rows = call("GET", f"/api/rooms/{r2}/history", before=10**9, limit=3)
    copy = [e for e in rows if e.get("text", "").startswith("〔從") and "看這張" in e.get("text", "")]
    files = copy[-1].get("files", []) if copy else []
    check("附件跟著發到別房：別房那份帶著附件", len(files) == 1 and files[0]["name"] == "截圖.png")
    check("附件跟著發到別房：附件放在別房自己的資料夾", bool(files) and files[0]["rel"].startswith(r2 + "/"))


@section("內容移動時點得到", 6)
def _():
    """成員回答中，狀態列和即時發言一直變，對話會在按下到放開之間被推動。手沒動就算點到按下去的那個連結；拖曳選字不算。"""
    device(False)
    rid = call("POST", "/api/rooms", name="點擊樣本")["room_id"]
    for i in range(25):
        call("POST", f"/api/rooms/{rid}/post", text=f"填充 {i}")
    call("POST", f"/api/rooms/{rid}/post", text="看這個 https://example.com/movetest 再說")
    sync()
    js(f"openWin('{rid}')")
    win = f".win[data-win={rid}]"
    link = f"{win} .log a[href*=movetest]"
    until(f"!!document.querySelector('{link}')")
    js(f"""(() => {{ window.__hits = 0; document.querySelector('{link}').addEventListener('click', e => {{ e.preventDefault(); __hits++; }}); }})()""")
    # 回答中「停在最底下就跟著最新的」會改捲動位置：內容在手下移動 33px（狀態列那一條的高度）
    shove = f"document.querySelector('{win} .log').scrollTop -= 33"
    def press_shift_release(dx):
        x, y = center(link)
        mouse("mousePressed", x, y)
        js(shove); settle(0.1)
        mouse("mouseMoved", x + dx, y); mouse("mouseReleased", x + dx, y)
        settle(0.2)
    # 連結在最底下附近：插在上面的 33px 會把它往下推（跟狀態列、發言變化一樣，內容在手指下移動）
    js(f"document.querySelector('{link}').scrollIntoView({{block:'center'}})")
    y0 = center(link)[1]; js(shove); moved = center(link)[1] - y0
    js(f"document.querySelector('{win} .log').scrollTop += 33")
    check(f"內容移動時點得到：測試真的把連結推走了（{moved}px）", abs(moved) >= 20)
    press_shift_release(0)
    check("內容移動時點得到：按下後連結被推走、手沒動，還是算點到", js("__hits") == 1)
    js(f"document.querySelector('{link}').scrollIntoView({{block:'center'}})")
    press_shift_release(40)
    check("內容移動時點得到：按著拖開（選字）不算點", js("__hits") == 1)
    js(f"document.querySelector('{link}').scrollIntoView({{block:'center'}})")
    click(*center(link)); settle(0.2)
    check("內容移動時點得到：沒被推走的一般點擊只算一次", js("__hits") == 2)
    js(f"closeWin('{rid}')")
    # 手機：手指按著時內容被推走
    device(True)
    js(f"openWin('{rid}')")
    until(f"!!document.querySelector('{link}')")
    js(f"""(() => {{ window.__hits = 0; document.querySelector('{link}').addEventListener('click', e => {{ e.preventDefault(); __hits++; }}); }})()""")
    js(f"document.querySelector('{link}').scrollIntoView({{block:'center'}})")
    x, y = center(link)
    ws.cdp("Input.dispatchTouchEvent", type="touchStart", touchPoints=[{"x": x, "y": y}])
    js(shove); settle(0.1)
    ws.cdp("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
    settle(0.8)
    check("內容移動時點得到（手機）：按著時被推走，還是點到、只算一次", js("__hits") == 1)
    js(f"document.querySelector('{link}').scrollIntoView({{block:'center'}})")
    tap(link)
    hits = js("__hits"); check(f"內容移動時點得到（手機）：一般點一下只算一次（{hits}）", hits == 2)
    js(f"closeWin('{rid}')")


@section("即時發言（電腦）", 12, slow=True)
def _():
    device(False)
    check_speech(False)


@section("即時發言（手機）", 12, slow=True)
def _():
    device(True)
    check_speech(True)


@section("私訊背景（電腦）", 11)
def _():
    device(False)
    check_background(False)


@section("私訊背景（手機）", 11)
def _():
    device(True)
    check_background(True)


@section("在做什麼（電腦）", 18, slow=True)
def _():
    device(False)
    check_doing(False)


@section("在做什麼（手機）", 19, slow=True)
def _():
    device(True)
    check_doing(True)


@section("正在回答（電腦）", 10, slow=True)
def _():
    device(False)
    check_busy(False)


@section("正在回答（手機）", 10, slow=True)
def _():
    device(True)
    check_busy(True)


@section("背景成員私訊", 8)
def _():
    for mobile in (False, True):
        device(mobile)
        check_dm_background(mobile)


@section("遠端成員私訊", 18)
def _():
    for mobile in (False, True):
        device(mobile)
        check_dm_remote(mobile)


@section("私訊排隊", 12)
def _():
    for mobile in (False, True):
        device(mobile)
        check_dm_queue(mobile)


@section("視窗裡的私訊", 14)
def _():
    for mobile in (False, True):
        device(mobile)
        check_dm_elsewhere(mobile)


@section("立刻送（電腦）", 20, slow=True)
def _():
    for sid in ("a2", "a3"):                          # 下線過、用「私訊」叫回來的背景成員：訊息由轉送程式在背景送
        call("POST", "/api/accounts", accounts={}, settings={sid: {"model": "", "effort": ""}})
        call("POST", "/api/off", session=sid, on=1); call("POST", "/api/dm", session=sid)
    device(False)
    check_send_now(False)


@section("立刻送（手機）", 20, slow=True)
def _():
    for sid in ("a2", "a3"):                          # 下線過、用「私訊」叫回來的背景成員：訊息由轉送程式在背景送
        call("POST", "/api/accounts", accounts={}, settings={sid: {"model": "", "effort": ""}})
        call("POST", "/api/off", session=sid, on=1); call("POST", "/api/dm", session=sid)
    device(True)
    check_send_now(True)


@section("附檔與鍵盤貼圖", 37)
def _():
    device(True)
    check_dm_attach()
    check_pick_once()
    check_rich_input()


@section("視窗附檔", 15)
def _():
    check_win_files(r1)


@section("看圖", 32)
def _():
    global gallery_room
    gallery_room = call("POST", "/api/rooms", name="地圖截圖")["room_id"]
    sync(); js("fitAll()"); settle()
    images = []
    for i, scale in enumerate((.5, .8, 1), 1):
        png = ws.cdp("Page.captureScreenshot", clip=dict(x=0, y=0, width=1400, height=900, scale=scale))["data"]
        images.append(call("POST", f"/api/rooms/{gallery_room}/upload", name=f"地圖{i}.png", data=png))
    note = call("POST", f"/api/rooms/{gallery_room}/upload", name="說明.txt", data="YWJj")
    call("POST", f"/api/rooms/{gallery_room}/post", text="單張", files=images[:1])
    call("POST", f"/api/rooms/{gallery_room}/post", text="三張", files=[images[0], note, *images[1:]])
    for mobile in (False, True):
        device(mobile)
        check_gallery(mobile)


@section("下載", 10)
def _():
    for mobile in (False, True):
        device(mobile)
        check_download(mobile, "本機入口")


@section("滑動回覆", 28)
def _():
    def swipe(sel, dx, dy=0, cancel=False):
        x, y = center(sel)
        ws.cdp("Input.dispatchTouchEvent", type="touchStart", touchPoints=[dict(x=x, y=y)])
        for step in range(1, 5):
            ws.cdp("Input.dispatchTouchEvent", type="touchMove", touchPoints=[dict(x=x-dx*step/4, y=y+dy*step/4)])
        ready = js("!!document.querySelector('.msg.pulling.ready')")
        ws.cdp("Input.dispatchTouchEvent", type="touchCancel" if cancel else "touchEnd", touchPoints=[])
        settle()
        return ready

    for mobile in (True, False):
        device(mobile)
        label = "手機 412" if mobile else "電腦 1400"
        who = "a1" if mobile else "r"
        dm = call("POST", "/api/dm", session=who)["room_id"]
        call("POST", "/api/windows", sessions=[who], windows=[who])
        for rid in (r1, dm):
            name = label + (" 房間" if rid == r1 else " 私訊")
            win = f"[data-win={rid}]"
            form = "#bar" if mobile else win + " .wform"
            box = "#input" if mobile else form + " textarea"
            draft = form + " .replyDraft"
            text = "封面用第一張還是第二張？" if rid == r1 else "明早九點可以先看初稿嗎？"
            answer = "第二張，保留左側的留白。" if rid == r1 else "好，我會先看前兩章。"
            source = call("POST", f"/api/rooms/{rid}/post", text=text, **{"as": who})
            msg = win + f' .msg[data-seq="{source["seq"]}"]'
            body = msg + " .body"
            sync()
            js(f"openWin('{rid}')"); settle()
            if mobile:
                if rid == r1:
                    swipe(body, 39)
                    check(name + "：未達門檻不回覆", not visible(draft))
                    swipe(body, 90, cancel=True)
                    check(name + "：中斷後回彈且不回覆", not visible(draft) and not visible(".pulling"))
                check(name + "：左滑通過門檻，放開後回彈", swipe(body, 90) and not visible(".pulling"))
            else:
                opacity = f"getComputedStyle(document.querySelector('{msg} .replyBtn')).opacity"
                hidden = js(opacity) == "0"
                mouse("mouseMoved", *center(body)); settle()
                check(name + "：滑鼠移入出現回覆鈕", hidden and js(opacity) == "1")
                shot(name + "回覆鈕")
                click(*center(msg + " .replyBtn")); settle()
            check(name + "：引用條顯示名字和原文，輸入框有焦點", visible(draft) and
                  js(f"document.querySelector('{draft} b').textContent.includes('{source['from_name']}') && "
                     f"document.querySelector('{draft} span span').textContent === '{text}' && document.activeElement.matches('{box}')"))
            check(name + "：引用在輸入框上方，寬度足夠", js(f"""(() => {{
                const bar = document.querySelector('{draft}').getBoundingClientRect();
                const input = document.querySelector('{box}').getBoundingClientRect();
                return bar.bottom <= input.top && bar.width >= input.width && input.width >= 220;
            }})()"""))
            ws.cdp("Input.insertText", text=answer); settle()
            if mobile and rid == r1:
                js(f"openWin('{r2}')"); settle()
                clear = not visible(draft) and js("!$('input').value")
                js(f"closeWin('{r2}')"); settle()
                check(name + "：換房分開，回來仍有引用與草稿", clear and visible(draft) and js(f"$('input').value === '{answer}'"))
                tap(draft + " button")
                check(name + "：按 × 只取消引用", not visible(draft) and js(f"$('input').value === '{answer}'"))
                swipe(body, 90)
            shot(name + "引用條")
            if mobile:
                tap("#send")
            else:
                click(*center(form + " button")); settle()
            sync()
            event = call("GET", f"/api/rooms/{rid}/history", limit=1)[0]
            quote = win + f' .msg[data-seq="{event["seq"]}"] .replyQuote'
            check(name + "：送出正文與 reply_to，清掉引用條", event["text"] == answer and event.get("reply_to") == source["seq"]
                  and not visible(draft) and visible(quote))
            shot(name + "回覆")
            if mobile:
                tap(quote)
            else:
                click(*center(quote)); settle()
            check(name + "：點引用跳回原文並標亮", visible(msg + ".refhit"))
            shot(name + "原文")
            js(f"closeWin('{rid}')"); settle()

            if mobile and rid == dm:
                # 原文掉到前一頁。重開窗仍有摘要，點引用才補歷史紀錄。
                for i in range(151):
                    call("POST", f"/api/rooms/{dm}/post", text=f"第 {i+1} 張圖已經校對。", **{"as": who})
                call("POST", f"/api/rooms/{dm}/post", text="先看最後一章。", reply_to=source["seq"])
                js(f"openWin('{dm}')"); settle()
                last = win + " .msg:last-child .replyQuote"
                check("手機：原文還沒載入，引用也有摘要", not visible(msg) and
                      js(f"document.querySelector('{last}').textContent.includes('{text}')"))
                tap(last)
                check("手機：跳到前一頁的原文，捲到畫面內並標亮", visible(msg + ".refhit") and
                      js(f"""(() => {{ const m = document.querySelector('{msg}');
                        const b = m.getBoundingClientRect(), log = m.closest('.log').getBoundingClientRect();
                        return b.top >= log.top && b.bottom <= log.bottom;
                      }})()"""))
                swipe(body, 20, -100)
                check("手機：直向滑動仍可捲動，不觸發回覆", js(f"S.wins.{dm}.log.scrollTop > 0") and not visible(draft))
                js(f"S.wins.{dm}.log.scrollTop = 0"); settle()
                js(f"getSelection().selectAllChildren(document.querySelector('{body}'))"); settle()
                swipe(body, 90)
                check("手機：選字中不搶左滑", not visible(draft))
                js(f"getSelection().removeAllRanges(); closeWin('{dm}')"); settle()


@section("訊息連結", 22)
def _():
    gone = call("POST", "/api/rooms", name="已結案的專案")["room_id"]
    dm = call("POST", "/api/dm", session="a3")["room_id"]
    here = call("POST", f"/api/rooms/{r1}/post", text="圖說的日期統一用西元年。", **{"as": "a1"})["seq"]
    old = call("POST", f"/api/rooms/{r2}/post", text="原稿和圖表都放好了，請從第一章開始校對。")["seq"]
    for i in range(366):   # 首頁 150 則以外還要往前翻兩頁
        chapter, step = divmod(i, 3)
        line = ("圖說已校對，附註的頁碼也更新了。", "請再核對一下引用來源。", "已核對，和原稿一致。")[step]
        call("POST", f"/api/rooms/{r2}/post", text=f"第 {chapter+1} 章{line}", **{"as": "user" if step == 1 else "c1"})
    for i in range(16):
        call("POST", f"/api/rooms/{r1}/post", text=f"第 {i+1} 章的照片已經補上。", **{"as": "a2"})
    sample = (f"日期見 **#{here}**，校對順序見 {r2} 的 #{old}。\n"
              f"舊版 {gone} #1，待確認 #99999。\n"
              f"行內 `{r2} #3`、[範例 #4](https://example.org/#5)、https://example.org/#6\n"
              f"```\n{r2} #7\n```")
    call("POST", f"/api/rooms/{r1}/post", text=sample, **{"as": "a1"})
    call("POST", f"/api/rooms/{r1}/post", text=f"@user 請看 #{here} 的日期格式。", **{"as": "a2"})
    call("POST", f"/api/rooms/{dm}/post", text=f"請參考 {r1} #{here}。這裡單寫 #{here} 不指定房間。")
    call("POST", f"/api/rooms/{gone}/delete")
    sync()
    for mobile in (False, True):
        device(mobile)
        label = "手機 412" if mobile else "電腦 1400"
        if mobile:
            ws.cdp("Page.enable")
            fake = ws.cdp("Page.addScriptToEvaluateOnNewDocument", source="window.roomsAndroid = {version: 1}")["identifier"]
            ws.cdp("Page.reload"); wait_load()
            ws.cdp("Page.removeScriptToEvaluateOnNewDocument", identifier=fake)
        def press(sel):
            js(f"document.querySelector({json.dumps(sel)}).scrollIntoView({{block:'center'}})"); settle()
            if mobile:
                tap(sel)
            else:
                click(*center(sel))
            settle()

        def hit(rid, seq):
            sel = f'[data-win={rid}] .msg.refhit[data-seq="{seq}"]'
            return js(f"""(() => {{
                const m = document.querySelector('{sel}'); if (!m) return false;
                const b = m.getBoundingClientRect(), log = m.closest('.log').getBoundingClientRect();
                return b.top >= log.top && b.bottom <= log.bottom &&
                    m.contains(document.elementFromPoint(b.left + b.width/2, b.top + b.height/2));
            }})()""")

        js(f"openWin('{r1}')"); settle()
        body = f"[data-win={r1}] .body:has(pre)"
        check(label + "：同房與跨房連結保留原字，略過網址、連結和程式碼",
              js(f"[...document.querySelectorAll('{body} .msgref')].map(n => n.textContent)") ==
              [f"#{here}", f"{r2} 的 #{old}", f"{gone} #1", "#99999"])
        check(label + "：系統通知內文也能連，程式碼和網址保持原樣",
              js(f"""msgEl({{type:'notice', room_id:'{r1}', text:'#{here} `#4` https://example.org/#5'}})
                    .querySelectorAll('.msgref').length""") == 1)
        shot(label + "訊息連結")
        press(body + " strong .msgref")
        check(label + "：同房跳回上方那則並標亮", hit(r1, here))
        js(f"S.wins.{r1}.log.scrollTop = S.wins.{r1}.log.scrollHeight")
        press(f"[data-win={r1}] .notes .x .msgref")
        check(label + "：待處理內文跳回原訊息且不展開提醒", hit(r1, here) and not visible(".notes .x.open"))
        press(body + f' [title="{gone} #1"]')
        check(label + "：房間已封存有提示，留在原房", js(f"$('toast').innerText.includes('{gone} 已封存') && !S.wins.{gone}"))
        # 已經過了核心時間戳的精度（一秒），同一個房號、同樣有 #1，不能跳到新房的開房紀錄。
        reused = call("POST", "/api/rooms", name="新專案")["room_id"]
        sync()
        js("$('toast').style.display = 'none'")
        press(body + f' [title="{gone} #1"]')
        check(label + "：房號重用後舊連結仍提示封存", reused == gone and visible("#toast")
              and js(f"$('toast').innerText.includes('{gone} 已封存') && !S.wins.{gone}"))
        call("POST", f"/api/rooms/{reused}/delete")
        sync()
        press(body + f' [title="{r1} #99999"]')
        check(label + "：訊息不存在有提示", js("$('toast').innerText.includes('#99999 已刪除或不存在')"))
        until("!$('toast').offsetHeight && !document.querySelector('.refhit')")
        check(label + "：標亮會消失", not visible(".refhit"))
        press(body + f' [title="{r2} #{old}"]')
        check(label + "：跨房補載兩頁舊訊息並捲到目標", hit(r2, old)
              and js(f"S.wins.{r2}.log.querySelectorAll('.msg').length > 350"))
        shot(label + "跳到舊訊息")
        js(f"openWin('{dm}')"); settle()
        private = f"[data-win={dm}] .body .msgref"
        check(label + "：私訊只連寫了房號的那一處", js(f"document.querySelectorAll('{private}').length") == 1)
        press(private)
        check(label + "：私訊點回已開的房間，目標在前景", hit(r1, here) and (not mobile or js("!!apk")))
        js("Object.keys(S.wins).forEach(closeWin)"); settle()


@section("排版", 58)
def _():
    md_room = call("POST", "/api/rooms", name="排版樣本")["room_id"]
    sync()
    for mobile in (False, True):
        device(mobile)
        check_markdown(mobile, md_room)
        check_tables(mobile, md_room, "a2")


@section("原話標記", 8)
def _():
    for mobile in (False, True):
        device(mobile)
        check_quotes(mobile)


@section("從哪送的", 8)
def _():
    for mobile in (False, True):
        device(mobile)
        check_sent_from(mobile)


@section("傳文字", 16)
def _():
    for mobile in (False, True):
        device(mobile)
        check_handoff(mobile)


@section("靠右的訊息", 14)
def _():
    for mobile in (False, True):
        device(mobile)
        check_room_sides(mobile)


@section("看板同意", 32)
def _():
    for mobile in (False, True):
        device(mobile)
        check_approve(mobile)


@section("看板畫布拆份", 25)
def _():
    for mobile in (False, True):
        device(mobile)
        check_canvas_split(mobile)


@section("看板照狀態拆份", 21)
def _():
    for mobile in (False, True):
        device(mobile)
        check_split(mobile)


@section("截止日", 23)
def _():
    for mobile in (False, True):
        device(mobile)
        check_deadlines(mobile)


@section("無限畫布", 19)
def _():
    call("POST", "/api/desk", session="m"); sync()
    for mobile in (False, True):
        device(mobile)
        check_canvas(mobile)


@section("電腦房名大小", 5)
def _():
    device(False)
    check_fixed_names()


@section("按住拖", 26)
def _():
    call("POST", "/api/desk", session="m"); sync()
    for mobile in (False, True):
        device(mobile)
        check_hold_drag(mobile)


@section("成員站位", 14)
def _():
    # 同一套核心，兩種房都放主持、八位一般成員及一位下線成員。
    desk = call("POST", "/api/desk", session="m")["room_id"]
    call("POST", "/api/move", session="m", room_id=desk)
    call("POST", f"/api/rooms/{r2}/hide", hidden=1)
    for rid, count in ((r1, 7), (desk, 9)):
        for i in range(count):
            sid = f"seat-{rid}-{i}"
            call("POST", "/api/register", session=sid, name=f"{rid}組{i+1}", kind="codex")
            call("POST", "/api/move", session=sid, room_id=rid)
            if i == count - 1:
                call("POST", "/api/off", session=sid, on=1)
    sync()
    # fe469f8 的八人方格有三欄三列，兩軸的中心依序是 35、63、91。
    positions = """(compact => {
        const rooms = document.querySelectorAll('#svg [data-room], #deskFloat [data-desk-room]');
        const at = (n, x, y) => n && Math.abs(n.cx.baseVal.value-x) < .01 && Math.abs(n.cy.baseVal.value-y) < .01;
        return rooms.length === 2 && [...rooms].every(g => {
            const dots = [...g.querySelectorAll('.dot:not([data-owner]) .orb')];
            if (!at(g.querySelector('[data-owner] .orb'), 129.9, 205) || !g.querySelector('.pile')) return false;
            if (!compact) return dots.length === 5 && at(dots[0], 54, 164) && !!g.querySelector('.floors');
            const [px, py] = iso(W*.86, D*.12, 0);
            return at(g.querySelector('.pile ellipse'), px, py+4) && !g.querySelector('.floors') && dots.length === 8 && dots.every((n, i) => {
                const [x,y] = iso(35+28*(i%3), 35+28*Math.floor(i/3), 0);
                return at(n, x, y-9);
            });
        });
    })"""

    def matches(mode):
        return js(positions + ("(true)" if mode == "compact" else "(false)"))

    for mobile in (False, True):
        name = "手機 412" if mobile else "電腦 1400"
        device(mobile)
        if mobile:
            ws.cdp("Page.reload"); wait_load()   # 電腦存完集中，手機從核心讀回來
        def press(selector):
            if mobile:
                tap(selector)
            else:
                click(*center(selector)); settle()
        # 兩張截圖固定在同一個視角。
        js("""(() => {
            S.view = mobileLayout() ? {x:490,y:20,k:1} : {x:666,y:34,k:1.6};
            applyView();
            S.mode = 'm';
            const id = S.ov.rooms.find(r => r.desk === 'm').room_id;
            if (mobileLayout()) setFloatAt(id,32,142,1.2);
            else setFloatAt(id,230,200,1.6);
            render();
        })()"""); settle()
        initial = "compact" if mobile else "spread"
        check(name + ("：重載讀回電腦存的集中站位" if mobile else "：預設分散，五人一層"), matches(initial))
        for mode, title in (("spread", "分散"), ("compact", "集中")):
            press("#mobileSettings" if mobile else "#deskSettings")
            js("document.querySelector('[data-member-layout]').scrollIntoView({block:'center'})"); settle()
            selector = f'[data-member-layout="{mode}"]'
            if mode == "compact":
                # 扣住這次儲存，確認地圖不等網路，失敗則回到原設定並在面板內提醒。
                js("""window.layoutApi = api;
                    api = (...args) => args[1] === '/api/settings/member-layout'
                        ? new Promise((_, reject) => window.failLayout = reject) : layoutApi(...args)""")
                press(selector)
                check(name + "：儲存完成前已顯示集中站位", matches("compact"))
                js("api = layoutApi; failLayout(new Error('測試拒絕')); delete window.failLayout; delete window.layoutApi")
                settle()
                check(name + "：儲存失敗還原分散並顯示錯誤", matches("spread") and
                      js("document.querySelector('.mobilePanel').innerText.includes('沒存成：測試拒絕')"))
            press(selector)
            check(name + "：" + title + "存入核心，面板未關就重畫一般房與專屬管道",
                  js(f"""document.querySelector('{selector}')?.getAttribute('aria-pressed') === 'true'""")
                  and matches(mode) and call("GET", "/api/settings/member-layout") == mode)
            if mode == "compact":
                shot(name + " 設定成員站位")
            press(".mobilePanel h3 button")
            check(name + "：" + title + "主持位置不變、下線堆保留、成員座標正確", matches(mode))
            shot(name + " " + title + "站位")


@section("虛線房", 75, slow=True)
def _():
    call("POST", "/api/desk", session="m"); sync()
    for mobile in (False, True):
        device(mobile)
        check_desk(mobile)


@section("點空白", 8)
def _():
    call("POST", "/api/desk", session="m"); sync()
    for mobile in (False, True):
        device(mobile)
        check_blank_tap(mobile)


@section("叫醒檢查設定", 16)
def _():
    call("POST", "/api/desk", session="m"); sync()
    box = ".mobilePanel [data-wake]"
    for mobile in (False, True):
        device(mobile)
        name, press = ("手機", tap) if mobile else ("電腦", lambda sel: (click(*center(sel)), settle()))
        press("#mobileSettings" if mobile else "#deskSettings")
        until(f"document.querySelector('{box} [data-wakesave]')")
        see = lambda: (js(f"document.querySelector('{box} [data-wakesave]').scrollIntoView({{block: 'end'}})"), settle())
        see()
        check(name + "：設定有叫醒檢查，五項和次數都在", js(f"document.querySelectorAll('{box} [data-wakeset]').length") == 4
              and visible(f"{box} [data-wakestalled=on]") and "24" in js(f"document.querySelector('{box} [data-wakeday]').textContent"))
        check(name + "：沒填過就空著，寫預設 20、停擺檢查是開的", js(f"(() => {{ const n = document.querySelector('{box} [data-wakeset=every]'); return n.value === '' && n.placeholder.includes('20'); }})()")
              and js(f"document.querySelector('{box} [data-wakestalled=on]').getAttribute('aria-pressed')") == "true")
        check(name + "：每一欄都在畫面寬度內", js(f"[...document.querySelectorAll('{box} input, {box} button')].every(n => {{ const r = n.getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth; }})"))
        shot(name + "叫醒檢查設定")
        js(f"document.querySelector('{box} [data-wakeset=every]').value = '3'"); press(f"{box} [data-wakesave]")
        until(f"document.querySelector('{box} [data-wakemsg]').textContent.startsWith('沒存成')")
        check(name + "：填太小的數字會說沒存成，核心沒改", call("GET", "/api/settings/wake-check")["stored"] == {})
        js(f"document.querySelector('{box} [data-wakeset=every]').value = '45'"); press(f"{box} [data-wakestalled=off]")
        check(name + "：關掉停擺檢查，那三欄收起來", not visible(f"{box} [data-wakeset=quiet]") and visible(f"{box} [data-wakeset=every]"))
        see(); press(f"{box} [data-wakesave]")
        until(f"document.querySelector('{box} [data-wakemsg]')?.textContent === '已儲存'")
        check(name + "：儲存後核心有這份設定", call("GET", "/api/settings/wake-check")["stored"] == {"every": 45, "stalled": False})
        check(name + "：儲存後畫面照存的顯示", js(f"document.querySelector('{box} [data-wakeset=every]').value") == "45")
        who = f"{box} [data-wakeresident]"
        js(f"document.querySelector('{who}').scrollIntoView({{block: 'end'}})"); settle()
        shot(name + "常駐是誰的"); press(f"{who} button:last-of-type")
        until(f"document.querySelector('{who} button:last-of-type').getAttribute('aria-pressed') === 'true'")
        check(name + "：常駐可以改成廠商的，核心記得", [r["set"] for r in call("GET", "/api/settings/wake-check")["residents"]] == [True])
        call("POST", "/api/settings/resident-vendor", session=js(f"document.querySelector('{who}').dataset.wakeresident"), vendor=None)
        call("POST", "/api/settings/wake-check", settings=None)
        if mobile:
            back()
        else:
            click(*center(".mobilePanel h3 button")); settle()


@section("電腦設定與返回", 10)
def _():
    call("POST", "/api/desk", session="m"); sync()
    device(False)
    click(*center("#deskSettings")); settle()
    check_context_panel(False)
    click(*center(".mobilePanel h3 button")); settle()
    check("電腦：設定面板關得掉", not visible(".mobilePanel"))
    click(*center('#outside [data-global="m"]')); settle()
    click(*center('#roombar button:first-child')); settle()
    check("電腦：從職位打開對話", visible(".win"))
    back()
    check("電腦：返回關對話，保留職位選項與虛線房", not visible(".win") and visible("#roombar") and visible("#deskFloat"))
    back()
    check("電腦：再返回同時收職位選項與虛線房", not visible("#roombar, #deskFloat") and js("!!S.ov && !S.mode"))


@section("手機按鈕列", 26)
def _():
    call("POST", "/api/desk", session="m"); sync()
    device(True)
    check_mobile_controls()


@section("手機地圖全部", 18)
def _():
    call("POST", "/api/desk", session="m"); sync()
    device(True)
    check_map_fit()


def moved():
    """幾段的起點：工人A、散客在專案乙，工人B 是專案甲的主持。"""
    for sid in ("a2", "a4"):
        call("POST", "/api/move", session=sid, room_id=r2)
    call("POST", f"/api/rooms/{r1}/owner", session="a3")
    sync()


@section("對話視窗", 28)
def _():
    js("fitAll()"); settle()
    call("POST", f"/api/rooms/{r1}/post", text="@主持甲 我做完第一份了", **{"as": "a2"})   # 打開之後才來的才冒泡泡
    sync()
    shot("初始")
    check("看到兩間房", js("document.querySelectorAll('[data-room]').length") == 2)
    check("有泡泡", js("document.querySelectorAll('.bubble').length") >= 1)
    cloud = js("""(() => { const d = document.querySelector('[data-session="c1"]');
        return d && [[...d.querySelectorAll('circle')].map(c => c.getAttribute('fill')).join(' '), d.querySelector('title').textContent]; })()""")
    check("雲端助理用自己的顏色、提示寫平台", bool(cloud) and "url(#orb-cloud)" in cloud[0] and "ChatGPT" in cloud[1])
    # 拖畫面經過泡泡：不能把泡泡的字反白（拖完畫面要拉回原處，後面的檢查才對得上）
    way = js("""(() => { const b = document.querySelector('.bubble').getBoundingClientRect(), y = b.top + b.height / 2;
        const bg = x => { const t = document.elementFromPoint(x, y); return t && ['stage', 'svg', 'world'].includes(t.id); };
        let x0 = b.left - 5; while (x0 > 0 && !bg(x0)) x0 -= 5;
        let x1 = b.right + 5; while (x1 < innerWidth && !bg(x1)) x1 += 5;
        return [x0, x1, y]; })()""")
    js("getSelection().removeAllRanges()")
    drag((way[0], way[2]), (way[1], way[2]))
    check("拖畫面不會反白泡泡的字", js("getSelection().toString()") == "")
    drag((way[1], way[2]), (way[0], way[2]))
    # 點泡泡 → 彈窗
    click(*center(".bubble .txt")); settle(1.2)
    check("彈窗打開", js("document.querySelectorAll('.win').length") == 1)
    check("彈窗有那則訊息", "我做完第一份了" in (js("document.querySelector('.win .log').innerText") or ""))
    shot("彈窗")
    # 對話視窗底下的輸入框打 @（全形＠也算）：跳出跟底下那欄一樣的名單、蓋在視窗上面、Enter 選人不送出
    js("document.querySelector('.win .wform textarea').focus()")
    type_text("＠工人"); settle(0.5)
    check("對話視窗打＠跳出名單", js("getComputedStyle(document.getElementById('suggest')).display") == "block"
          and "工人" in (js("document.getElementById('suggest').innerText") or ""))
    check("名單在輸入框上方、沒被視窗蓋住", js("""(() => { const b = document.getElementById('suggest').getBoundingClientRect();
        const t = document.querySelector('.win .wform textarea').getBoundingClientRect();
        const top = document.elementFromPoint(b.left + 20, b.top + 10); return b.bottom <= t.top + 1 && !!top.closest('#suggest'); })()"""))
    shot("對話視窗的@名單")
    key("Enter"); settle(0.3)
    got = js("document.querySelector('.win .wform textarea').value")
    check("Enter 選人換成半形 @、沒送出", bool(re.fullmatch(r"@工人\S+ ", got or "")) and js("getComputedStyle(document.getElementById('suggest')).display") == "none")
    js("document.querySelector('.win .wform textarea').value = ''")
    # 搜尋對話：打字標出符合的、跳到最新那則；Esc 先關搜尋再關彈窗
    for t in ("第二份交了", "順便說第一份有改"):
        call("POST", f"/api/rooms/{r1}/post", text=t, **{"as": "a2"})
    sync()
    click(*center(".win header button[title^='搜尋']")); settle(0.4)
    check("搜尋框打開", js("!!document.querySelector('.win .find input')") and js("document.activeElement === document.querySelector('.win .find input')"))
    type_text("第一份"); settle(0.8)
    check("搜尋找到兩則", js("document.querySelector('.win .find .n').textContent") == "2/2")
    check("搜尋停在最新那則", "順便說" in (js("document.querySelector('.win .msg.cur').innerText") or ""))
    check("符合的字有標記", js("document.querySelectorAll('.win mark').length") == 2)
    key("Enter"); settle(0.4)
    check("Enter 跳到前一則", js("document.querySelector('.win .find .n').textContent") == "1/2"
          and "我做完第一份了" in (js("document.querySelector('.win .msg.cur').innerText") or ""))
    shot("搜尋")
    key("Escape"); settle(0.5)
    check("Esc 先關搜尋", js("document.querySelectorAll('.win').length") == 1 and not js("!!document.querySelector('.win .find')")
          and js("document.querySelectorAll('.win mark').length") == 0)
    key("Escape"); settle(0.8)
    check("Esc 關彈窗", js("document.querySelectorAll('.win').length") == 0)
    # 選房間 → 輸入框送到那間
    top = js(f"""(() => {{ const g = document.querySelector('[data-room="{r1}"]'); const ps = g.querySelectorAll('polygon'); const p = ps[ps.length - 1];
        const b = p.getBoundingClientRect(); return [b.left + b.width / 2, b.top + b.height * 0.3]; }})()""")
    click(*top); settle(0.8)
    check("選了房間，送到顯示專案甲", "專案甲" in js("document.getElementById('targetName').textContent"))
    check("房間操作列出現", js("getComputedStyle(document.getElementById('roombar')).display") == "flex")
    js("document.getElementById('input').focus()")
    type_text("@工人B 你接第二份"); key("Enter"); settle(1.5)
    hist = call("GET", f"/api/rooms/{r1}/history", since=0)
    check("訊息送進專案甲、叫醒工人B", any(e.get("text") == "@工人B 你接第二份" and "a3" in e.get("wake", []) for e in hist))
    shot("選房送出")
    # 成員的帳號：轉送程式回報了就顯示帳號名（滑鼠提示、點成員的面板），不只寫 Claude／Codex
    call("POST", "/api/accounts", accounts={"a3": "claude2"}); sync()
    check("圓點提示寫帳號名", "claude2" in (js("[...document.querySelectorAll('[data-session=\"a3\"] title')].map(t => t.textContent).join(' ')") or ""))
    js("(() => { const r = S.ov.rooms.find(x => x.members.some(m => m.session === 'a3')); dotMenu(r.members.find(m => m.session === 'a3'), r, 300, 300); })()"); settle(0.3)
    check("點成員的面板也寫帳號名", "claude2" in (js("document.querySelector('.pop .name').textContent") or ""))
    # 按成員的「做事中先不打擾」：選單裡一顆開關，按了存進核心，再開選單顯示「開」
    js("document.getElementById('memberMore').click()"); settle(0.3)
    check("成員選單有「做事中先不打擾：關」", js("document.querySelector('#memberMenu [data-wait-turn]')?.textContent") == "做事中先不打擾：關")
    shot("成員選單做事中先不打擾")
    js("document.querySelector('#memberMenu [data-wait-turn]').click()"); settle(1.0)
    check("按了存進核心", next(a for a in call("GET", "/api/overview")["agents"] if a["session"] == "a3").get("wait_turn") is True)
    js("(() => { const r = S.ov.rooms.find(x => x.members.some(m => m.session === 'a3')); dotMenu(r.members.find(m => m.session === 'a3'), r, 300, 300); })()"); settle(0.3)
    js("document.getElementById('memberMore').click()"); settle(0.3)
    check("再開選單顯示「開」", js("document.querySelector('#memberMenu [data-wait-turn]')?.textContent") == "做事中先不打擾：開")
    js("document.querySelector('#memberMenu [data-wait-turn]').click()"); settle(1.0)
    check("再按一次改回關", not next(a for a in call("GET", "/api/overview")["agents"] if a["session"] == "a3").get("wait_turn"))
    js("(() => { const r = S.ov.rooms.find(x => x.members.some(m => m.session === 'a3')); dotMenu(r.members.find(m => m.session === 'a3'), r, 300, 300); })()"); settle(0.3)
    key("Escape"); settle(0.2)
    # 視窗開著就畫綠（線上）：轉送程式回報哪些對話有視窗，Codex、背景成員不用自己來聽房間
    state = lambda sid: js(f"stateOf(S.ov.rooms.flatMap(r => r.members).find(m => m.session === '{sid}'))[0]")
    before = state("a3")
    call("POST", "/api/windows", sessions=["a3"]); sync()
    check("視窗開著畫成線上（綠）", before != "線上" and state("a3") == "線上")
    shot("視窗開著是綠的")
    call("POST", "/api/windows", sessions=[]); sync()
    check("視窗關了就不是線上", state("a3") != "線上")
    js("document.getElementById('input').focus()")
    type_text("＠工人B 全形也叫得到"); key("Enter"); settle(1.5)
    hist = call("GET", f"/api/rooms/{r1}/history", since=0)
    check("全形＠送出也點名、叫醒工人B", any(e.get("text") == "＠工人B 全形也叫得到" and "a3" in e.get("wake", []) for e in hist))


@section("拖人換房", 3)
def _():
    # 拖點換房：工人A 拖到專案乙
    a = center('[data-session="a2"] circle')
    b2 = js(f"""(() => {{ const g = document.querySelector('[data-room="{r2}"]'); const p = g.querySelectorAll('polygon')[0];
        const b = p.getBoundingClientRect(); return [b.left + b.width / 2, b.top + b.height / 2]; }})()""")
    drag(a, b2)
    ov = call("GET", "/api/overview")
    check("工人A 拖進專案乙", next(x for x in ov["agents"] if x["session"] == "a2")["room_id"] == r2)
    # 拖到主持位置：工人B 當專案甲的主持
    settle(1.5)
    a = center('[data-session="a3"] circle')
    seat = center(f'[data-seat="{r1}"]')
    drag(a, seat)
    ov = call("GET", "/api/overview")
    check("工人B 當專案甲主持", next(r for r in ov["rooms"] if r["room_id"] == r1)["owner"] == "a3")
    # 散客拖進專案乙
    settle(1.5)
    drag(center('#outside [data-session="a4"]'), b2)
    ov = call("GET", "/api/overview")
    check("外面的散客拖進專案乙", next(x for x in ov["agents"] if x["session"] == "a4")["room_id"] == r2)
    shot("拖拉後")


float_hits = """(() => { const f = document.querySelector('#deskFloat [data-desk-room]').getBoundingClientRect();
    return [...document.querySelectorAll('#svg [data-room]')].filter(n => { const b = n.getBoundingClientRect();
      return b.width && f.left < b.right && f.right > b.left && f.top < b.bottom && f.bottom > b.top; }).length; })()"""


@section("常駐", 32)
def _():
    moved()
    # 點常駐 → 模式；送出 → 專屬管道
    click(*center('#outside [data-global="r"]')); settle(0.8)
    check("點總管進入常駐模式", "總管" in js("document.getElementById('targetName').textContent"))
    check("首次點職位就浮出專屬管道", js("!!document.querySelector('#deskFloat [data-desk-room]')"))
    js("document.getElementById('input').focus()"); type_text("今天先做哪一件？"); key("Enter"); settle(1.8)
    desk = next(r for r in call("GET", "/api/overview")["rooms"] if r.get("desk") == "r")
    check("訊息進總管的專屬管道且叫醒它", any(e.get("text") == "今天先做哪一件？" and e.get("wake") == ["r"]
                                     for e in call("GET", f"/api/rooms/{desk['room_id']}/history", since=0)))
    check("專屬管道不畫成立方體", js("document.querySelectorAll('[data-room]').length") == 2)
    check("送出後打開跟總管的對話視窗", "總管" in (js("document.querySelector('.win header .t') && document.querySelector('.win header .t').textContent") or "")
          or "管家" in (js("document.querySelector('.win header .t') && document.querySelector('.win header .t').textContent") or ""))
    call("POST", f"/api/rooms/{desk['room_id']}/post", text="先做專案甲", **{"as": "r"})
    key("Escape"); sync()
    check("總管回話時六角形旁冒泡泡", "先做專案甲" in (js("[...document.querySelectorAll('.bubble')].map(b => b.innerText).join('|')") or ""))
    check("常駐模式：泡泡不壓在職位選單的按鈕上", roombar_clear())
    shot("常駐模式")
    key("Escape"); settle(0.5)
    click(*center('#outside [data-global="r"]')); settle(0.8)
    check("再點一次離開模式", "沒選房間" in js("document.getElementById('targetName').textContent"))
    # 點職位鈕：專屬管道浮出成虛線框的房（職位鈕的顏色），裡面畫成員、點成員有選單；再點一次收起
    js("Object.keys(S.wins).forEach(closeWin)"); settle(0.3)
    call("POST", "/api/register", session="d1", kind="claude", name="助手丙")
    call("POST", "/api/move", session="d1", room_id=desk["room_id"])
    sync()
    check("沒點職位鈕時專屬管道不浮出", not js("!!document.getElementById('deskFloat')"))
    click(*center('#outside [data-global="r"]')); settle(0.8)
    check("有未讀時職位選單的按鈕上沒有壓著別的東西（泡泡移到按鈕底下）",
          roombar_clear() and js("!!document.querySelector('.bubble.fixed')"))
    check("點職位鈕浮出專屬管道", js("!!document.querySelector('#deskFloat[data-desk-float=\"resident\"] [data-desk-room]')"))
    check("浮出的房是虛線框、顏色跟職位鈕一樣", js("""(() => { const chip = document.querySelector('#outside [data-global="r"]');
        const ps = [...document.querySelectorAll('#deskFloat polygon')];
        return ps.length > 0 && ps.every(p => p.getAttribute('stroke-dasharray') && p.getAttribute('stroke') === getComputedStyle(chip).borderTopColor); })()"""))
    check("浮出的房照一般房顯示房名和負責人", all(t in (js("document.querySelector('#deskFloat').textContent") or "") for t in ("專屬管道", desk["room_id"], js("OWNER()"))))
    check("浮出的房裡看得到成員", js("!!document.querySelector('#deskFloat [data-desk-room] .dot[data-session=\"d1\"]')"))
    check("浮出的房不蓋住職位鈕、底下按鈕和其他房間", js("""(() => { const f = document.querySelector('#deskFloat [data-desk-room]').getBoundingClientRect();
        const over = n => { const b = n.getBoundingClientRect(); return b.width && f.left < b.right && f.right > b.left && f.top < b.bottom && f.bottom > b.top; };
        return [...document.querySelectorAll('#svg [data-room], #outside .gchip, #roombar')].filter(over).length; })()""") == 0)
    check("專屬管道還是不畫在地圖上", js("document.querySelectorAll('#svg [data-room]').length") == 2)
    shot("常駐浮出專屬管道")
    click(*center('#deskFloat .dot[data-session="d1"] circle')); settle(0.6)
    check("點浮出房裡的成員有選單", "助手丙" in (js("document.querySelector('.pop .name') && document.querySelector('.pop .name').textContent") or "")
          and all(t in (js("[...document.querySelectorAll('.pop .acts button')].map(b => b.textContent).join('|')") or "") for t in ("改名", "更多")))
    shot("浮出房的成員選單")
    key("Escape"); settle(0.4)
    lab = center('#deskFloat .room-label'); x0 = js("floatScreen()[0]")
    dx = -10 if x0 >= 16 else 10  # 在原本空位內微調，拖到房間的情形另測
    drag(lab, (lab[0] + dx, lab[1] + 30))
    check("拖房名搬浮出的房（不動地圖上的房）", abs(js("floatScreen()[0]") - x0 - dx) < 2 and js("!!store.get('deskFloat:resident', null)")
          and call("GET", "/api/overview")["rooms"] and not next(r for r in call("GET", "/api/overview")["rooms"] if r["room_id"] == desk["room_id"]).get("pos"))
    # 拖過的位置：收起後地圖移到讓某間房落在那個位置，再打開不能沿用（會擋房），改放空處；記著的位置不被改掉
    view0 = js("JSON.stringify(S.view)")
    kept = js("store.get('deskFloat:resident', null)")
    click(*center('#outside [data-global="r"]')); settle(0.8)
    js(f"""(() => {{ const b = document.querySelector('#svg [data-room="{r2}"] polygon').getBoundingClientRect();
        S.view.x += {kept[0]} + 60 - b.left; S.view.y += {kept[1]} + 60 - b.top; applyView(); }})()"""); settle(0.5)
    check("（重現）收起後地圖把房移到拖過的位置：那裡現在會擋房", js(f"""(() => {{ const b = document.querySelector('#svg [data-room="{r2}"] polygon').getBoundingClientRect();
            return {kept[0]} < b.right && {kept[0]} + 290 > b.left && {kept[1]} < b.bottom && {kept[1]} + 330 > b.top; }})()"""))
    click(*center('#outside [data-global="r"]')); settle(0.8)
    check("拖過→收起→地圖變化後再打開：不沿用會擋房的位置，浮出的房不擋房", js(float_hits) == 0)
    check("改放空處時記著的拖過位置不被改掉", js("store.get('deskFloat:resident', null)") == kept)
    shot("收起再開不擋房")
    # 拖地圖把一般房移到虛線房原本的位置，兩間房應該一起走。
    start = js("""(() => { const s = document.getElementById('stage').getBoundingClientRect();
        for (let y = s.top + 20; y < s.bottom - 20; y += 12) for (let x = s.left + 20; x < s.right - 20; x += 12) {
          const t = document.elementFromPoint(x, y);
          if (t && (t.id === 'stage' || t.id === 'svg' || t.id === 'world')) return [x, y]; } return null; })()""")
    delta = js(f"""(() => {{ const f = document.querySelector('#deskFloat [data-desk-room]').getBoundingClientRect();
        const b = document.querySelector('#svg [data-room="{r2}"] polygon').getBoundingClientRect();
        return [f.left + f.width / 2 - (b.left + b.width / 2), f.top + f.height / 2 - (b.top + b.height / 2)]; }})()""")
    x_before = js("floatScreen()")
    drag(start, (start[0] + delta[0], start[1] + delta[1])); settle(0.8)
    check("（重現）拖地圖真的動了地圖、讓房落到浮出的房原本的位置", js(f"""(() => {{ const b = document.querySelector('#svg [data-room="{r2}"] polygon').getBoundingClientRect();
        const [x, y, k] = {x_before}; return x < b.right && x + 290 * k > b.left && y < b.bottom && y + 330 * k > b.top; }})()"""))
    check("拖地圖後虛線房跟著移動且不擋房", js(float_hits) == 0 and js(f"""(() => {{
        const f = $('deskFloat').getBoundingClientRect(), [x, y] = {x_before}, [dx, dy] = {delta};
        return Math.abs(f.left - x - dx) < 1 && Math.abs(f.top - y - dy) < 1; }})()"""))
    shot("拖地圖後虛線房跟著走")
    js(f"S.view = {view0}; applyView()"); settle(0.5)
    js("store.set('deskFloat:resident', null)")
    js("document.getElementById('roomManage').click()"); settle(0.5)
    js("document.querySelector('#roleSettings [data-perms=\"resident\"]').click()"); settle(0.5)
    items = js("[...document.querySelectorAll('.menu-pop button')].map(b => b.textContent)") or []
    check("管理面板的職位有「權限」：三個開關", len(items) == 3 and all(any(k in t for t in items) for k in ("允許改檔", "允許開成員", "允許跨房傳訊")))
    shot("常駐權限選單")
    js("[...document.querySelectorAll('.menu-pop button')].find(b => b.textContent.includes('允許改檔')).click()"); settle(1.0)
    check("網頁上切換「允許改檔」存到核心", call("GET", "/api/overview")["role_perms"]["resident"]["edit"] is True)
    call("POST", "/api/role_perms", kind="resident", perms={"edit": False})
    # 浮出的專屬管道裡的成員：按住拖進一般房間就移過去，拖的時候不反白字
    b2 = js(f"""(() => {{ const p = document.querySelector('#svg [data-room="{r2}"] polygon').getBoundingClientRect();
        return [p.left + p.width / 2, p.top + p.height / 2]; }})()""")
    js("getSelection().removeAllRanges()")
    drag(center('#deskFloat .dot[data-session="d1"] circle'), b2); sync()
    check("從浮出的專屬管道把成員拖進一般房間", next(x for x in call("GET", "/api/overview")["agents"] if x["session"] == "d1")["room_id"] == r2
          and js("getSelection().toString()") == "")
    call("POST", "/api/move", session="d1", room_id=desk["room_id"]); sync()
    # 職位鈕本身就是那個全域角色：按住拖進房間是移房（不切模式），點一下照舊切模式
    mode0 = js("S.mode")
    js("getSelection().removeAllRanges()")
    drag(center('#outside [data-global="r"]'), b2); sync()
    check("把職位鈕（全域角色）拖進一般房間：移過去、沒反白、模式不變",
          next(x for x in call("GET", "/api/overview")["agents"] if x["session"] == "r")["room_id"] == r2
          and js("getSelection().toString()") == "" and js("S.mode") == mode0)
    check("全域角色進房後在房裡畫成小球", js(f"!!document.querySelector('#svg [data-room=\"{r2}\"] .dot[data-session=\"r\"]')"))
    shot("全域角色拖進房")
    js("getSelection().removeAllRanges()")
    drag(center(f'#svg [data-room="{r2}"] .dot[data-session="r"] circle'), center('#deskFloat [data-desk-room] polygon')); sync()
    check("房裡的全域角色小球拖回浮出的專屬管道", next(x for x in call("GET", "/api/overview")["agents"] if x["session"] == "r")["room_id"] == desk["room_id"]
          and js("getSelection().toString()") == "")
    call("POST", "/api/move", session="r", room_id=None); sync()
    click(*center('#outside [data-global="r"]')); settle(0.8)
    check("再點職位鈕收起浮出的房", not js("!!document.getElementById('deskFloat')"))
    ws.cdp("Emulation.setEmulatedMedia", features=[{"name": "prefers-reduced-motion", "value": "reduce"}])
    click(*center('#outside [data-global="r"]')); settle(0.8)
    check("系統設減少動態時浮出不播動畫", js("getComputedStyle(document.getElementById('deskFloat')).animationName") == "none")
    ws.cdp("Emulation.setEmulatedMedia", features=[])
    click(*center('#outside [data-global="r"]')); settle(0.8)
    call("POST", "/api/move", session="d1", room_id=None)
    # @ 別房的人：記在對方的房
    js("document.getElementById('input').focus()"); type_text("@工人A 那份怎麼樣"); key("Enter"); settle(1.5)
    check("@ 別房的人記在對方房（專案乙）", any("〔從" in (e.get("text") or "") and "@工人A 那份怎麼樣" in e.get("text", "")
                                          for e in call("GET", f"/api/rooms/{r2}/history", since=0)))


@section("開房與刪房", 7)
def _():
    moved()
    # 開房間（自製對話框）
    click(*center("#newRoom")); settle(0.6)
    check("開房間是自製對話框", js("document.querySelectorAll('.layer .dialog').length") == 1)
    type_text("專案丙"); key("Enter"); settle(1.8)
    check("開好專案丙", any(r["name"] == "專案丙" for r in call("GET", "/api/overview")["rooms"]))
    shot("開房後")
    # 刪房（空房）：自製確認框
    r3 = next(r["room_id"] for r in call("GET", "/api/overview")["rooms"] if r["name"] == "專案丙")
    js("document.getElementById('roomManage').click()"); settle(0.5)
    js("document.querySelector('#roomSettings .danger').click()"); settle(0.6)
    check("刪房要確認", "刪掉 專案丙" in (js("document.querySelector('.dialog h3') && document.querySelector('.dialog h3').textContent") or ""))
    js("[...document.querySelectorAll('.dialog button')].pop().click()"); settle(1.8)
    check("專案丙刪掉了", not any(r["room_id"] == r3 for r in call("GET", "/api/overview")["rooms"]))
    # 房號重複使用：瀏覽器記著舊房看到第 999 則，同號的新房有新訊息照樣要冒泡
    js(f"seenSeq[{json.dumps(r3)}] = 999; hiddenSeq[{json.dumps(r3)}] = 999; roomBorn[{json.dumps(r3)}] = '2000-01-01T00:00:00+00:00'")
    again = call("POST", "/api/rooms", name="同號新房")["room_id"]
    call("POST", "/api/register", session="z9", kind="claude", name="新來的")
    call("POST", "/api/move", session="z9", room_id=again)
    sync()
    call("POST", f"/api/rooms/{again}/post", text="同號新房的第一句", **{"as": "z9"}); sync()
    check("房號重複使用：開到同一號", again == r3)
    check("房號重複使用：新訊息照樣冒泡", "同號新房的第一句" in (js("[...document.querySelectorAll('.bubble')].map(b => b.innerText).join('|')") or ""))
    call("POST", "/api/move", session="z9", room_id=None)
    call("POST", f"/api/rooms/{again}/delete")
    settle(1.5)
    # 泡泡收起：再來一則訊息 → 泡泡 ✕ → 不見；選房「房間對話」叫回來
    call("POST", f"/api/rooms/{r2}/post", text="乙這邊有個問題", **{"as": "a2"}); sync()
    n = js("document.querySelectorAll('.bubble').length")
    js("document.querySelector('.bubble .x').click()"); settle(0.8)
    check("泡泡 ✕ 收起", js("document.querySelectorAll('.bubble').length") == n - 1)


@section("拖房與縮放", 8)
def _():
    moved()
    desk = call("POST", "/api/desk", session="r")["room_id"]
    call("POST", f"/api/rooms/{desk}/post", text="今天先做哪一件？"); sync()
    # 慢慢拖房間（中間會碰到每 2.5 秒的重畫）：途中不能彈回去，放下後畫面位置要等於存下的位置
    js("Object.keys(S.wins).forEach(closeWin)"); settle(0.5)

    def room_transform(rid):
        return js("document.querySelector('[data-room=" + json.dumps(rid) + "]').getAttribute('transform')")

    lab = center('[data-room="%s"] .room-label' % r2)
    before = room_transform(r2)
    mouse("mouseMoved", *lab); mouse("mousePressed", *lab)
    jumped = False
    for step in range(1, 31):
        mouse("mouseMoved", lab[0] + step * 4, lab[1] + step * 2); time.sleep(0.11)   # 慢慢拖、跨過一次 2.5 秒的更新：真的要花時間
        if step > 3 and room_transform(r2) == before:
            jumped = True
    mouse("mouseReleased", lab[0] + 120, lab[1] + 60); sync()
    check("拖房間途中沒有彈回原位", not jumped)
    pos = next(r for r in call("GET", "/api/overview")["rooms"] if r["room_id"] == r2)["pos"]
    shown = [float(v) for v in room_transform(r2)[len("translate("):-1].split(",")]
    check("放下後畫面位置＝存下的位置", all(abs(a - b) < 0.6 for a, b in zip(shown, pos)))
    # 縮放、平移
    k0 = js("S.view.k")
    ws.cdp("Input.dispatchMouseEvent", type="mouseWheel", x=700, y=450, deltaX=0, deltaY=-300); settle(0.4)
    check("滾輪放大", js("S.view.k") > k0)
    x0 = js("S.view.x"); drag([1300, 800], [1100, 700])
    check("拖空白處平移", abs(js("S.view.x") - x0 - (-200)) < 5)
    # 主持拖離 ★：卸任（先按「全部看得到」，剛才放大平移後房間可能在畫面外）
    js("Object.keys(S.wins).forEach(closeWin); document.getElementById('fit').click()"); settle(1.5)
    seat_dot = center('[data-room="%s"] [data-session="a3"] circle' % r1)
    floor = js(f"""(() => {{ const g = document.querySelector('[data-room="{r1}"]'); const p = g.querySelectorAll('polygon')[0];
        const b = p.getBoundingClientRect(); return [b.left + b.width * 0.3, b.top + b.height * 0.35]; }})()""")
    drag(seat_dot, floor)
    ov = call("GET", "/api/overview")
    check("主持拖離 ★ 就卸任", next(r for r in ov["rooms"] if r["room_id"] == r1)["owner"] == "user")
    # 專屬管道的對話叫得回來：點總管 → 房間對話
    click(*center('#outside [data-global="r"]')); settle(0.8)
    js("[...document.querySelectorAll('#roombar button')].find(b => b.textContent === '房間對話').click()"); settle(1.5)
    check("常駐模式按「房間對話」叫回對話", "今天先做哪一件？" in (js("[...document.querySelectorAll('.win .log')].map(l => l.innerText).join('|')") or ""))
    check("常駐、維修、沒進房的都在狀態列", js("document.querySelectorAll('#outside .gchip').length") == 2)
    # @ 名單：列出全部的人（包含別房的、下線的、沒進房的），可以捲動
    js("document.getElementById('input').value=''; document.getElementById('input').focus()")
    type_text("@"); js("onInput()"); settle(0.4)
    names = js("[...document.querySelectorAll('#suggest div')].map(d => d.firstChild.textContent)") or []
    check("@ 名單有全部的人", all("@" + n in names for n in ("全部", "主持甲", "工人A", "工人B", "散客", "總管", "維修")))
    key("Escape"); js("document.getElementById('input').value=''")


@section("職位指派", 14)
def _():
    # 兩個職位鈕一直在：卸任、沒人時改名稱、從上方欄指定，都有確認窗
    def bar_buttons(box="#roombar"):
        return js(f"[...document.querySelectorAll('{box} button')].map(b => b.textContent)") or []
    def press(text, box="#roombar"):
        js(f"[...document.querySelectorAll('{box} button')].find(b => b.textContent === '{text}').click()"); settle(0.6)
    def dialog_ok():
        js("document.querySelector('.dialog .row button:last-child').click()"); settle(1.5)
    js("Object.keys(S.wins).forEach(closeWin); S.mode = null; render()"); settle(0.3)
    click(*center('#outside [data-global="m"]')); settle(0.6)
    check("維修職位選單的按鈕上沒有壓著別的東西", roombar_clear())
    check("維修鈕有房間對話，管理裡有改職位、改名、卸任", "房間對話" in bar_buttons())
    shot("職位-有人當點開")
    press("管理")
    check("管理的職位一組：改職位、改名、卸任", bar_buttons("#roleSettings") == ["改職位", "改名", "卸任"])
    shot("職位-管理面板")
    press("卸任", "#roleSettings")
    shot("職位-卸任確認")
    check("卸任先跳確認窗", "卸任" in (js("document.querySelector('.dialog h3').textContent") or ""))
    dialog_ok()
    ov = call("GET", "/api/overview")
    check("卸任後沒有維修、名字改回來", "m" not in ov["globals"] and next(a for a in ov["agents"] if a["session"] == "m")["name"] == "修房")
    check("沒人當的職位鈕還在、標未指定", js("!!document.querySelector('#outside .gchip.empty[data-role=\"maintainer\"]')") and
          "未指定" in (js("document.querySelector('#outside [data-role=\"maintainer\"]').textContent") or ""))
    sync()                                           # 卸任後停在這個職位鈕上，等畫面更新
    shot("職位-未指定點開")
    check("沒人當時：指定、改職位，沒有房間對話和改名", "指定" in bar_buttons() and "改職位" in bar_buttons() and not {"房間對話", "改名"} & set(bar_buttons()))
    press("改職位")
    js("(() => { const f = document.querySelector('.dialog input'); f.value = '工具人'; })()"); dialog_ok()
    check("沒人當也能改職位名稱", call("GET", "/api/overview")["role_titles"]["maintainer"] == "工具人")
    sync()
    check("職位鈕顯示新名稱", "工具人" in (js("document.querySelector('#outside [data-role=\"maintainer\"]').textContent") or ""))
    press("指定")
    check("指定視窗寫了怎麼讓對話出現在清單", "終端機輸入 claude" in (js("document.querySelector('.dialog').innerText") or ""))
    js("[...document.querySelectorAll('.dialog .pick div')].find(d => d.textContent.startsWith('修房')).click()"); settle(0.2)
    shot("職位-指定選對話")
    dialog_ok()
    shot("職位-指定確認")
    check("指定也有確認窗", "指定為工具人" in (js("document.querySelector('.dialog h3').textContent") or ""))
    dialog_ok()
    ov = call("GET", "/api/overview")
    check("從畫面指定：當上、職位叫工具人、名字不變", ov["globals"].get("m", {}).get("alias") == "工具人" and
          next(a for a in ov["agents"] if a["session"] == "m")["name"] == "修房")
    sync()
    check("職位鈕同時顯示職位和名字", all(t in (js("document.querySelector('#outside [data-role=\"maintainer\"]').textContent") or "") for t in ("工具人", "修房")))
    shot("職位鈕")
    call("POST", "/api/role_title", kind="maintainer", title="維修"); sync()
    ov = call("GET", "/api/overview")
    check("改職位只改叫法、名字不動", ov["globals"]["m"]["alias"] == "維修" and next(a for a in ov["agents"] if a["session"] == "m")["name"] == "修房")
    js("S.mode = null; render()")


@section("多選搬房與相接", 6)
def _():
    # Shift＋左鍵選兩間，拖其中一間整組一起搬
    js("Object.keys(S.wins).forEach(closeWin); S.mode = null; document.getElementById('fit').click()"); settle(1.5)
    def top_of(rid):
        return js(f"""(() => {{ const g = document.querySelector('[data-room="{rid}"]'); const ps = g.querySelectorAll('polygon'); const p = ps[ps.length - 1];
            const b = p.getBoundingClientRect(); return [b.left + b.width / 2, b.top + b.height * 0.3]; }})()""")
    pos0 = {rid: js(f"roomPos(S.ov.rooms.find(r => r.room_id === '{rid}'), rooms().findIndex(r => r.room_id === '{rid}'))") for rid in (r1, r2)}
    t1 = top_of(r1); mouse("mouseMoved", *t1, 8); mouse("mousePressed", *t1, 8); mouse("mouseReleased", *t1, 8); settle(0.5)
    check("Shift 點一間：加進多選", js("S.multi.size") == 0 and js("S.sel") == r1 or js("S.multi.has('%s')" % r1))
    t2 = top_of(r2); drag(t2, [t2[0] + 80, t2[1] + 40], 8); sync()
    pos1 = {r["room_id"]: r.get("pos") for r in call("GET", "/api/overview")["rooms"]}
    moved = [round(pos1[rid][0] - pos0[rid][0]) for rid in (r1, r2)] + [round(pos1[rid][1] - pos0[rid][1]) for rid in (r1, r2)]
    check("Shift 選兩間一起拖", moved[0] == moved[1] != 0 and moved[2] == moved[3] != 0)
    click(1300, 720); settle(0.5)
    check("點空白處取消多選", js("S.multi.size") == 0)
    # 拖到別間旁邊會吸上去：兩間接上、共用白板（各自只改自己的）
    call("PUT", f"/api/rooms/{r1}/whiteboard", text="甲的規矩")
    ov = call("GET", "/api/overview"); p1 = next(r for r in ov["rooms"] if r["room_id"] == r1)["pos"]
    p2 = next(r for r in ov["rooms"] if r["room_id"] == r2)["pos"]
    kk = js("S.view.k"); a = center(f'[data-room="{r2}"] polygon[style*="pointer"]')
    want = [p1[0] + 150 * 0.866 + 25, p1[1] + 75 - 20]                        # 差一點點也會吸過去
    drag(a, [a[0] + (want[0] - p2[0]) * kk, a[1] + (want[1] - p2[1]) * kk]); sync()
    ov = call("GET", "/api/overview")
    check("拖近就吸上去、兩間接上", r2 in next(r for r in ov["rooms"] if r["room_id"] == r1).get("neighbors", {}))
    check("接上的房標出共用白板", js(f"!!document.querySelector('[data-linked=\"{r2}\"]')"))
    shot("吸上去的兩間")
    js("showBoard('%s'), 0" % r2); settle(0.8)
    check("白板框列出隔壁的白板", "甲的規矩" in (js("document.querySelector('.dialog .board-near') && document.querySelector('.dialog .board-near').innerText") or ""))
    shot("接上的房")
    key("Escape"); settle(0.4)


@section("下線與白板", 14)
def _():
    moved()
    # 下線的人：狀態列有「下線 N」，打開整理、收起來
    call("POST", "/api/register", session="a5", kind="codex", name="閒人")
    call("POST", "/api/off", session="a5", on=1); sync()
    check("狀態列出現下線整理", "下線" in (js("document.querySelector('[data-tidy]') && document.querySelector('[data-tidy]').textContent") or ""))
    click(*center('[data-tidy]')); settle(0.6)
    check("整理區列出閒人", js("!!document.querySelector('.tidy-pop [data-session=\"a5\"]')"))
    # 判官建議收起：畫面上排在最上面、寫出依據（判官的結果在測試裡直接塞進總覽）
    js("awayLists.get('').list.find(a => a.session === 'a5').shelve_hint = {suggest: true, done: 0.9, pending: 0.1, why: '交件了'}; S.tidyFill()")
    check("整理區列出判官建議收起", "交件了" in (js("document.querySelector('.tidy-row.hinted') && document.querySelector('.tidy-row.hinted').innerText") or ""))
    js("document.head.append(Object.assign(document.createElement('style'), {id: 'short', textContent: '.tidy-list{max-height:40px !important}'}))")
    js("document.querySelector('.tidy-list').scrollTop = 20"); js("S.tidyFill()")
    check("整理區更新時不跳回最上面", js("document.querySelector('.tidy-list').scrollTop") > 0)
    js("document.getElementById('short').remove()")
    # 搜尋、篩選：打字只留符合的，打字中更新也不會把輸入框洗掉
    js("{ const i = document.querySelector('.tidy-tools input'); i.focus() }"); type_text("沒這個人"); settle(0.4)
    check("下線搜尋：不符合就不列", not js("!!document.querySelector('.tidy-pop [data-session=\"a5\"]')") and "符合 0" in (js("document.querySelector('.tidy-pop').innerText") or ""))
    js("S.tidyFill()")
    check("下線搜尋：更新時輸入框還在、字還在", js("document.activeElement === document.querySelector('.tidy-tools input')") and js("document.querySelector('.tidy-tools input').value") == "沒這個人")
    js("{ const i = document.querySelector('.tidy-tools input'); i.value = '閒'; i.dispatchEvent(new Event('input')) }"); settle(0.3)
    check("下線搜尋：名字找得到", js("!!document.querySelector('.tidy-pop [data-session=\"a5\"]')"))
    js("{ const k = document.querySelectorAll('.tidy-tools select')[0]; k.value = 'claude'; k.dispatchEvent(new Event('change')) }"); settle(0.3)
    check("下線篩選：只看 Claude 時 Codex 的閒人不列", not js("!!document.querySelector('.tidy-pop [data-session=\"a5\"]')"))
    js("{ const k = document.querySelectorAll('.tidy-tools select')[0]; k.value = 'all'; k.dispatchEvent(new Event('change')); const i = document.querySelector('.tidy-tools input'); i.value = ''; i.dispatchEvent(new Event('input')) }"); settle(0.3)
    shot("下線整理")
    js("[...document.querySelectorAll('.tidy-pop [data-session=\"a5\"] button')].find(b => b.textContent === '收起來').click()"); settle(1.5)
    check("收起來", next(a for a in call("GET", "/api/overview")["agents"] if a["session"] == "a5")["shelved"])
    key("Escape"); settle(0.4)
    # 負責人暫時去別間、房裡剩下的都下線：那間還有人顧，不算全部下線
    js("{ const r = {room_id: 'Rx', name: '顧著的', owner: 'a1', members: [{session: 'zz', name: '下線的', off: {at: 1}}]}; window.__abandoned = roomAbandoned(r) }")
    check("負責人在別間、還在線：不問刪房", js("window.__abandoned") is False)
    # 房裡的人全部下線：跳確認框，按了就移出並刪房
    for m in call("GET", f"/api/rooms/{r2}")["members"]:
        call("POST", "/api/off", session=m["session"], on=1)
    sync()
    check("全部下線就跳確認框", "都下線了" in (js("document.querySelector('.dialog h3') && document.querySelector('.dialog h3').textContent") or ""))
    shot("全部下線確認框")
    js("[...document.querySelectorAll('.dialog button')].find(b => b.textContent === '移出並刪房').click()"); settle(1.8)
    check("確認後移出並刪房", all(r["room_id"] != r2 for r in call("GET", "/api/overview")["rooms"]))
    js("showBoard('%s'), 0" % r1); settle(0.8)
    check("白板框可以編輯", js("!!document.querySelector('.dialog textarea.board-edit')"))
    js("document.querySelector('.dialog textarea').value = '規矩：先讀再做'; [...document.querySelectorAll('.dialog button')].pop().click()"); settle(1.2)
    check("白板存檔寫回核心", call("GET", "/api/rooms/%s/whiteboard" % r1) == "規矩：先讀再做")


def check_away(mobile):
    """總覽只帶下線的人數：點名單、搜尋、@、對話裡的名字用到時才拿，拿到的跟以前一樣齊。"""
    side = "手機" if mobile else "電腦"
    device(mobile)
    # 進房、說過話之後下線的一批人；另一間房也有一個（@ 他要送去他那間）
    for i in range(12):
        call("POST", "/api/register", session=f"g{i}", kind="claude", name=f"收工{i}")
        call("POST", "/api/move", session=f"g{i}", room_id=r1 if i else r2, **{"as": f"g{i}"})
    call("POST", f"/api/rooms/{r1}/post", text="第三章對完了", **{"as": "g3"})
    call("POST", f"/api/rooms/{r1}/post", text="@收工4 圖說交給你", **{"as": "a1"})
    for i in range(12):
        call("POST", "/api/off", session=f"g{i}", on=1)
    js("""(() => { window.__off = []; const inner = window.fetch;
        window.fetch = (u, o) => { if (String(u).startsWith('/api/offline')) window.__off.push(String(u)); return inner(u, o); }; })()""")
    sync()
    asked = lambda: js("window.__off.length")
    check(side + "下線：總覽只有人數，沒去拿名單", js(f"S.ov.away.n === 12 && roomOf('{r1}').away.n === 11 && !S.ov.agents.some(a => a.session === 'g3')") and asked() == 0)
    check(side + "下線：頂列寫得出幾個", "下線 12" in (js("document.querySelector('[data-tidy]').textContent") or ""))
    if mobile:
        js("document.body.classList.contains('mobileMap') || $('mobileMap')?.click()"); settle()
    pile = f"[data-room='{r1}'] .pile"
    if js(f"!!document.querySelector(\"{pile}\")"):
        check(side + "下線：房裡那疊的數字", js(f"document.querySelector(\"{pile} .pile-n\").textContent") == "下線 11")
    js(f"goneMenu(roomOf('{r1}'), 60, 200)")
    shot(side + "下線名單-讀取中"); until("document.querySelectorAll('.pop [data-dm]').length === 11")
    check(side + "下線：點開那疊才拿這一間的名單，11 個都有按鈕", js("[...document.querySelectorAll('.pop [data-dm]')].length") == 11
          and js("window.__off.length === 1 && window.__off[0].includes('room=')"))
    shot(side + "下線名單-房間那疊")
    js("closeTop()"); settle(0.3)
    # 管理面板：在線的先列，按「另 N 人下線」才列其餘
    js(f"mobileManage('{r1}')"); settle(0.3)
    check(side + "管理：先不列下線的，寫出還有幾個", js("document.querySelector('.awayMore').textContent") == "另 11 人下線"
          and not js("!!document.querySelector('.managePanel [data-member=g3]')"))
    js("document.querySelector('.awayMore').scrollIntoView()"); shot(side + "管理-另N人下線")
    js("document.querySelector('.awayMore').click()"); until("!!document.querySelector('.managePanel [data-member=g3]')")
    check(side + "管理：按了就列出來，有移房和叫回來", "叫回來" in js("document.querySelector('.managePanel [data-member=g3]').textContent")
          and "移房" in js("document.querySelector('.managePanel [data-member=g3]').textContent") and not js("!!document.querySelector('.awayMore')"))
    js("document.querySelector('.managePanel [data-member=g3]').scrollIntoView()"); shot(side + "管理-點開下線")
    js("closeTop()"); settle(0.3)
    # 全員名單：搜尋直接找得到下線的
    js(f"floorList(roomOf('{r1}'))"); settle(0.3)
    js("{ const f = document.querySelector('.mobilePanel input[type=search]'); f.value = '收工7'; f.dispatchEvent(new Event('input')) }")
    until("document.querySelector('.floor-list b')?.textContent === '收工7'")
    js("document.querySelector('.floor-list button').click()"); settle(0.4)
    check(side + "全員名單：搜尋找得到下線的，點了開他的選單", "收工7" in (js("$('memberMenu')?.textContent") or ""))
    js("closeTop()"); settle(0.3)
    # 對話：下線的發言人、被叫醒的人名字都在，點得開
    js(f"openWin('{r1}')"); until("!!document.querySelector('.win .meta [data-who=g3]') && !!document.querySelector('.win .wake [data-who=g4]')")
    check(side + "對話：下線的人名字點得開、叫醒名單寫名字", js("document.querySelector('.win .meta [data-who=g3]')?.textContent") == "收工3"
          and js("document.querySelector('.win .wake [data-who=g4]')?.textContent") == "收工4")
    # @ 名單：本房下線的排在本房在線的後面；選別房下線的，訊息送去他那間
    box = "#input" if mobile else ".win .wform textarea"
    js(f"document.querySelector('{box}').value = ''; document.querySelector('{box}').focus()"); type_text("@收工")
    until("document.querySelectorAll('#suggest div').length === 12")
    check(side + "@：下線的人都在名單裡", js("[...document.querySelectorAll('#suggest div')].filter(d => d.textContent.includes('・下線')).length") == 12)
    shot(side + "@名單-下線的人")
    js("hideSuggest()"); js(f"document.querySelector('{box}').value = ''")
    js(f"deliver('{r1}', '@收工0 明天接著做').then(() => 1)")
    last = lambda rid: call("GET", f"/api/rooms/{rid}/history", limit=5)
    check(side + "@：別房下線的人，訊息送到他那間", any("明天接著做" in (e.get("text") or "") for e in last(r2))
          and not any("明天接著做" in (e.get("text") or "") for e in last(r1)))
    # 換主持、指定職位的選單也列得到
    js(f"mobileOwner(roomOf('{r1}')), 0"); until("!!document.querySelector('.dialog select')")
    check(side + "換主持：選單有下線的人", "收工5" in (js("document.querySelector('.dialog').textContent") or ""))
    key("Escape"); settle(0.4)
    # 整理面板；指紋沒變就不重拿，有人回來就更新
    js("tidyPanel()"); until("!!document.querySelector('.tidy-pop [data-session=g3]')")
    check(side + "整理：12 個都在", js("document.querySelectorAll('.tidy-pop .tidy-row').length") == 12)
    shot(side + "整理面板")
    n = asked(); sync(); same = asked() == n
    call("POST", "/api/off", session="g3", on=0); sync(); until("!document.querySelector('.tidy-pop [data-session=g3]')")
    check(side + "整理：沒變就不重拿，有人回來就更新", same and js("document.querySelectorAll('.tidy-pop .tidy-row').length") == 11)
    js("closeTop()"); settle(0.3)
    # 名單讀不到：說得出來，不當成沒有人
    js("window.__real = window.api; window.fetch = (f => (u, o) => String(u).startsWith('/api/offline') ? Promise.resolve(new Response('{', {status: 200})) : f(u, o))(window.fetch); awayLists.clear()")
    js(f"goneMenu(roomOf('{r1}'), 60, 200)"); settle(0.5)
    check(side + "名單讀不到會寫出來", "下線的人讀不到" in (js("[...document.querySelectorAll('.pop')].pop().textContent") or ""))
    js("closeTop()")


section("下線名單（電腦）", 14)(lambda: check_away(False))
section("下線名單（手機）", 14)(lambda: check_away(True))


@section("長對話與附件", 6)
def _():
    # 長的對話：打開就停在最新那則，更早的往上捲才拿
    # 內容照一般工作房會出現的對話編（截圖會被拿來看，不要放「灌水」這種字）：主持派工、成員回報、互相確認
    lines = [("a1", "@工人A 第 {n} 章的譯稿先對一次術語表，有出入的列在白板"),
             ("a2", "@主持甲 第 {n} 章對完了，改了 3 個術語，清單貼在白板最下面"),
             ("a3", "@主持甲 第 {n} 章的圖說我重排了，檔案放在房間資料夾"),
             ("a1", "@工人B 第 {n} 章圖說收到，版面再對一下頁碼"),
             ("a2", "第 {n} 章有一句原文看不太懂，我先標問號，等主持看")]
    here = {m["session"] for m in call("GET", f"/api/rooms/{r1}")["members"]}       # 前面的測試會把人移走：不在房裡的改由使用者說
    for k in range(320):
        who, text = lines[k % len(lines)]
        call("POST", f"/api/rooms/{r1}/post", text=text.format(n=k // len(lines) + 1), **{"as": who if who in here else "user"})
    last = lines[319 % len(lines)][1].format(n=319 // len(lines) + 1)
    js("Object.keys(S.wins).forEach(closeWin)"); settle(0.3)
    t0 = time.time(); js(f"openWin('{r1}')"); settle(1.2)
    check("長對話打開就在最下面", last in (js("document.querySelector('.win .log').lastElementChild.innerText") or "")
          and js("(() => { const l = document.querySelector('.win .log'); return l.scrollTop + l.clientHeight >= l.scrollHeight - 5; })()"))
    check("上面有更早的紀錄可以拿", "更早的紀錄" in (js("document.querySelector('.win .older') && document.querySelector('.win .older').textContent") or ""))
    js("document.querySelector('.win .log').scrollTop = 0"); settle(1.5)
    check("捲到頂就補更早的", js("document.querySelectorAll('.win .log .msg').length") > 160)
    js("Object.keys(S.wins).forEach(closeWin)"); settle(0.3)

    # 附件：貼上的截圖跟訊息一起送，對話視窗裡看得到縮圖
    js(f"S.sel = '{r1}'; S.mode = null; render()")
    js("addFiles([new File([Uint8Array.from(atob('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='), c => c.charCodeAt(0))], 'image.png', {type: 'image/png'})])")
    settle(0.4)
    check("貼上的截圖先列在輸入框上方", js("document.querySelectorAll('#attach .chip img').length") == 1)
    js("document.getElementById('input').value = '看這張'; send()"); sync()
    hist = call("GET", f"/api/rooms/{r1}/history", before=10**9)
    check("截圖跟訊息一起送出", any(e.get("files") and e.get("text") == "看這張" for e in hist))
    js(f"openWin('{r1}')"); settle(1.5)
    check("對話視窗裡有縮圖", js("(() => { const i = document.querySelector('.win .msg .att img'); return !!i && i.complete && i.naturalWidth > 0; })()"))
    shot("附件")
    js("Object.keys(S.wins).forEach(closeWin)"); settle(0.3)


@section("多選與隱藏的房", 48)
def _():
    # 多選：Ctrl＋點加選、Ctrl＋拖框選；選好的可以接在一起、一起刪
    ra = call("POST", "/api/rooms", name="多選甲")["room_id"]
    rb = call("POST", "/api/rooms", name="多選乙")["room_id"]
    call("POST", f"/api/rooms/{ra}/pos", x=1400, y=80); call("POST", f"/api/rooms/{rb}/pos", x=1900, y=80)
    js("setMulti([])"); sync(); js("fitAll()"); settle(0.6)
    pa, pb = (js(f"""(() => {{ const b = document.querySelector('#svg [data-room="{x}"] polygon:last-of-type').getBoundingClientRect();
        return [b.left + b.width / 2, b.top + b.height / 2]; }})()""") for x in (ra, rb))
    mouse("mousePressed", *pa, 2); mouse("mouseReleased", *pa, 2); settle(0.4)
    mouse("mousePressed", *pb, 2); mouse("mouseReleased", *pb, 2); settle(0.6)
    check("Ctrl＋點加選兩間", sorted(js("[...S.multi]") or []) == sorted([ra, rb]))
    js("setMulti([])"); settle(0.4)
    # 從兩間房外圍的空白處框（起點要落在空白的舞台上，不能點在房間或上方工具列）
    lo = (min(pa[0], pb[0]) - 60, max(60, min(pa[1], pb[1]) - 60)); hi = (max(pa[0], pb[0]) + 60, max(pa[1], pb[1]) + 60)
    drag(lo, hi, 2); settle(0.6)
    check("Ctrl＋拖框選", {ra, rb} <= set(js("[...S.multi]") or []))
    js(f"setMulti(['{ra}', '{rb}'])"); settle(0.4)
    shot("多選")
    js("[...document.querySelectorAll('#roombar button')].find(b => b.textContent === '接在一起').click()"); sync()
    check("接在一起就共用白板", rb in (call("GET", f"/api/rooms/{ra}/neighbors") and [n["room_id"] for n in call("GET", f"/api/rooms/{ra}/neighbors")]))
    # 只選一間，按「連同相連的」：整串接在一起的房都選起來（用真的滑鼠點）
    js("setMulti([])"); sync()
    pa = js(f"""(() => {{ const b = document.querySelector('#svg [data-room="{ra}"] polygon:last-of-type').getBoundingClientRect();
        return [b.left + b.width / 2, b.top + b.height / 2]; }})()""")
    click(*pa); settle(0.6)
    check("點一間：選了那一間", js("S.sel") == ra)
    def set_hops(panel, rid, limit):
        pos = center(f'{panel} [data-hops="{rid}"]')
        if not pos:
            return False
        click(*pos); settle()
        if not js("document.querySelector('.dialog h3')?.textContent === '互相 @ 上限'"):
            return False
        js("document.querySelector('.dialog input').select()")
        type_text(str(limit))
        click(*center(".dialog .row button:last-child")); sync()
        return call("GET", f"/api/rooms/{rid}").get("max_hops") == limit

    shot("電腦房間功能列")
    manage = lambda: (js("document.getElementById('roomManage').click()"), settle(0.5))
    manage()
    check("電腦：選房後從管理面板設定互相 @ 上限", js("innerWidth") == 1400 and set_hops("#roomSettings", ra, 17))
    manage()
    btn = js("""(() => { const b = [...document.querySelectorAll('#roomSettings button')].find(b => b.textContent === '連同相連的');
        if (!b) return null; const r = b.getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2]; })()""")
    check("有「連同相連的」", bool(btn))
    if btn:
        click(*btn); settle(0.8)
        shot("相連後")
        check("按「連同相連的」選起整組", sorted(js("[...S.multi]") or []) == sorted([ra, rb]))
    # 工具把關：一顆按鈕，點開才是關／觀察／開
    js(f"S.multi.clear(); S.sel = '{ra}'; render()"); settle(0.5)
    manage()
    gb = js("document.querySelector('#roomSettings [data-gate]')?.textContent")
    check("工具把關是一顆按鈕、寫出現在的模式", gb == "工具把關：關 ▾")
    js("document.querySelector('#roomSettings [data-gate]').click()"); settle(0.4)
    check("點開工具把關有三個選項", js("document.querySelectorAll('.menu-pop button').length") == 3)
    shot("工具把關")
    js("[...document.querySelectorAll('.menu-pop button')].find(b => b.textContent.startsWith('觀察')).click()"); settle(1.5)
    check("選觀察就切過去", next(r for r in call("GET", "/api/overview")["rooms"] if r["room_id"] == ra).get("gate") == "observe")
    call("POST", f"/api/rooms/{ra}/gate", mode="off")
    # 隱藏只是不畫（照常運作）；暫停另外分；隱藏列表上面運作中、下面暫停中
    room = lambda: next(r for r in call("GET", "/api/overview")["rooms"] if r["room_id"] == ra)
    acts = lambda: js("[...document.querySelectorAll('.hid-acts button')].map(b => b.textContent.split('：')[0])")
    group = lambda: js(f"""(() => {{ let g = null; for (const n of document.querySelectorAll('.hid-list > *')) {{
        if (n.classList.contains('hid-h')) g = n.textContent.split('（')[0];
        if (n.dataset && n.dataset.hiddenRoom === '{ra}') return g; }} return null; }})()""")
    js(f"S.multi.clear(); S.sel = '{ra}'; render()"); settle(0.4)
    js("[...document.querySelectorAll('#roombar button')].find(b => b.textContent === '隱藏').click()"); sync()
    check("隱藏後圖上不畫", not js(f"!!document.querySelector('#svg [data-room=\"{ra}\"]')"))
    check("隱藏記在核心、沒有暫停", bool(room().get("hidden")) and not room().get("paused"))
    check("左上寫出隱藏的房間數", "隱藏的房間 1" in (js("document.getElementById('hiddenRooms').textContent") or ""))
    click(*center("#hiddenRooms")); settle(0.6)
    check("隱藏的房間選單列出那間", js(f"!!document.querySelector('[data-hidden-room=\"{ra}\"]')"))
    check("選單裡是那間房的縮圖（同一套畫法）", js("document.querySelectorAll('[data-hidden-room=" + json.dumps(ra) + "] .hid-thumb polygon').length") >= 5)
    check("照常運作的排在上面那組", group() == "照常運作")
    js(f"document.querySelector('[data-hidden-room=\"{ra}\"]').click()"); settle(0.4)
    check("上面那組的操作：房間對話、改名、工具把關、互相 @ 上限、暫停▾、刪除", acts() == ["房間對話", "改名", "工具把關", "互相 @ 上限", "暫停", "▾", "刪除"])
    shot("隱藏的房間（運作中）")
    check("電腦：從隱藏的房間設定互相 @ 上限", set_hops(".hid-acts", ra, 19))
    js("[...document.querySelectorAll('.hid-acts button')].find(b => b.textContent === '暫停').click()"); sync()
    check("按暫停：核心記成暫停、還隱藏著", room().get("paused") and room().get("hidden"))
    check("暫停的移到下面那組", group() == "暫停中")
    check("電腦：下面那組的操作是啟用▾", acts()[-3:-1] == ["啟用", "▾"] and visible(".hid-acts .split-arrow"))
    check("電腦：暫停中的隱藏房也有互相 @ 上限", bool(center(f'.hid-acts [data-hops="{ra}"]')))
    shot("隱藏的房間（暫停中）")
    js(f"""fetch('/api/rooms/{ra}/post', {{method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify({{as: 'user', text: '隱藏又暫停時說話'}})}}).then(r => r.status)"""); sync()   # 從頁面送才算使用者親手說的
    check("在隱藏又暫停的房說話：恢復運作、還留在隱藏", room().get("hidden") and not room().get("paused") and group() == "照常運作")
    js(f"document.querySelector('[data-hidden-room=\"{ra}\"]').click()"); settle(0.3)
    if not acts(): js(f"document.querySelector('[data-hidden-room=\"{ra}\"]').click()"); settle(0.3)
    js("[...document.querySelectorAll('.hid-acts .split-arrow')][0].click()"); settle(0.4)
    check("上面那組的小箭頭是「顯示」", js("[...document.querySelectorAll('.menu-pop button')].map(b => b.firstChild.textContent)") == ["顯示"])
    js("document.querySelector('.menu-pop button').click()"); sync()
    check("按顯示：畫回圖上", js(f"!!document.querySelector('#svg [data-room=\"{ra}\"]')") and not room().get("hidden"))
    key("Escape"); settle(0.3)
    js(f"S.multi.clear(); S.sel = '{ra}'; render()"); settle(0.4)
    js("document.querySelector('#roombar .split-arrow').click()"); settle(0.4)
    check("圖上房間的小箭頭是「隱藏並暫停」", js("[...document.querySelectorAll('.menu-pop button')].map(b => b.firstChild.textContent)") == ["隱藏並暫停"])
    js("document.querySelector('.menu-pop button').click()"); sync()
    check("隱藏並暫停", room().get("hidden") and room().get("paused"))
    call("POST", "/api/register", session="hid-x", kind="codex", name="藏工")
    call("POST", "/api/move", session="hid-x", room_id=ra)
    call("POST", f"/api/rooms/{ra}/post", text="隱藏時有新訊息", **{"as": "hid-x"}); sync()
    check("隱藏的房有新訊息：左上按鈕標新、不變紅", "新" in (js("document.getElementById('hiddenRooms').textContent") or "")
          and not js("document.getElementById('hiddenRooms').classList.contains('lit')"))
    call("POST", "/api/move", session="hid-x", room_id=None)
    js("S.hidOpen = null"); click(*center("#hiddenRooms")); settle(0.6)
    js(f"document.querySelector('[data-hidden-room=\"{ra}\"]').click()"); settle(0.3)
    shot("隱藏的房有事")
    js("[...document.querySelectorAll('.hid-acts .split-arrow')][0].click()"); settle(0.4)
    check("下面那組的小箭頭是「啟用並顯示」", js("[...document.querySelectorAll('.menu-pop button')].map(b => b.firstChild.textContent)") == ["啟用並顯示"])
    js("document.querySelector('.menu-pop button').click()"); sync()
    check("按啟用並顯示：畫回圖上、恢復運作", js(f"!!document.querySelector('#svg [data-room=\"{ra}\"]')") and not room().get("hidden") and not room().get("paused"))
    key("Escape"); settle(0.3)
    # 待處理提醒：圖上方塊下面寫種類和數量；對話視窗上方列每一條，可以按知道了
    call("POST", "/api/move", session="hid-x", room_id=ra)
    call("POST", "/api/delivery", session="hid-x", action="unavailable", detail="額度用完了，這一批留著", light=True, **{"as": "hid-x"})
    call("POST", "/api/delivery", session="hid-x", action="desktop_closed", detail="視窗沒接起來", light=True, **{"as": "hid-x"})
    sync()
    note = js(f"(document.querySelector('#svg [data-room=\"{ra}\"] .room-note') || {{}}).textContent")
    check("圖上寫出待處理的種類和數量", note == "● 待處理：送不到 2")
    js(f"document.querySelector('#svg [data-room=\"{ra}\"] .room-note').dispatchEvent(new PointerEvent('pointerdown', {{bubbles: true}}))"); sync()
    rows = js(f"[...S.wins['{ra}'].notes.querySelectorAll('.nr .k')].map(n => n.textContent)")
    check("點那行打開對話、上面列出每一條", rows == ["送不到", "送不到"])
    shot("對話視窗上方的提醒")
    check_notes_clamp("電腦", ra)
    sync()
    js(f"[...S.wins['{ra}'].notes.querySelectorAll('.nr button')][0].click()"); sync()
    check("按一條知道了：少一條、圖上跟著變", js(f"S.wins['{ra}'].notes.querySelectorAll('.nr').length") == 1
          and js(f"(document.querySelector('#svg [data-room=\"{ra}\"] .room-note') || {{}}).textContent") == "● 待處理：送不到 1")
    call("POST", "/api/delivery", session="hid-x", action="start", detail="送了 1 則", **{"as": "hid-x"}); sync()
    check("之後送到了：提醒自己關掉、圖上那行消失", not js(f"!!document.querySelector('#svg [data-room=\"{ra}\"] .room-note')"))
    check("視窗上方那塊也自己收起來", js(f"S.wins['{ra}'].notes.style.display") == "none")
    js("Object.keys(S.wins).forEach(closeWin)"); settle(0.3)
    call("POST", "/api/move", session="hid-x", room_id=None)
    # 對話視窗底下的輸入框：直接在這間說話
    js(f"openWin('{ra}')"); settle(1.5)
    js(f"S.wins['{ra}'].el.querySelector('.wform textarea').focus()")
    type_text("從視窗送的"); key("Enter"); settle(1.5)
    check("視窗輸入框送進那間", any(e.get("text") == "從視窗送的" for e in call("GET", f"/api/rooms/{ra}/history", before=10**9)))
    check("送出後輸入框清空", js(f"S.wins['{ra}'].el.querySelector('.wform textarea').value") == "")
    shot("視窗輸入框")
    js("Object.keys(S.wins).forEach(closeWin)"); settle(0.3)
    js(f"setMulti(['{ra}', '{rb}'])"); settle(0.4)
    js("[...document.querySelectorAll('#roombar button')].find(b => b.textContent === '刪除').click()"); settle(0.6)
    js("[...document.querySelectorAll('.dialog button')].find(b => b.textContent === '刪除').click()"); sync()
    left = {r["room_id"] for r in call("GET", "/api/overview")["rooms"]}
    check("一起刪掉", ra not in left and rb not in left)


@section("本機工具", 22)
def _():
    # 本機工具：右側小球，點兩下開窄窗，拖到房間上就接上
    kit = call("POST", "/api/tools", name="測試儀表板", category="dashboard", url=BASE + "/")
    sync()
    check("工具小球出現在右側", js(f"(() => {{ const b = document.querySelector('[data-tool=\"{kit['id']}\"]'); return !!b && b.getBoundingClientRect().left > innerWidth - 120; }})()"))
    bx, by = center(f'[data-tool="{kit["id"]}"] .orb')
    click(bx, by); time.sleep(0.08); click(bx, by); settle(1.2)
    check("點兩下開窄窗", js("getComputedStyle(document.getElementById('toolpane')).display") == "flex"
          and js("!!document.querySelector('#toolpane iframe')"))
    shot("工具窄窗")
    key("Escape"); settle(0.5)
    check("Esc 關窄窗", js("getComputedStyle(document.getElementById('toolpane')).display") == "none")
    top1 = js(f"""(() => {{ const g = document.querySelector('[data-room="{r1}"]'); const ps = g.querySelectorAll('polygon'); const p = ps[ps.length - 1];
        const b = p.getBoundingClientRect(); return [b.left + b.width / 2, b.top + b.height * 0.5]; }})()""")
    drag((bx, by), tuple(top1)); settle(1.5)
    linked = next(t for t in call("GET", "/api/tools") if t["id"] == kit["id"])["rooms"]
    check("拖到房間上就接上", linked == [r1])
    check("房間底下列出接上的工具", js(f"!!document.querySelector('[data-room-tool=\"{kit['id']}\"]')"))
    check("房裡記一筆接上工具", any(e["type"] == "tool_linked" for e in call("GET", f"/api/rooms/{r1}/history", before=10**9)))
    # 工具一多：右側欄可以上下捲，「＋ 加工具」不蓋住任何一顆
    many = [call("POST", "/api/tools", name=f"多{i}", category="dashboard", url=BASE + "/")["id"] for i in range(12)]
    sync(); settle(0.6)
    check("工具多了右側欄可以捲", js("(() => { const c = document.querySelector('.tool-col'); return c.scrollHeight > c.clientHeight + 20; })()"))
    js("document.querySelector('.tool-col').scrollTop = 0"); settle(0.2)
    bx, by = center(f'[data-tool="{many[0]}"] .orb')
    mouse("mouseMoved", bx, by); ws.cdp("Input.dispatchMouseEvent", type="mouseWheel", x=bx, y=by, deltaX=0, deltaY=400); settle(0.4)
    check("在小球上滾滾輪就捲這一欄", js("document.querySelector('.tool-col').scrollTop") > 50)
    js("document.querySelector('.tool-col').scrollTop = 1e6"); settle(0.3)
    check("捲到底看得到最後一顆，在輸入列上面", js(f"""(() => {{ const b = document.querySelector('[data-tool="{many[-1]}"]').getBoundingClientRect();
        return b.bottom <= document.getElementById('bar').getBoundingClientRect().top && b.top >= 0; }})()"""))
    check("加工具不蓋住任何一顆小球", js("""(() => { const a = document.querySelector('#tooldock > .tool-ball:not([data-tool])').getBoundingClientRect();
        const col = document.querySelector('.tool-col').getBoundingClientRect();
        return [...document.querySelectorAll('.tool-col .tool-ball')].every(b => { const r = b.getBoundingClientRect();
          const shown = Math.min(r.bottom, col.bottom) - Math.max(r.top, col.top) > 0; return !shown || r.bottom <= a.top || r.top >= a.bottom; }); })()"""))
    sync(); settle(0.6)
    check("重畫後還停在捲到的地方", js("document.querySelector('.tool-col').scrollTop") > 50)
    for tid in many:
        call("POST", "/api/tools/delete", id=tid)
    sync(); settle(0.5)
    # 拖到頂端職位按鈕：接到那個人的專屬管道房（地圖上沒有那間）
    bx, by = center(f'[data-tool="{kit["id"]}"] .orb')
    drag((bx, by), center('.gchip[data-role="maintainer"]')); settle(1.5)
    desk = call("POST", "/api/desk", session="m")["room_id"]
    linked = next(t for t in call("GET", "/api/tools") if t["id"] == kit["id"])
    check("拖到職位按鈕接到他的專屬管道房", desk in linked["rooms"] and not linked.get("pos"))
    js(f"openWin('{desk}')"); settle(1.2)
    wb = f'.win[data-win="{desk}"] [data-win-tool="{kit["id"]}"]'
    check("對話視窗右上角有接上的工具", bool(js(f"!!document.querySelector('{wb}')")))
    check("搜尋、白板、資料夾都是圖示", js(f"[...document.querySelectorAll('.win[data-win=\"{desk}\"] header button.ico')].map(b => b.dataset.act + (b.querySelector('svg path, svg circle') ? '' : '沒圖')).join()") == "find,board,folder")
    check("視窗窄時工具只剩顏色點", js(f"getComputedStyle(document.querySelector('{wb} .nm')).display") == "none"
          and "測試儀表板" in js(f"document.querySelector('{wb}').title"))
    js(f"document.querySelector('.win[data-win=\"{desk}\"]').style.width = '900px'"); settle(0.3)
    check("視窗拉寬就看得到工具名字", js(f"getComputedStyle(document.querySelector('{wb} .nm')).display") != "none")
    js(f"document.querySelector('{wb}').click()"); settle(1)
    check("點視窗上的工具開窄窗", js("getComputedStyle(document.getElementById('toolpane')).display") == "flex")
    key("Escape"); settle(0.4)
    call("POST", "/api/tools/link", id=kit["id"], room_id=desk, on=0); sync(); settle(0.8)
    check("拿掉之後視窗上的工具也不見", not js(f"!!document.querySelector('{wb}')"))
    js(f"closeWin('{desk}')"); settle(0.5)
    # 丟在空地：留在那裡；再拖回右邊：回去排隊
    bx, by = center(f'[data-tool="{kit["id"]}"] .orb')
    drag((bx, by), (700, 820)); settle(1.2)
    check("丟在空地記住位置", bool(next(t for t in call("GET", "/api/tools") if t["id"] == kit["id"]).get("pos")))
    bx, by = center(f'[data-tool="{kit["id"]}"] .orb')
    drag((bx, by), (js("innerWidth") - 30, by)); settle(1.2)
    check("拖回右側欄就回去排隊", not next(t for t in call("GET", "/api/tools") if t["id"] == kit["id"]).get("pos")
          and js(f"document.querySelector('[data-tool=\"{kit['id']}\"]').getBoundingClientRect().left") > js("innerWidth") - 120)
    click(*center('.tool-ball[title="加一個本機工具"] .orb')); settle(0.6)
    check("加工具照分類先填模板", "8772" in (js("document.querySelectorAll('.dialog input')[1].value") or ""))
    js("const i = document.querySelectorAll('.dialog input'); i[0].value = '測試助手'; [...document.querySelectorAll('.dialog button')].pop().click()"); settle(1.5)
    check("加工具存進核心", any(t["name"] == "測試助手" and t["category"] == "assistant" for t in call("GET", "/api/tools")))
    shot("工具小球")


def helper():
    """本機小幫手（acc、判斷層的建議）：假的小幫手，a1 有兩則等決定。"""
    global fake, router, loose_file, opened_file, keys_dir, KA, KB, far, raw
    loose_file = os.path.join(data, "loose.json")
    opened_file = os.path.join(data, "opened.json")
    # key 總開關：真的 keyswitch，暫存資料夾、假 key
    keys_dir = tempfile.mkdtemp(dir=data); scan_tree = tempfile.mkdtemp(dir=data)
    KA, KB = "sk-or-v1-" + "a" * 61 + "aaa", "sk-or-v1-" + "b" * 61 + "bbb"
    open(keys_dir + "/key1", "w").write(KA); open(keys_dir + "/key2", "w").write(KB)
    far = keys_dir + "/app.env"; open(far, "w").write(f"A=1\nP={KA}\nQ={KB}\n")
    raw = keys_dir + "/raw.key"; open(raw, "w").write(KA)
    open(keys_dir + "/targets.json", "w").write(json.dumps({"hosts": {"": {"via": [], "scan": [scan_tree]}}, "targets": [
        {"id": "raw", "project": "判官甲", "path": raw, "mode": "raw", "note": "每一發重讀"},
        {"id": "env", "project": "主站乙", "host": "", "path": far, "var": "P", "backup_var": "Q"}]}))
    open(scan_tree + "/new.env", "w").write(f"X={KB}\n")
    # 假的 OpenRouter 和這次測試的核心：小幫手不能拿假 key 去問真的，也不能私訊到真的房間
    from tests.fakes import FakeOpenRouter
    router = FakeOpenRouter({KA: {"limit": 10, "limit_remaining": 7.5, "limit_reset": "weekly", "usage_weekly": 2.5,
                                  "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 40 * 86400))},
                             KB: {"limit": None, "usage_weekly": 1.25, "expires_at": None}})
    fake = tally.spawn([sys.executable, "-c", FAKE_LOCAL], env=dict(env, ROOMS_URL=BASE, ROOMS_OPENROUTER_URL=router.url, ROOMS_LOCAL_ORIGINS=BASE, LOOSE_FILE=loose_file, ROOMS_KEYS_DIR=keys_dir, OPENED_FILE=opened_file),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):                                 # 假的小幫手是另一支程式：等它真的開始收連線，頁面重載才找得到它
        try:
            socket.create_connection(("127.0.0.1", HELPER), timeout=0.2).close(); break
        except OSError:
            time.sleep(0.05)
    js(f"localStorage.setItem('rooms.localUrl', JSON.stringify('http://127.0.0.1:{HELPER}')); location.reload()"); wait_load()


posts = lambda rid: [e for e in call("GET", f"/api/rooms/{rid}/history", before=10**9, limit=10**6) if e["type"] == "post"]


card_of = lambda cid: next(c for c in call("GET", "/api/plan")["cards"] if c["id"] == cid)


origin = "(() => { const b = document.querySelector('.plan-world').getBoundingClientRect(); return [b.left, b.top]; })()"


@section("額度與建議", 19)
def _():
    helper()
    click(*center("#deskSettings")); settle()
    until("!!document.querySelector('[data-clipcomputer]')", 5)
    clip = "document.querySelector('[data-clipcomputer=%s]').getAttribute('aria-pressed')"
    check("電腦：剪貼簿同步有開關，預設開", js(clip % "on") == "true" and js(clip % "off") == "false")
    click(*center("[data-clipcomputer=off]")); until(clip % "off" + " === 'true'", 5)
    check("電腦：剪貼簿同步關得掉，重問小幫手也是關", js("local('GET', '/local/clipboard/sync').then(r => r.on)") is False)
    click(*center("[data-clipcomputer=on]")); until(clip % "on" + " === 'true'", 5)
    shot("電腦 剪貼簿同步的開關")
    click(*center(".mobilePanel h3 button")); settle()
    js("refreshAccounts()"); settle(1)
    check("左邊額度欄列出每個帳號", js("[...document.querySelectorAll('#quota .qcard .nm span')].map(x => x.textContent).join(',')") == "claude,codex")
    check("到提醒線的帳號標紅", js("document.querySelector('#quota .qcard:not([data-keycard]):not([data-mecard])').classList.contains('hot')"))
    check("在跑幾個看得到", "在跑 1 個" in (js("document.querySelector('#quota').innerText") or ""))
    check("寫出何時重置", "重置" in (js("document.querySelector('#quota .qcard .rst').textContent") or ""))
    js("[...document.querySelectorAll('#quota .qcard')].pop().click()"); settle(0.5)
    js("const i = document.querySelectorAll('.dialog input'); i[0].value = '朋友的'; i[1].value = '/h/.codex-f'; [...document.querySelectorAll('.dialog .seg button')][1].click(); [...document.querySelectorAll('.dialog button')].pop().click()")
    settle(1.2)
    check("畫面上加帳號", "朋友的" in (js("document.querySelector('#quota').innerText") or ""))
    js("[...document.querySelectorAll('#quota .qh b')].pop().click()"); settle(0.4)
    check("額度欄可以收起來", js("document.querySelectorAll('#quota .qcard:not([data-keycard]):not([data-mecard])').length") == 1 and "額度" in (js("document.querySelector('#quota').innerText") or ""))
    js("document.querySelector('#quota .qcard:not([data-keycard]):not([data-mecard])').click()"); settle(0.4)
    check("收起來後點標籤再打開", js("document.querySelectorAll('#quota .qcard:not([data-keycard]):not([data-mecard])').length") >= 3)
    # 沒有邊界：房間拖到左上角外面也整間畫得出來
    call("POST", f"/api/rooms/{r1}/pos", x=-500, y=-400); sync()
    js("fitAll()"); settle(0.6)
    check("房間可以放到負的座標", js(f"(() => {{ const b = document.querySelector('#svg [data-room=\"{r1}\"]').getBoundingClientRect(); return b.width > 100 && b.left > 0; }})()"))
    js("fitAll()"); settle(0.6)
    check("全部看得到時房間不被額度欄蓋住", js("document.querySelector('#svg [data-room]').getBoundingClientRect().left") > 160)
    shot("額度欄")
    check("有建議的點掛數字", js("document.querySelector('[data-session=\"a1\"] .abadge-dot text').textContent") == "2")
    click(*center('[data-session="a1"] circle[fill^="url"]')); settle(0.6)
    js("$('memberMore').click()"); settle(0.3)
    check("點的選單按「更多」有 acc 鈕", js("[...document.querySelectorAll('.pop button')].some(b => b.textContent.startsWith('acc'))"))
    js("[...document.querySelectorAll('.pop button')].find(b => b.textContent.startsWith('acc')).click()"); settle(1)
    check("acc 面板有目前目標與已結案", all(t in (js("document.querySelector('.accp').innerText") or "") for t in ("我要整理標註", "已結案（1）", "等你決定（2）")))
    widths = js("[...document.querySelectorAll('.accp .pick2')][0] && [...document.querySelectorAll('.accp .pick2')][0].children.length === 2 && [...[...document.querySelectorAll('.accp .pick2')][0].children].map(b => Math.round(b.getBoundingClientRect().width))")
    check("接受、拒絕一樣大", bool(widths) and widths[0] == widths[1])
    shot("acc面板")
    js("[...document.querySelectorAll('.accp .pick2 button')].find(b => b.textContent === '拒絕').click()"); settle(1.5)
    check("按拒絕送到小幫手、數字變少", js("document.querySelector('[data-session=\"a1\"] .abadge-dot text') && document.querySelector('[data-session=\"a1\"] .abadge-dot text').textContent") == "1")
    key("Escape"); settle(0.4)
    # 沒有 session 的建議（例如記憶條目過期）：左邊一張卡，點開逐則接受／拒絕
    json.dump([{"id": "m1", "kind": "memory_status", "subject": {"memory_entry": "e1", "file": "rule.md"},
                "title": "「某條規則」→ superseded", "reason": "後來的規則取代了它", "evidence": []},
               {"id": "p1", "kind": "project_assign", "subject": {"session": "zz-not-shown"},
                "title": "這個對話改掛到「丙」？", "reason": "連續 3 個", "evidence": [{"objective": "我要做丙", "confidence": 0.9}]}],
              open(loose_file, "w", encoding="utf-8"))
    js("refreshLocal()"); settle(1.2)
    check("沒有點可掛的建議在左邊出現", "等你決定 2" in (js("document.querySelector('#quota').innerText") or ""))
    js("[...document.querySelectorAll('#quota .qcard')].find(c => c.textContent.startsWith('等你決定')).click()"); settle(0.6)
    txt = js("document.querySelector('.accp').innerText") or ""
    check("列出標題、理由與記憶檔", all(t in txt for t in ("某條規則", "後來的規則取代了它", "rule.md", "我要做丙")))
    shot("掛不到點上的建議")
    js("[...document.querySelectorAll('.accp .pick2 button')].find(b => b.textContent === '接受').click()"); settle(1.5)
    check("接受後少一則", "等你決定 1" in (js("document.querySelector('#quota').innerText") or ""))
    key("Escape"); settle(0.4)


@section("全域公告", 10)
def _():
    for mobile in (False, True):
        device(mobile)
        width = 412 if mobile else 1400

        def press(selector):
            if mobile:
                tap(selector)
            else:
                click(*center(selector))
                settle()

        if mobile:
            tap("#mobileMenu")
        press("[data-mecard]")
        press("[data-metab=notice]")
        check(f"{width} 個人可開公告", visible(".announcements form") and "還沒有公告" in js("document.querySelector('.announcements').innerText"))
        js("""document.querySelector('.announcements textarea').value='本週開成員優先使用 claude，額度可自由使用。';
              document.querySelector('.announcements input').value='2035-12-25T16:00'""")
        press(".announcements button[type=submit]")
        rows = call("GET", "/api/announcements")
        check(f"{width} 新增公告，台北時間存 UTC", len(rows) == 1 and rows[0]["until"] == "2035-12-25T08:00:00+00:00")
        line = js("document.querySelector('[data-notice]')?.innerText") or ""
        check(f"{width} 清單有狀態、文字和台北到期時間", all(k in line for k in ("生效中", "優先使用 claude", "2035-12-25 16:00")))
        check(f"{width} 公告欄未溢出", js("""[...document.querySelectorAll('.mep, .announcements, .announcements form, [data-notice]')]
              .every(n => n.scrollWidth <= n.clientWidth + 1 && n.getBoundingClientRect().right <= innerWidth)"""))
        shot(f"全域公告-{width}")
        press("[data-notice] button")
        js("[...document.querySelectorAll('.dialog button')].filter(b => b.textContent === '刪除').pop().click()")
        settle()
        check(f"{width} 確認刪除公告", not visible("[data-notice]") and call("GET", "/api/announcements") == [])
        press(".me-close")


@section("個人裡的朋友", 10)
def _():
    for mobile in (False, True):
        device(mobile)
        name = "手機" if mobile else "電腦"
        press = tap if mobile else (lambda sel: (click(*center(sel)), settle()))
        owner = call("POST", "/api/keys", identity="user", label=name)["key"]      # 假鑰匙會被核心擋下，換成解鎖畫面
        js("""(async () => {
            await refreshing; refreshOverview = async () => {};
            Object.assign(S.ov, {friend_unread:1, plan_open:10, calendar:[]});
            store.set("meTab", "cal"); drawQuota();
        })()""")
        js(f"store.set('key', {json.dumps(owner)})")
        if mobile:
            press("#mobileMenu")
        check(name + "：待辦和未讀朋友信共用個人副標", js("document.querySelector('[data-mecount]')?.textContent") == "待辦 10 · 朋友 1"
              and not visible("#quota #friendsCard, #quota #appCard") and js("$('mobileMenu').classList.contains('unread')"))
        shot(name + "個人副標")
        press("[data-mecard]")
        check(name + "：個人有朋友分頁", visible(".mep [data-metab=friends]"))
        press("[data-metab=friends]")
        check(name + "：朋友收件箱在個人面板內，保留沙盒", visible('.mep iframe[title="朋友"][sandbox="allow-scripts"]'))
        press("[data-metab=cal]")
        check(name + "：切回行程就卸下收件箱", not visible(".mep iframe") and visible(".mep .me-cal"))
        press(".mep .me-close")
        js("S.ov.friend_unread = 0; drawQuota()")
        check(name + "：沒有未讀就只寫待辦", js("document.querySelector('[data-mecount]')?.textContent") == "待辦 10"
              and not js("$('mobileMenu').classList.contains('unread')"))


@section("電腦本機頁解鎖朋友", 15)
def _():
    device(False)
    # 照正式的接法開朋友：設定檔放好再開核心。中繼網址是 .invalid，不會連出去
    stop_core()
    os.makedirs(os.path.join(data, "friends"))
    with open(os.path.join(data, "friends", "config.json"), "w", encoding="utf-8") as fh:
        json.dump({"name": "測試主人", "origin": "https://relay.invalid", "wake_enabled": False}, fh)
    start_core()
    good = call("POST", "/api/keys", identity="user", label="測試")["key"]
    member = call("POST", "/api/keys", identity="a1", label="測試成員")["key"]
    stored = "JSON.parse(localStorage.getItem('rooms.key'))"
    inbox = '.mep iframe[title="朋友"][sandbox="allow-scripts"]'
    problem = "document.querySelector('.friend-key [role=alert]').textContent"

    def reopen():
        js("location.reload()"); wait_load()
        js("(async () => { await refresh(); })()"); settle()
        click(*center("[data-mecard]")); settle()
        if not js("document.querySelector('[data-metab=friends]').classList.contains('on')"):
            click(*center("[data-metab=friends]")); settle()

    def answer(text):
        js(f"document.querySelector('.friend-key input').value = {json.dumps(text)}")
        click(*center(".friend-key button")); settle()

    js(f"localStorage.setItem('rooms.localUrl', JSON.stringify('http://127.0.0.1:{HELPER}'))")      # 這時還沒有小幫手在聽
    reopen(); until("!!document.querySelector('.friend-key input')")
    check("沒開小幫手：說明為什麼要自己貼", "連不到它" in js("document.querySelector('.friend-key').innerText"))
    check("沒鑰匙：朋友分頁裡是輸入框，沒有另開對話框，也沒有英文錯誤", visible(".mep .friend-key input") and not visible(".mep iframe")
          and js("document.querySelectorAll('.layer .dialog').length") == 1 and "Owner bearer" not in js("document.body.innerText"))
    shot("本機頁朋友-沒鑰匙")
    answer("wrong-key")
    check("錯的鑰匙：顯示中文錯誤，不存起來", "這把鑰匙不對" in js(problem) and js(stored) is None and visible(".friend-key input"))
    shot("本機頁朋友-錯鑰匙")
    answer("不是鑰匙")
    check("貼到中文：一樣說鑰匙不對", "這把鑰匙不對" in js(problem) and js(stored) is None)
    answer(member)
    check("成員的鑰匙：一樣打不開", "這把鑰匙不對" in js(problem) and js(stored) is None and not visible(".mep iframe"))
    answer(good)
    check("正確鑰匙：收件箱出來、鑰匙存在這個瀏覽器", visible(inbox) and not visible(".friend-key") and js(stored) == good)
    # 內頁是另一個來源，外層讀不到它的畫面：看外層收到的請求有沒有成功，截圖再看內容
    check("收件箱讀到資料", js("api('GET', '/api/friends').then(r => r.name)") == "測試主人")
    time.sleep(1)
    shot("本機頁朋友-解鎖後")
    check("內頁拿不到鑰匙：沒有同源權限，送來的內容裡沒有鑰匙", js(f"(() => {{ const f = document.querySelector('.mep iframe'); return f.contentDocument === null && !f.srcdoc.includes({json.dumps(good)}); }})()"))
    # 本機入口換不了工具票：存了鑰匙，工具仍要直接開原網址
    check("存了鑰匙的本機頁：工具照舊直接開，不去換票", js("""(async () => {
        await openToolPane({ id: 'test', name: '測試工具', url: 'about:blank' });
        const f = document.querySelector('#toolpane iframe'), ok = f?.getAttribute('src') === 'about:blank';
        closeToolPane(); return ok && !byTicket(); })()"""))
    reopen()
    check("重新載入：不用再輸入，直接是收件箱", visible(inbox) and not visible(".friend-key"))
    js("localStorage.setItem('rooms.key', JSON.stringify('old-key'))")
    reopen(); until("!!document.querySelector('.friend-key input')")
    check("瀏覽器記著錯的鑰匙：換成輸入框和中文錯誤", visible(".friend-key input") and not visible(".mep iframe") and "這把鑰匙不對" in js(problem))
    answer(good)
    check("換成正確的鑰匙就恢復", visible(inbox) and js(stored) == good)
    code = call_raw("POST", "/api/friends", op="view")[0]
    check("核心的限制沒變：本機不帶鑰匙還是 401", code == 401)
    helper()
    for name, old in (("沒鑰匙", None), ("記著失效的鑰匙", "old-key")):
        js("localStorage.removeItem('rooms.key')" if old is None else f"localStorage.setItem('rooms.key', JSON.stringify({json.dumps(old)}))")
        reopen(); until(f"!!localStorage.getItem('rooms.key') && {stored} !== {json.dumps(old)} && !!document.querySelector('.mep iframe')")
        check(name + "、小幫手開著：自動拿到，直接是收件箱", visible(inbox) and not visible(".friend-key")
              and js("api('GET', '/api/friends').then(r => r.name)") == "測試主人")


@section("個人與看板", 101, slow=True)
def _():
    helper()
    # 個人：行程與待辦
    check("左欄的個人是一顆按鈕、沒有箭頭", js("(() => { const b = document.querySelector('[data-mecard]'); return b.tagName === 'BUTTON' && b.innerText.trim() === '個人' && !b.innerText.includes('▸'); })()"))
    check("待辦、行程都是 0：不寫數字", not js("!!document.querySelector('[data-mecount]')"))
    shot("左欄個人按鈕（沒有數字）")
    js("document.querySelector('[data-mecard]').click()"); settle(0.5)
    check("個人是大的面板", js("(() => { const b = document.querySelector('.dialog.mep').getBoundingClientRect(); return b.width > innerWidth * 0.8 && b.height > innerHeight * 0.75; })()"))
    check("上面四個分頁：行程、待辦、公告、朋友（沒接中繼也在）", js("[...document.querySelectorAll('.mep [data-metab]')].map(b => b.textContent).join()") == "行程,待辦,公告,朋友")
    js("document.querySelector('.mep [data-metab=\"cal\"]').click()"); settle(0.3)
    js("""(() => { document.querySelector('[data-caldate]').value='2030-01-02'; document.querySelector('[data-caltime]').value='14:00';
        document.querySelector('[data-caltitle]').value='去課堂'; document.querySelector('[data-caladd]').click(); })()"""); settle(1)
    cal = call("GET", "/api/calendar")
    check("頁面新增行程", len(cal) == 1 and cal[0]["title"] == "去課堂" and cal[0]["time"] == "14:00")
    check("清單看得到", "2030-01-02 14:00" in (js("document.querySelector('.mep').innerText") or ""))
    shot("個人：行程")
    js(f"document.querySelector('[data-event=\"{cal[0]['id']}\"] button').click()"); settle(0.4)
    js("[...document.querySelectorAll('.dialog button')].filter(b => b.textContent === '刪除').pop().click()"); settle(1)
    check("頁面刪除行程", call("GET", "/api/calendar") == [])
    # 待辦：記事本（打字停一下自動存）
    js("document.querySelector('.mep [data-metab=\"todo\"]').click()"); settle(0.3)
    js("document.querySelector('.mep [data-todolayer=\"note\"]').click()"); settle(0.8)
    check("待辦分兩層：記事本、看板", js("[...document.querySelectorAll('.mep [data-todolayer]')].map(b => b.textContent).join()") == "記事本,看板")
    js("document.querySelector('[data-notebook]').focus()")
    type_text("買牛奶\n寫季報"); time.sleep(1.6); settle(1)
    check("記事本自動存", call("GET", "/api/plan/notebook")["text"] == "買牛奶\n寫季報")
    check("記事本有存好的提示", "已存" in (js("document.querySelector('[data-notesaved]').textContent") or ""))
    shot("個人：記事本")
    # 看板：卡照 pos 擺、沒有 pos 的找空位；拖動存位置；點狀態換狀態；看板上沒有能改字的地方
    # 前面刪掉了專案乙：看板另開一間使用者負責的房當第二間
    rd = call("POST", "/api/rooms", name="專案丁")["room_id"]
    p1 = call("POST", "/api/plan", title="網站改版", rooms=[r1], pos={"x": 30, "y": 30})["id"]
    for text, st, room in (("畫草圖", "done", r1), ("寫文案", "blocked", rd), ("等法務回覆", "todo", None)):
        call("POST", f"/api/plan/{p1}/rows", text=text, status=st, **({"room": room} if room else {}), note="缺授權書" if st == "blocked" else "")
    p2 = call("POST", "/api/plan", title="季報", rooms=[rd])["id"]
    call("POST", f"/api/plan/{p2}/rows", text="整理數字", status="doing", room=rd)
    p3 = call("POST", "/api/plan", title="還沒有房間的事")["id"]
    js("localStorage.setItem('rooms.boardMode', JSON.stringify('canvas')); localStorage.setItem('rooms.boardGroup', JSON.stringify('status')); localStorage.setItem('rooms.boardZoom', '1')")
    js("document.querySelector('.mep [data-todolayer=\"board\"]').click()"); settle(1.2)
    check("看板畫出三張卡", js("document.querySelectorAll('.plan-stage [data-card]').length") == 3)
    check("有 pos 的卡照位置擺", js(f"(() => {{ const n = document.querySelector('[data-card=\"{p1}\"]'); return n.offsetLeft === 30 && n.offsetTop === 30; }})()"))
    check("沒有 pos 的新卡排在空的地方（不重疊）", js("""(() => { const r = [...document.querySelectorAll('.plan-stage [data-card]')].map(n => n.getBoundingClientRect());
        return r.every((a, i) => r.every((b, j) => i === j || a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top)); })()"""))
    check("卡上有狀態、房間標籤、各列與各列狀態", all(t in (js(f"document.querySelector('[data-card=\"{p1}\"]').innerText") or "")
                                             for t in ("網站改版", "還沒開始", r1, "寫文案", "卡住", "缺授權書"))
          and "畫草圖" not in js(f"document.querySelector('[data-card=\"{p1}\"]').innerText"))
    check("看板上沒有可以改文字的地方", js("document.querySelectorAll('.plan-stage input, .plan-stage textarea, .plan-stage select, .plan-stage [contenteditable]').length") == 0)
    shot("個人：看板畫布")
    a = center(f'[data-card="{p1}"] .ptitle')
    drag(a, (a[0] + 260, a[1] + 140)); settle(1)
    pos = next(c for c in call("GET", "/api/plan")["cards"] if c["id"] == p1)["pos"]
    check("拖動卡片存位置", pos and abs(pos["x"] - 290) < 6 and abs(pos["y"] - 170) < 6)
    js(f"document.querySelector('[data-cardstatus=\"{p1}\"]').click()"); settle(0.5)
    check("點狀態展開五種狀態的選單、目前的打勾", js("[...document.querySelectorAll('[data-statusmenu] [data-pickstatus]')].map(b => b.dataset.pickstatus).join()") == "todo,doing,blocked,ready,done"
          and js("document.querySelector('[data-statusmenu] .pm-item.on').dataset.pickstatus") == "todo")
    js("document.querySelector('[data-statusmenu] [data-pickstatus=\"doing\"]').click()"); settle(1)
    check("選了就換成那個狀態", next(c for c in call("GET", "/api/plan")["cards"] if c["id"] == p1)["status"] == "doing" and not js("!!document.querySelector('[data-statusmenu]')"))
    check("畫面跟著換狀態", js(f"document.querySelector('[data-cardstatus=\"{p1}\"]').textContent") == "進行中 ▾")
    # 優先序＝房內排名：那間房只有一張卡就固定 #1、不給選；多一張才是按鈕，點了選第幾，其他卡往後讓；列上沒有優先序
    check("單卡的房：排名只顯示 #1、不是按鈕", js(f"(() => {{ const n = document.querySelector('[data-cardrank=\"{p2}:{rd}\"]'); return !!n && n.tagName === 'SPAN' && n.textContent === '{rd} #1'; }})()"))
    check("沒房的卡排在全域", js(f"(() => {{ const n = document.querySelector('[data-cardrank=\"{p3}:_\"]'); return !!n && n.textContent === '全域 #1'; }})()"))
    js(f"document.querySelector('[data-cardrank=\"{p2}:{rd}\"]').click()"); settle(0.4)
    check("點單卡的排名不跳選單", not js("!!document.querySelector('[data-rankmenu]')"))
    p7 = call("POST", "/api/plan", title="也在丁", rooms=[rd])["id"]
    until(f"!!document.querySelector('button[data-cardrank=\"{p7}:{rd}\"]')")
    check("新卡進房排最後", card_of(p7)["rank"] == {rd: 2} and js(f"document.querySelector('[data-cardrank=\"{p7}:{rd}\"]').textContent") == f"{rd} #2 ▾")
    check("同房多一張後，原本那張也變成能選", js(f"document.querySelector('[data-cardrank=\"{p2}:{rd}\"]').tagName") == "BUTTON")
    click(*center(f'[data-cardrank="{p7}:{rd}"]')); settle(0.5)
    check("點排名跳出 1..N 的選單（N＝那間房的卡數）", js("[...document.querySelectorAll('[data-rankmenu] [data-pickrank]')].map(b => b.dataset.pickrank).join()") == "1,2"
          and js("document.querySelector('[data-rankmenu] .pm-item.on').dataset.pickrank") == "2")
    shot("個人：看板排名選單")
    js("document.querySelector('[data-rankmenu] [data-pickrank=\"1\"]').click()"); settle(1)
    check("選了第 1：插隊，同房的往後讓", card_of(p7)["rank"] == {rd: 1} and card_of(p2)["rank"] == {rd: 2} and not js("!!document.querySelector('[data-rankmenu]')"))
    check("畫面跟著換名次", js(f"document.querySelector('[data-cardrank=\"{p2}:{rd}\"]').textContent") == f"{rd} #2 ▾"
          and js(f"document.querySelector('[data-cardrank=\"{p7}:{rd}\"]').classList.contains('top')"))
    # 點列的狀態換下一個
    js(f"document.querySelector('[data-rowstatus=\"{p1}:2\"]').click()"); settle(0.5)
    js("document.querySelector('[data-statusmenu] [data-pickstatus=\"ready\"]').click()"); settle(1)
    check("點列的狀態選「可以結案」", card_of(p1)["rows"][1]["status"] == "ready"
          and js(f"document.querySelector('[data-rowstatus=\"{p1}:2\"]').textContent") == "可以結案 ▾")
    # 點房間標籤：選單列出現有的房（含名字），點一下加入、再點一下移除，存回卡片
    click(*center(f'[data-cardrooms="{p3}"]')); settle(0.6)
    check("點「還沒有房間」跳出房間選單", js("(() => { const m = document.querySelector('[data-planmenu]'); return !!m && m.innerText.includes('專案甲') && m.innerText.includes('專案丁'); })()"))
    shot("個人：看板改房間選單")
    for rid, want in ((r1, [r1]), (rd, [r1, rd]), (r1, [rd]), (r1, [rd, r1])):
        js(f"document.querySelector('[data-planmenu] [data-pickroom=\"{rid}\"]').click()"); settle(1)
        if card_of(p3)["rooms"] != want:
            break
    check("選單加房、移除房，存回卡片", card_of(p3)["rooms"] == [rd, r1])
    check("房間選單照房號排、也列全域角色的專屬管道", js("(() => { const ids = [...document.querySelectorAll('[data-planmenu] [data-pickroom]')].map(n => n.dataset.pickroom).filter(Boolean); const nums = ids.map(x => +x.slice(1)); return nums.every((v, i) => !i || nums[i - 1] < v); })()"))
    check("選單打勾跟著變、卡上標籤跟著變", js(f"[...document.querySelectorAll('[data-planmenu] .pm-item.on')].length") == 2
          and all(t in (js(f"document.querySelector('[data-cardrooms=\"{p3}\"]').innerText") or "") for t in ("專案甲", "專案丁")))
    key("Escape"); settle(0.3)
    check("Esc 只關掉房間選單", not js("!!document.querySelector('[data-planmenu]')") and js("!!document.querySelector('.dialog.mep')"))
    click(*center(f'[data-rowroom="{p1}:3"]')); settle(0.6)
    js(f"document.querySelector('[data-planmenu] [data-pickroom=\"{rd}\"]').click()"); settle(1)
    check("點列的房間標籤改房（選了就關）", card_of(p1)["rows"][2].get("room") == rd and not js("!!document.querySelector('[data-planmenu]')"))
    shot("個人：看板排名與房間")
    # 縮放：按鈕、滾輪、重設；比例記在這台瀏覽器；放大後拖卡，存的位置是縮放前的座標
    js("document.querySelector('[data-zoom=\"in\"]').click()"); settle(0.4)
    check("按＋放大到 120%", js("document.querySelector('[data-zoomlevel]').textContent") == "120%"
          and "scale(1.2)" in (js("document.querySelector('.plan-world').style.transform") or ""))
    check("縮放比例記在瀏覽器", js("localStorage.getItem('rooms.boardZoom')") == "1.2")
    js("document.querySelector('[data-todolayer=board]').click()"); settle()
    before = js(f"(() => {{ const n = document.querySelector('[data-card=\"{p2}\"]'), b = n.getBoundingClientRect(); return [n.offsetLeft, n.offsetTop, b.left, b.top]; }})()")
    a = center(f'[data-card="{p2}"] .ptitle')
    drag(a, (a[0] + 120, a[1] + 60)); settle(1)
    pos = card_of(p2)["pos"]
    after = js(f"(() => {{ const b = document.querySelector('[data-card=\"{p2}\"]').getBoundingClientRect(); return [b.left, b.top]; }})()")
    check("放大後拖卡：存的位置照縮放換算", pos and abs(pos["x"] - (before[0] + 100)) < 3 and abs(pos["y"] - (before[1] + 50)) < 3)
    check("放大後拖卡：卡跟著游標走", abs(after[0] - before[2] - 120) < 4 and abs(after[1] - before[3] - 60) < 4)
    shot("個人：看板放大 120%")
    # 量畫布原點在螢幕上的位移，縮放後和 100% 都能往兩個方向拖。
    for scale, dx, dy in ((120, -70, -40), (100, 90, 70)):
        if scale == 100:
            js("document.querySelector('[data-zoom=reset]').click()"); settle()
        point = js("""(() => { const b = document.querySelector('.plan-stage').getBoundingClientRect();
            for (let y = b.bottom - 90; y > b.top + 90; y -= 50)
                for (let x = b.right - 100; x > b.left + 100; x -= 50)
                    if (!document.elementFromPoint(x,y).closest('.plan-card')) return [x,y]; })()""")
        x, y = js(origin)
        drag(point, (point[0]+dx, point[1]+dy))
        u, v = js(origin)
        check(f"{scale}% 拖空白處平移整張看板", abs(u-x-dx) < 2 and abs(v-y-dy) < 2)
    # 已結案的卡平常不在看板上；「已結案 N」只看它們，再按回來
    done_id = js("(() => { const n = document.querySelector('.plan-card[data-card]'); return n && n.dataset.card; })()")
    call("POST", f"/api/plan/{done_id}", status="done"); settle(0.3)
    js("document.querySelector('.mep [data-todolayer=\"note\"]').click()"); settle(0.5); js("document.querySelector('.mep [data-todolayer=\"board\"]').click()"); settle(1.2)
    check("已結案的卡不在看板上、上方有「已結案」", not js(f"!!document.querySelector('.plan-world [data-card=\"{done_id}\"]')")
          and "已結案 1" in (js("document.querySelector('[data-planarchive]').innerText") or ""))
    js("document.querySelector('[data-planarchive]').click()"); settle(0.6)
    check("按「已結案」只看已結案的卡", js(f"[...document.querySelectorAll('.plan-world .plan-card')].map(n => n.dataset.card).join(',')") == done_id)
    js("document.querySelector('[data-planarchive]').click()"); settle(0.6)
    check("再按回到看板", not js(f"!!document.querySelector('.plan-world [data-card=\"{done_id}\"]')") and js("document.querySelectorAll('.plan-world .plan-card').length") > 0)
    call("POST", f"/api/plan/{done_id}", status="doing"); settle(0.3)
    js("document.querySelector('.mep [data-todolayer=\"note\"]').click()"); settle(0.5); js("document.querySelector('.mep [data-todolayer=\"board\"]').click()"); settle(1.2)
    js("document.querySelector('[data-zoom=\"in\"]').click()"); settle(0.4)          # 回到 120%，後面的檢查照舊
    js("document.querySelector('.mep [data-todolayer=\"note\"]').click()"); settle(0.5)
    js("document.querySelector('.mep [data-todolayer=\"board\"]').click()"); settle(1.2)
    check("關掉再開，縮放比例還在", js("document.querySelector('[data-zoomlevel]').textContent") == "120%")
    sb = js("(() => { const b = document.querySelector('.plan-stage').getBoundingClientRect(); return [b.left + 220, b.top + 160]; })()")
    probe = """(() => { const s = document.querySelector('.plan-stage').getBoundingClientRect(),
        b = document.querySelector('.plan-world').getBoundingClientRect(), z = store.get('boardZoom');
        return [(s.left + 220 - b.left) / z, (s.top + 160 - b.top) / z, z]; })()"""
    w0 = js(probe)
    ws.cdp("Input.dispatchMouseEvent", type="mouseWheel", x=sb[0], y=sb[1], deltaX=0, deltaY=-100); settle(0.5)
    w1 = js(probe)
    check("滾輪往上放大，游標下的那一點不動", w1[2] > w0[2] and abs(w1[0] - w0[0]) < 2 and abs(w1[1] - w0[1]) < 2)
    ws.cdp("Input.dispatchMouseEvent", type="mouseWheel", x=sb[0], y=sb[1], deltaX=0, deltaY=300); settle(0.5)
    check("滾輪往下縮小", js(probe)[2] < w1[2])
    js("document.querySelector('[data-zoom=\"reset\"]').click()"); settle(0.4)
    check("重設回 100%", js("document.querySelector('[data-zoomlevel]').textContent") == "100%" and js("localStorage.getItem('rooms.boardZoom')") == "1")
    p4 = call("POST", "/api/plan", title="沒房的事")["id"]
    p5 = call("POST", "/api/plan", title="又一件沒房的事")["id"]
    until(f"!!document.querySelector('[data-card=\"{p5}\"]')")
    # 分類：一顆按鈕、三種分法（狀態、房間、優先），選了就切成分欄、記在這台瀏覽器
    check("畫布上是「分類」按鈕", js("document.querySelector('[data-boardgroup]').textContent") == "分類 ▾" and not js("!!document.querySelector('[data-boardmode]')"))
    click(*center("[data-boardgroup]")); settle(0.5)
    check("分類選單有三種：狀態、房間、優先", js("[...document.querySelectorAll('[data-groupmenu] [data-pickgroup]')].map(b => b.textContent.trim()).join()") == "狀態,房間,優先")
    shot("個人：看板分類選單")
    js("document.querySelector('[data-groupmenu] [data-pickgroup=\"status\"]').click()"); settle(0.8)
    check("分欄沒有縮放按鈕", not js("!!document.querySelector('[data-zoom]')"))
    check("依狀態分欄：四欄（已結案的平常不佔看板）", js("[...document.querySelectorAll('.plan-col .pcolh b')].map(b => b.textContent).join()") == "還沒開始,進行中,卡住,可以結案")
    check("按鈕寫現在的分法、旁邊有換成畫布", js("document.querySelector('[data-boardgroup]').textContent") == "分類：狀態 ▾" and js("document.querySelector('[data-boardmode]').textContent") == "換成畫布")
    check("分欄裡有細項的照細項狀態、沒細項的照卡狀態", card_of(p1)["status"] == "doing"
          and js(f"[...document.querySelectorAll('.plan-col')].filter(c => c.querySelector('[data-card=\"{p1}\"]')).map(c => c.dataset.col).join()")
          == ",".join(st for st in ("todo", "doing", "blocked", "ready") if st in [r["status"] for r in card_of(p1)["rows"]]) and js(f"!!document.querySelector('[data-col=\"todo\"] [data-card=\"{p3}\"]')"))
    cards = call("GET", "/api/plan")["cards"]
    want = [c["id"] for c in sorted((c for c in cards if "todo" in ([r["status"] for r in c["rows"]] or [c["status"]])), key=lambda c: (min(c["rank"].values()), int(c["id"][1:])))]
    check("狀態欄內照卡的最好名次排", js("[...document.querySelectorAll('[data-col=\"todo\"] [data-card]')].map(n => n.dataset.card).join()") == ",".join(want))
    target = js("(() => { const b = document.querySelector('[data-col=\"blocked\"]').getBoundingClientRect(); return [b.left + b.width / 2, b.top + 60]; })()")
    drag(center(f'[data-card="{p3}"] .ptitle'), target); settle(1)
    check("分欄拖到別欄就改狀態", card_of(p3)["status"] == "blocked")
    check("分欄畫面跟著換欄", js(f"!!document.querySelector('[data-col=\"blocked\"] [data-card=\"{p3}\"]')"))
    check("分欄也沒有可以改文字的地方", js("document.querySelectorAll('.plan-stage input, .plan-stage textarea, .plan-stage select, .plan-stage [contenteditable]').length") == 0)
    shot("個人：看板分欄")
    # 照房間分：每間房一欄、最後一欄沒有房間；欄內照該房排名；連兩間房的卡兩欄都有
    click(*center("[data-boardgroup]")); settle(0.4)
    js("document.querySelector('[data-groupmenu] [data-pickgroup=\"room\"]').click()"); settle(0.8)
    heads = js("[...document.querySelectorAll('.plan-col')].map(c => c.dataset.col).join()").split(",")
    check("照房間分：有卡的房各一欄、最後是沒有房間", r1 in heads and rd in heads and heads[-1] == "_"
          and js("[...document.querySelectorAll('.plan-col .pcolh b')].pop().textContent") == "沒有房間" and js("store.get('boardGroup')") == "room")
    col_ids = lambda col: js(f"[...document.querySelectorAll('[data-col=\"{col}\"] [data-card]')].map(n => n.dataset.card).join()")
    by_rank = lambda g: ",".join(c["id"] for c in sorted((c for c in call("GET", "/api/plan")["cards"] if g in c["rank"]), key=lambda c: c["rank"][g]))
    check("房間欄內照該房排名排", col_ids(rd) == by_rank(rd) and col_ids(r1) == by_rank(r1) and col_ids("_") == f"{p4},{p5}")
    check("連兩間房的卡兩欄都有，標出看的是哪一間", js(f"!!document.querySelector('[data-col=\"{r1}\"] [data-card=\"{p3}\"] [data-cardrank=\"{p3}:{r1}\"].focus')")
          and js(f"!!document.querySelector('[data-col=\"{rd}\"] [data-card=\"{p3}\"] [data-cardrank=\"{p3}:{rd}\"].focus')"))
    shot("個人：看板照房間分")
    top = js(f"(() => {{ const b = document.querySelector('[data-col=\"_\"] [data-card=\"{p4}\"]').getBoundingClientRect(); return [b.left + 40, b.top + 4]; }})()")
    drag(center(f'[data-col="_"] [data-card="{p5}"] .ptitle'), top); settle(1)
    check("同一欄拖到上面：名次往前", card_of(p5)["rank"] == {"_": 1} and col_ids("_") == f"{p5},{p4}")
    top = js(f"(() => {{ const b = document.querySelector('[data-col=\"{r1}\"] [data-card]').getBoundingClientRect(); return [b.left + 40, b.top + 4]; }})()")
    drag(center(f'[data-col="_"] [data-card="{p4}"] .ptitle'), top); settle(1)
    check("拖到別間房那欄：換房、排在放下的位置", card_of(p4)["rooms"] == [r1] and card_of(p4)["rank"] == {r1: 1} and col_ids("_") == p5)
    # 照優先分：第 1 優先一欄、第 2 一欄……；欄內照房號；拖到別欄改它在那間房的名次
    click(*center("[data-boardgroup]")); settle(0.4)
    js("document.querySelector('[data-groupmenu] [data-pickgroup=\"rank\"]').click()"); settle(0.8)
    cards = call("GET", "/api/plan")["cards"]
    most = max(n for c in cards for n in c["rank"].values())
    check("照優先分：第 1 到第 N 優先各一欄", js("[...document.querySelectorAll('.plan-col .pcolh b')].map(b => b.textContent).join()") == ",".join(f"第 {i} 優先" for i in range(1, most + 1)))
    placed = all(js(f"!!document.querySelector('[data-col=\"{n}\"] [data-card=\"{c['id']}\"][data-group=\"{g}\"]')") for c in cards for g, n in c["rank"].items())
    check("每張卡在它每間房的名次那欄都有，卡上標是哪間房的", placed)
    check("同一欄照房號排、全域最後", js("[...document.querySelectorAll('[data-col=\"1\"] [data-card]')].map(n => n.dataset.group).pop()") == "_")
    shot("個人：看板照優先分")
    js("document.querySelector('.mep [data-todolayer=\"note\"]').click()"); settle(0.5)
    js("document.querySelector('.mep [data-todolayer=\"board\"]').click()"); settle(1.2)
    check("分法記在這台瀏覽器：關掉再開還是照優先分", js("document.querySelector('[data-boardgroup]').textContent") == "分類：優先 ▾" and js("!!document.querySelector('.plan-cols.by-rank')"))
    target = js("(() => { const b = document.querySelector('[data-col=\"2\"]').getBoundingClientRect(); return [b.left + b.width / 2, b.bottom - 20]; })()")
    drag(center(f'[data-col="1"] [data-card="{p7}"][data-group="{rd}"] .ptitle'), target); settle(1)
    check("拖到第 2 優先那欄：它在那間房改成第 2、原本第 2 的往前", card_of(p7)["rank"] == {rd: 2} and card_of(p2)["rank"] == {rd: 1})
    js("document.querySelector('[data-boardmode]').click()"); settle(0.8)
    check("換成畫布：回到可以縮放的畫布，卡上標「房號 #名次」", js("!!document.querySelector('[data-zoom]')")
          and js(f"document.querySelector('[data-cardrank=\"{p2}:{rd}\"]').textContent") == f"{rd} #1 ▾")
    # 收合與疊卡：先回到 100%、把要用的卡擺到看得到的地方
    def reopen():
        js("document.querySelector('.mep [data-todolayer=\"note\"]').click()"); settle(0.4)
        js("document.querySelector('.mep [data-todolayer=\"board\"]').click()"); settle(1.2)
    def box(cid):
        return js(f"(() => {{ const n = document.querySelector('.plan-world [data-card=\"{cid}\"]'); return n && [n.offsetLeft, n.offsetTop, n.offsetWidth, n.offsetHeight, +n.style.zIndex, n.classList.contains('behind')]; }})()")
    def hold_drag(a, b, hold):
        mouse("mouseMoved", *a); mouse("mousePressed", *a)
        for k in range(1, 11):
            mouse("mouseMoved", a[0] + (b[0] - a[0]) * k / 10, a[1] + (b[1] - a[1]) * k / 10); time.sleep(0.03)
        time.sleep(hold)
        seen = js("(() => { const h = document.querySelector('[data-drophint]'); return h ? [h.dataset.drophint, h.textContent, !!document.querySelector('.plan-card.drop-target')] : null; })()")
        mouse("mouseReleased", *b); settle(1.2)
        return seen
    js("document.querySelector('[data-zoom=\"reset\"]').click()"); settle(0.3)
    for cid, xy in ((p1, (30, 30)), (p7, (30, 380)), (p2, (360, 380)), (p3, (690, 380))):
        call("POST", f"/api/plan/{cid}", pos={"x": xy[0], "y": xy[1]})
    js("localStorage.removeItem('rooms.boardFolded')"); reopen()
    tall = box(p1)[3]
    js(f"document.querySelector('[data-cardfold=\"{p1}\"]').click()"); settle(0.6)
    line = js(f"document.querySelector('[data-card=\"{p1}\"]').innerText") or ""
    check("收合：只剩一行（標題、狀態、排名、列數小計）", js(f"document.querySelector('[data-card=\"{p1}\"]').classList.contains('folded')")
          and box(p1)[3] < 40 < tall and all(t in line for t in ("網站改版", "進行中", f"{r1} #", "1/3 已結案"))
          and js(f"(() => {{ const t = document.querySelector('[data-card=\"{p1}\"] .ptitle'); return t.scrollWidth <= t.clientWidth; }})()") and "畫草圖" not in line)
    check("收合狀態記在這台瀏覽器", json.loads(js("localStorage.getItem('rooms.boardFolded')") or "{}") == {p1: 1} and "folded" not in json.dumps(card_of(p1)))
    shot("個人：看板收合的卡")
    reopen()
    check("關掉再開還是收合的", js(f"document.querySelector('[data-card=\"{p1}\"]').classList.contains('folded')"))
    js("localStorage.setItem('rooms.boardMode', JSON.stringify('cols'))"); reopen()
    check("分欄也是收合的，展開鈕在", js(f"document.querySelector('.plan-cols [data-card=\"{p1}\"]').classList.contains('folded')")
          and js(f"document.querySelector('.plan-cols [data-cardfold=\"{p1}\"]').textContent") == "▶")
    js(f"document.querySelector('[data-cardfold=\"{p1}\"]').click()"); settle(0.6)
    check("點一下展開", not js(f"document.querySelector('[data-card=\"{p1}\"]').classList.contains('folded')")
          and json.loads(js("localStorage.getItem('rooms.boardFolded')") or "{}") == {})
    js("localStorage.setItem('rooms.boardMode', JSON.stringify('canvas'))"); reopen()
    # 疊卡：路過不算；停一下才出現提示，放開才接上
    a, t = center(f'[data-card="{p3}"] .ptitle'), center(f'[data-card="{p7}"] .ptitle')
    drag(a, t)
    check("拖過別張卡沒停：不會接上", "after" not in card_of(p3) and not js("!!document.querySelector('[data-drophint]')"))
    # 暫時放在同一點時，兩張其中一張會往下讓位。疊卡測試前兩張都放回原位。
    call("POST", f"/api/plan/{p3}", pos={"x": 690, "y": 380})
    call("POST", f"/api/plan/{p7}", pos={"x": 30, "y": 380}); reopen()
    a, t = center(f'[data-card="{p2}"] .ptitle'), center(f'[data-card="{p7}"] .ptitle')
    seen = hold_drag(a, t, 0.8)
    check("拖到別張上停一下：出現「放開：接在 P# 後面」的提示", seen and seen[0] == p7 and f"{p2} 接在 {p7} 後面" in seen[1] and seen[2])
    check("放開就接上（存在核心）", card_of(p2).get("after") == p7 and not js("!!document.querySelector('[data-drophint], .drop-target')"))
    f7, b2 = box(p7), box(p2)
    check("畫成一疊：接在後面的疊在背後、往右下錯開、只露出一條邊", b2[5] and not f7[5] and b2[0] - f7[0] == 12 and b2[1] - f7[1] == 26
          and b2[3] == f7[3] and b2[4] < f7[4] and f"{p2} 季報・等 {p7}" in (js(f"document.querySelector('[data-cardpeek=\"{p2}\"]').textContent") or ""))
    shot("個人：看板疊起來的卡")
    pk = js(f"(() => {{ const b = document.querySelector('[data-card=\"{p2}\"]').getBoundingClientRect(); return [b.left + 60, b.bottom - 10]; }})()")
    click(*pk); settle(0.6)
    check("點露出的邊：翻到前面", not box(p2)[5] and box(p7)[5] and "等 " + p7 in (js(f"document.querySelector('[data-cardwait=\"{p2}\"]').innerText") or ""))
    shot("個人：看板翻到前面")
    pk = js(f"(() => {{ const b = document.querySelector('[data-card=\"{p7}\"]').getBoundingClientRect(); return [b.left + 60, b.bottom - 10]; }})()")
    click(*pk); settle(0.6)
    check("再點一次翻回去", box(p2)[5] and not box(p7)[5])
    a = center(f'[data-card="{p7}"] .ptitle')
    drag(a, (a[0] + 100, a[1] + 50))
    f7n, b2n = box(p7), box(p2)
    check("拖前面那張：後面的跟著走", abs(card_of(p7)["pos"]["x"] - 130) < 4 and abs(card_of(p7)["pos"]["y"] - 430) < 4
          and b2n[0] - f7n[0] == 12 and b2n[1] - f7n[1] == 26 and card_of(p2).get("after") == p7)
    status, got = call_raw("POST", f"/api/plan/{p7}", after=p2)
    check("不能接成環（核心擋下）", status == 400 and "一圈" in got.get("error", ""))
    click(*js(f"(() => {{ const b = document.querySelector('[data-card=\"{p2}\"]').getBoundingClientRect(); return [b.left + 60, b.bottom - 10]; }})()")); settle(0.6)
    js(f"document.querySelector('[data-cardunstack=\"{p2}\"]').click()"); settle(1)
    b2u, f7u = box(p2), box(p7)
    check("拆開：不再接著、放到那一疊旁邊不重疊", "after" not in card_of(p2) and not b2u[5] and b2u[0] >= f7u[0] + f7u[2])
    # 分欄：接在後面的卡縮排在前面那張下方
    call("POST", f"/api/plan/{p2}", after=p7)
    js("localStorage.setItem('rooms.boardMode', JSON.stringify('cols')); localStorage.setItem('rooms.boardGroup', JSON.stringify('room'))"); reopen()
    order = js(f"[...document.querySelectorAll('[data-col=\"{rd}\"] .plan-card')].map(n => n.dataset.card + (n.classList.contains('pafter') ? '>' : '')).join(',')")
    check("分欄：接在後面的卡縮排在它等的那張下方", order and f"{p7},{p2}>" in order)
    shot("個人：看板分欄縮排")
    # 前面那張結案：後面那張標「可以動了」，看板管理者的摘要也有
    call("POST", f"/api/plan/{p7}", status="done"); reopen()
    check("前面那張結案：後面那張拆下來、標「可以動了」", "after" not in card_of(p2)
          and f"{p7} 已結案，可以動了" in (js(f"(document.querySelector('[data-cardfreed=\"{p2}\"]') || {{}}).innerText || ''") or ""))
    js(f"document.querySelector('[data-cardfreedok=\"{p2}\"]').click()"); settle(1)
    check("按「知道了」清掉提醒", "freed" not in card_of(p2) and not js(f"!!document.querySelector('[data-cardfreed=\"{p2}\"]')"))
    call("POST", f"/api/plan/{p7}", status="todo")
    js("localStorage.setItem('rooms.boardMode', JSON.stringify('canvas')); localStorage.setItem('rooms.boardGroup', JSON.stringify('rank'))"); reopen()
    js("document.querySelector('[data-zoom=\"in\"]').click()"); settle(0.4)          # 回到 120%
    # 開始做：確認窗寫清楚送去哪、內容是什麼；送出後房裡多一則使用者的訊息，還沒開始的改成進行中
    ok_btn = "[...document.querySelectorAll('.dialog button')].filter(b => b.textContent === '%s').pop().click()"
    n_rd = len(posts(rd))
    js(f"document.querySelector('[data-cardstart=\"{p2}\"]').click()"); settle(1)
    check("開始做先跳確認窗，寫明送去哪和內容", all(t in (js("[...document.querySelectorAll('.dialog')].pop().innerText") or "")
                                           for t in (rd, "專案丁", "季報", f"看板 {p2}", "照房裡的一般規則")))
    shot("個人：看板開始做確認窗")
    js(ok_btn % "取消"); settle(0.6)
    check("取消就不送", len(posts(rd)) == n_rd and card_of(p2)["status"] == "todo")
    js(f"document.querySelector('[data-cardstart=\"{p2}\"]').click()"); settle(1)
    js(ok_btn % "送出"); settle(1.5)
    got = posts(rd)
    check("送出：房裡多一則使用者的訊息，最後一行是看板卡號", len(got) == n_rd + 1 and got[-1]["from"] == "user"
          and "季報" in got[-1]["text"] and got[-1]["text"].splitlines()[-1] == f"看板 {p2}")
    check("送出後還沒開始的卡改成進行中", card_of(p2)["status"] == "doing")
    check("卡上記一筆已送出", f"已送出：{rd}" in (js(f"document.querySelector('[data-cardsent=\"{p2}\"]') && document.querySelector('[data-cardsent=\"{p2}\"]').textContent") or ""))
    js(f"document.querySelector('[data-rowstart=\"{p1}:3\"]').click()"); settle(1)
    js(ok_btn % "送出"); settle(1.5)
    got = posts(rd)[-1]
    check("一列的開始做：送到那一列的房，寫明是第幾列", "第 3 列" in got["text"] and "等法務回覆" in got["text"] and "畫草圖" not in got["text"])
    check("那一列改成進行中", card_of(p1)["rows"][2]["status"] == "doing")
    owner_was = call("GET", f"/api/rooms/{r1}")["owner"]
    call("POST", f"/api/rooms/{r1}/owner", session="a1")      # 前面的檢查換過專案甲的負責人：這裡固定成主持甲，檢查完換回去
    n_r1, n_rd = len(posts(r1)), len(posts(rd))
    js(f"document.querySelector('[data-cardstart=\"{p3}\"]').click()"); settle(1)
    check("連好幾間房：確認窗列出每間和全部", js("[...document.querySelectorAll('.dialog .pick div')].map(d => d.textContent).join('|')").count("|") == 2
          and "全部 2 間" in (js("[...document.querySelectorAll('.dialog')].pop().innerText") or ""))
    shot("個人：看板開始做選房間")
    js(f"[...document.querySelectorAll('.dialog .pick div')].find(d => d.textContent.startsWith('{r1}')).click()"); settle(0.2)
    js(ok_btn % "送出"); settle(1.5)
    check("選了一間只送那一間，@ 那間的負責人", len(posts(rd)) == n_rd and len(posts(r1)) == n_r1 + 1 and posts(r1)[-1]["text"].startswith("@主持甲"))
    call("POST", f"/api/rooms/{r1}/owner", session=owner_was)
    p6 = call("POST", "/api/plan", title="還沒想好放哪的事")["id"]
    until(f"!!document.querySelector('[data-cardstart=\"{p6}\"]')")
    js(f"document.querySelector('[data-cardstart=\"{p6}\"]').click()"); settle(1)
    check("沒有房間：確認窗說送給看板管理者", "看板管理者" in (js("[...document.querySelectorAll('.dialog')].pop().innerText") or ""))
    js(ok_btn % "送出"); settle(1.5)
    desk = next((r["room_id"] for r in call("GET", "/api/overview")["rooms"] if r.get("desk") == "r"), None)
    check("沒有房間的送到看板管理者的專屬管道", desk and any("還沒想好放哪的事" in e["text"] for e in posts(desk)))
    shot("個人：看板送出之後")
    key("Escape"); settle(0.3)
    check("Esc 關掉個人面板", not js("!!document.querySelector('.dialog.mep')"))
    call("POST", "/api/calendar", date="2030-03-04", title="成員登記的", **{"as": "a2"}); sync()
    open_cards = sum(1 for c in call("GET", "/api/plan")["cards"] if c["status"] != "done")
    check("成員新增後左欄跟著變：待辦、行程各幾項", js("document.querySelector('[data-mecount]') && document.querySelector('[data-mecount]').textContent") == f"待辦 {open_cards} · 行程 1"
          and "成員登記的" in (js("document.querySelector('[data-mecard]').title") or ""))
    check("個人按鈕：圖示＋字一行、數字一行，都水平置中", js("""(() => { const b = document.querySelector('[data-mecard]').getBoundingClientRect();
        const mid = r => (r.left + r.right) / 2, c = mid(b);
        const l = document.querySelector('[data-mecard] .me-l'), n = document.querySelector('[data-mecount]');
        const ic = l.querySelector('svg').getBoundingClientRect(), tx = l.querySelector('b').getBoundingClientRect();
        const line = { left: ic.left, right: tx.right };
        return Math.abs(mid(line) - c) < 1.5 && Math.abs(mid(n.getBoundingClientRect()) - c) < 1.5 && n.getBoundingClientRect().top >= tx.bottom - 1; })()"""))
    shot("左欄個人按鈕（待辦與行程）")
    call("POST", "/api/calendar/remove", id=call("GET", "/api/calendar")[0]["id"], **{"as": "a2"}); sync()
    check("行程變 0 就只寫待辦", js("document.querySelector('[data-mecount]').textContent") == f"待辦 {open_cards}")
    js("document.querySelector('[data-mecard]').click()"); settle(0.5)
    check("點個人按鈕打開個人面板", js("!!document.querySelector('.dialog.mep')"))
    key("Escape"); settle(0.3)
    call("POST", "/api/calendar", date="2030-03-04", title="成員登記的", **{"as": "a2"}); sync()
    call("POST", "/api/calendar/remove", id=call("GET", "/api/calendar")[0]["id"], **{"as": "a2"})


@section("管理 key", 26)
def _():
    helper()
    # key 總開關
    settle(1)
    js("store.set('keysOpen', false); drawQuota()"); settle(0.3)
    check("key 平時只有一顆「管理 key」、清單收著", js("!!document.querySelector('[data-keytoggle]') && !document.querySelector('[data-keycard]')")
          and "管理 key" in (js("document.querySelector('[data-keytoggle]').innerText") or ""))
    check("收著也看得出有問題：小鈕變紅、掛記號", js("document.querySelector('[data-keytoggle]').classList.contains('hot') && !!document.querySelector('[data-keymark]')"))
    shot("key收合")
    js("document.querySelector('[data-keytoggle]').click()"); settle(0.4)
    check("按「管理 key」展開清單、記在這台瀏覽器", js("!!document.querySelector('[data-keycard]') && store.get('keysOpen', false) === true"))
    check("展開後「管理 key」鈕換成整張卡，不留在上面", js("!document.querySelector('[data-keytoggle]') && !!document.querySelector('[data-keycard] [data-keyfold]')"))
    shot("key展開")
    check("左欄有 key 開關，只有尾三碼", js("(() => { const c = document.querySelector('[data-keycard]'); return c && c.innerText.includes('key1 …aaa') && c.innerText.includes('key2 …bbb'); })()"))
    check("頁面原始碼與畫面都沒有完整 key", "sk-or-v1" not in (js("document.documentElement.outerHTML") or ""))
    check("還沒切過時標出來", "還沒切過" in (js("document.querySelector('[data-keycard]').innerText") or ""))
    js("document.querySelector('[data-keycard]').click()"); settle(1.2)
    check("清單列出每個地方與實際尾碼", all(t in (js("document.querySelector('.keyp').innerText") or "") for t in ("判官甲", "主站乙", "…aaa")))
    cell = "(document.querySelector('.keyp [data-keycell=\"%s\"]') || {}).innerText || ''"
    check("每一格寫本週剩多少和到期日", all(t in js(cell % 1) for t in ("本週剩 $7.50／$10.00", "到期（剩 40 天）")))
    check("沒上限、沒到期日的照樣寫用了多少", all(t in js(cell % 2) for t in ("沒設額度上限", "$1.25", "沒有到期日")))
    shot("key清單切換前")
    js("document.querySelector('.keyp [data-key=\"2\"]').click()"); settle(0.5)
    check("切之前先確認", "全部換成 key2 …bbb" in (js("document.querySelector('.dialog:last-of-type h3') && [...document.querySelectorAll('.dialog h3')].pop().innerText") or ""))
    js("[...document.querySelectorAll('.dialog button')].find(b => b.textContent === '換').click()"); settle(1.5)
    check("真的換了檔案", open(raw).read().strip() == KB and f"P={KB}" in open(far).read() and f"Q={KA}" in open(far).read())
    check("按鈕亮在 key2", js("document.querySelector('.keyp [data-key=\"2\"]').classList.contains('on')"))
    check("每一處都打勾", js("document.querySelectorAll('.keyp .keybad').length === 0 && document.querySelectorAll('.keyp .keyok').length === 2"))
    shot("key清單切換後")
    open(raw, "w").write(KA)
    js("[...document.querySelectorAll('.keyp button')].find(b => b.textContent === '重查').click()"); settle(1.2)
    check("有一處被改回舊 key 看得出來", js("document.querySelector('.keyp [data-target=\"raw\"] .keybad') !== null"))
    js("document.querySelector('[data-keyscan]').click()")
    for _ in range(12):                                  # 掃描在背景跑，機器忙時要多等一下
        time.sleep(1)
        js("[...document.querySelectorAll('.keyp button')].find(b => b.textContent === '重查').click()"); settle(1.2)
        if "new.env" in (js("document.querySelector('.keyp').innerText") or ""):
            break
    check("掃描列出名單外的地方", "new.env" in (js("document.querySelector('.keyp').innerText") or ""))
    shot("key名單外")
    key("Escape"); settle(0.4)
    # 加 key：展開的清單底下「＋」，輸入名字和 key；存成下一號的檔（600），頁面只拿回尾三碼
    KC = "sk-or-v1-" + "c" * 61 + "ccc"
    js("document.querySelector('[data-keyadd]').click()"); settle(0.4)
    check("按「＋」跳出加 key 的表單，key 是密碼欄", js("document.querySelector('[data-keyform] [data-keysecret]').type") == "password"
          and not js("!!document.querySelector('.keyp')"))
    js("document.querySelector('[data-keyname]').value = '備用'"); js("document.querySelector('[data-keysecret]').focus()"); type_text(KC)
    shot("加key表單")
    js("document.querySelector('[data-keysend]').click()"); settle(1)
    check("新 key 存成 key3、權限 600", os.path.exists(keys_dir + "/key3") and open(keys_dir + "/key3").read().strip() == KC
          and os.stat(keys_dir + "/key3").st_mode & 0o777 == 0o600)
    check("卡上多一顆、只有名字和尾三碼", "備用 …ccc" in (js("document.querySelector('[data-keycard]').innerText") or "")
          and not js("!!document.querySelector('[data-keyform]')") and "sk-or-v1" not in (js("document.documentElement.outerHTML") or ""))
    js("document.querySelector('[data-keyadd]').click()"); settle(0.4)
    js("document.querySelector('[data-keysecret]').focus()"); type_text(KC)
    js("document.querySelector('[data-keysend]').click()"); settle(1)
    check("同一把 key 再加會被擋、表單留著", js("!!document.querySelector('[data-keyform]')") and not os.path.exists(keys_dir + "/key4"))
    key("Escape"); settle(0.3)
    shot("加key之後")
    # 更換這把 key：key2 正在用，換成 KD，檔案跟著換、舊的另存；換 key1（備用）只動備用那行
    KD, KE = "sk-or-v1-" + "d" * 61 + "ddd", "sk-or-v1-" + "e" * 61 + "eee"
    router.rows.update({KD: {"limit": 5, "limit_remaining": 5, "limit_reset": "weekly"}, KE: {"limit": None}})
    js("document.querySelector('[data-keycard]').click()"); settle(1.2)
    for slot, fresh in ((2, KD), (1, KE)):
        js(f"(document.querySelector('.keyp [data-keyreplace=\"{slot}\"]') || document.body).click()"); settle(0.4)
        if slot == 2:
            check("按「更換」跳出表單，key 是密碼欄", js("(document.querySelector('[data-keyreplaceform] [data-keysecret]') || {}).type") == "password")
            shot("更換key表單")
        js("(document.querySelector('[data-keyreplaceform] [data-keysecret]') || document.body).focus()"); type_text(fresh)
        js("(document.querySelector('[data-keyreplaceform] [data-keysend]') || document.body).click()"); settle(2)
    check("更換後各處換成新的、備用也換", open(raw).read().strip() == KD and f"P={KD}" in open(far).read() and f"Q={KE}" in open(far).read())
    check("舊的兩把另存、權限 600", sorted(n[:12] for n in os.listdir(keys_dir) if n.startswith("replaced-")) == ["replaced-aaa", "replaced-bbb"]
          and all(os.stat(os.path.join(keys_dir, n)).st_mode & 0o777 == 0o600 for n in os.listdir(keys_dir) if n.startswith("replaced-")))
    check("格子換成新尾碼與新額度，頁面沒有完整 key", all(t in js(cell % 2) for t in ("…ddd", "本週剩 $5.00／$5.00")) and "…eee" in js(cell % 1)
          and "sk-or-v1" not in (js("document.documentElement.outerHTML") or ""))
    shot("更換key之後")
    key("Escape"); settle(0.3)
    js("document.querySelector('[data-keyfold]').click()"); settle(0.4)
    check("按卡上的箭頭收回「管理 key」", js("!document.querySelector('[data-keycard]') && !!document.querySelector('[data-keytoggle]') && store.get('keysOpen', true) === false"))
    check("「管理 key」鈕撐滿左欄、文字置中", js("""(() => { const b = document.querySelector('[data-keytoggle]'), p = document.querySelector('.mebtn'); if (!b || !p) return false;
      const r = b.getBoundingClientRect(), q = p.getBoundingClientRect(), t = b.querySelector('span').getBoundingClientRect();
      const mid = [...b.children].reduce((a, n) => { const x = n.getBoundingClientRect(); return [Math.min(a[0], x.left), Math.max(a[1], x.right)]; }, [1e9, -1e9]);
      return Math.abs(r.width - q.width) < 3 && Math.abs((mid[0] + mid[1]) / 2 - (r.left + r.right) / 2) < 3; })()"""))


@section("開視窗的帳號", 7)
def _():
    helper()
    # 「開視窗」旁的帳號選單：小幫手說這種對話有兩個以上帳號才出現小箭頭，選了就帶帳號送出
    js("S.local.open = true")
    click(*center('[data-session="a1"] circle[fill^="url"]')); settle(0.6)
    check("Claude 有兩個帳號：開視窗旁有小箭頭", js("!!document.querySelector('.pop .openacct .acctarrow')"))
    js("document.querySelector('.pop .acctarrow').click()"); settle(0.4)
    check("箭頭選單列出帳號", js("[...document.querySelectorAll('.acctmenu button')].map(b => b.textContent).join(',')") == "claude,claude2")
    shot("開視窗帳號選單")
    js("[...document.querySelectorAll('.acctmenu button')].find(b => b.textContent === 'claude2').click()"); settle(1)
    got = json.load(open(opened_file, encoding="utf-8")) if os.path.exists(opened_file) else {}
    check("選了帳號就帶 account 送出", got == {"session": "a1", "account": "claude2"})
    check("選完選單收起來", js("!document.querySelector('.acctmenu') && !document.querySelector('.pop')"))
    os.remove(opened_file)
    click(*center('[data-session="a1"] circle[fill^="url"]')); settle(0.6)
    js("[...document.querySelectorAll('.pop button')].find(b => b.textContent === '開視窗').click()"); settle(1)
    got = json.load(open(opened_file, encoding="utf-8")) if os.path.exists(opened_file) else {}
    check("直接按開視窗不帶帳號（照預設）", got.get("session") == "a1" and not got.get("account"))
    check("Codex 只有一個帳號：沒有小箭頭", js("(() => { const b = openBtn({ session: 'zz-codex', kind: 'codex', name: 'c' }); return b.tagName === 'BUTTON' && !b.querySelector('.acctarrow'); })()"))
    js("S.local.window_accounts = { claude: ['claude'], codex: [] }")
    click(*center('[data-session="a1"] circle[fill^="url"]')); settle(0.6)
    check("Claude 只有一個帳號：沒有小箭頭", js("!document.querySelector('.pop .acctarrow') && [...document.querySelectorAll('.pop button')].some(b => b.textContent === '開視窗')"))
    key("Escape"); settle(0.4)
    js("S.local.open = false")


def blank_core():
    """剛裝好的樣子：一個對話、一間房都沒有。"""
    stop_core()
    env["ROOMS_DATA"] = tempfile.mkdtemp(prefix="blank-", dir=data)
    start_core()
    ws.cdp("Page.reload"); wait_load()


def check_new_talk(mobile):
    label = "手機" if mobile else "電腦"
    press = tap if mobile else lambda sel: (click(*center(sel)), settle(0.8))
    big = "#emptyMap [data-newtalk]"
    fits = """(() => { const r = document.querySelector('.newtalk').getBoundingClientRect();
        return r.left >= 0 && r.top >= 0 && r.right <= innerWidth && r.bottom <= innerHeight; })()"""
    sent = lambda: json.load(open(opened_file, encoding="utf-8")) if os.path.exists(opened_file) else {}
    device(mobile)
    blank_core()
    # 小幫手沒開
    centred = """(() => { const n = document.querySelector('#emptyMap .emptytalk'); if (!n) return false;
        const r = n.getBoundingClientRect(), s = $('stage').getBoundingClientRect();
        return Math.abs(r.left + r.right - s.left - s.right) < 3 && Math.abs(r.top + r.bottom - s.top - s.bottom) < 3; })()"""
    until(centred)
    check(label + "空地圖：中間有「開一個新對話」和說明", visible(big) and "自動出現在這裡" in js("$('emptyMap').innerText") and js(centred))
    check(label + "小幫手沒開：大按鈕底下先說", "本機小幫手" in js("$('emptyMap').innerText"))
    shot(label + "空地圖沒有小幫手")
    press(big); until("!!document.querySelector('.newtalk .nohelper code')")
    check(label + "小幫手沒開：按了說明怎麼開，沒有「開視窗」", "bin/rooms-dispatch" in (js("document.querySelector('.newtalk').innerText") or "")
          and not visible("#newTalkGo") and js(fits))
    shot(label + "開新對話沒有小幫手")
    back()
    check(label + "返回關掉說明", not visible(".newtalk"))
    # 小幫手開了
    helper()
    until("S.local && !document.querySelector('#emptyMap small')")
    shot(label + "空地圖")
    press(big); until("!!document.querySelector('#newTalkGo')")
    accounts = "[...document.querySelectorAll('.newtalk [data-pick=account] button')].map(b => b.textContent).join()"
    check(label + "選單：預設 Claude、列出兩個帳號", js("document.querySelector('.newtalk [data-pick=kind] .on').textContent") == "Claude"
          and js(accounts) == "claude,claude2" and js(fits))
    if mobile:
        check("手機：說清楚視窗開在電腦上", "不是這支手機" in js("document.querySelector('.newtalk').innerText"))
    press(".newtalk [data-pick=account] [data-value=claude2]")
    js("$('newTalkFolder').value = '/沒有這裡'")
    shot(label + "開新對話選單")
    press("#newTalkGo"); until("!!document.querySelector('.newtalk .bad')?.textContent")
    check(label + "資料夾不對：原因寫在表單裡，填的還在", "沒有這個資料夾" in js("document.querySelector('.newtalk .bad').textContent")
          and js("$('newTalkFolder').value") == "/沒有這裡" and js("document.querySelector('.newtalk [data-pick=account] .on').textContent") == "claude2")
    js("$('newTalkFolder').value = '~/專案'")
    press("#newTalkGo"); until("!document.querySelector('.newtalk')")
    check(label + "送出種類、帳號、資料夾", sent() == {"kind": "claude", "account": "claude2", "cwd": "~/專案"})
    until("!!document.querySelector('#loose [data-session=new-claude]')")
    check(label + "開好出現在沒進房，大按鈕收起來", visible("#loose [data-session=new-claude]") and not visible(big))
    # 有對話之後從頂列開
    if mobile:
        check("手機頂列：沒有另外塞一顆", not visible("#newTalk"))
        press("#newRoom")
        js("[...document.querySelectorAll('.dialog .row button')].find(b => b.textContent === '改開新對話').id = 'switchTalk'")
        shot("手機開房間表單")
        press("#switchTalk")
    else:
        press("#newTalk")
    until("!!document.querySelector('#newTalkGo')")
    press(".newtalk [data-pick=kind] [data-value=codex]")
    check(label + "Codex 只有一個帳號：不列帳號", js(accounts) == "")
    press("#newTalkGo"); until("!!document.querySelector('#loose [data-session=new-codex]')")
    check(label + "從頂列開 Codex，不填資料夾", sent() == {"kind": "codex", "account": "", "cwd": ""} and visible("#loose [data-session=new-codex]"))
    shot(label + "開好後")
    if mobile:                                     # 清單那一頁也有
        for sid in ("new-claude", "new-codex"):
            call("POST", "/api/off", session=sid, on=1)
        sync(); tap("#fit")
        check("手機清單：沒有對話時也有按鈕", visible("#mobileRooms [data-newtalk]"))
        shot("手機空清單")
    else:                                          # 有房間但沒有人：放低，不蓋住房間
        call("POST", "/api/rooms", name="空房")
        for sid in ("new-claude", "new-codex"):
            call("POST", "/api/off", session=sid, on=1)
        sync()
        check("電腦：有空房時按鈕放低、不擋地圖", js("$('emptyMap').classList.contains('low')") and visible(big)
              and js("getComputedStyle($('emptyMap')).pointerEvents") == "none")
        shot("電腦有空房")


@section("開新對話（電腦）", 11)
def _():
    check_new_talk(False)


@section("開新對話（手機）", 13)
def _():
    check_new_talk(True)


def tour_wait():
    for _ in range(40):
        if js("!!document.querySelector('.driver-popover')"):
            return True
        settle(0.5)
    return False
def tour_prog():
    return js("(document.querySelector('.driver-popover-progress-text') || {}).textContent") or ""
def tour_next():
    was = tour_prog()
    click(*center('.driver-popover-next-btn'))
    end = awake.now + 3                     # driver.js 換步有動畫：等進度數字變了、新的說明框出來
    while awake.now < end and (tour_prog() == was or not center('.driver-popover-next-btn')):
        time.sleep(0.03)
    settle(0.3)


def snap():
    return js("JSON.stringify({sel: S.sel, mode: S.mode, multi: [...S.multi], wins: Object.keys(S.wins).sort(), layers: S.layers.length, typed: [...document.querySelectorAll('.win .wform textarea')].map(b => b.value)})")
def open_topic(tid):
    js("document.getElementById('help').click()"); settle(0.3)
    js(f"document.querySelector('#helpPanel [data-topic=\"{tid}\"]').click()"); tour_wait(); settle(0.5)
def title():
    return js("document.querySelector('.driver-popover-title').textContent")
def goto(n):                                   # 從第 1 步走到第 n 步
    while int(tour_prog().split("/")[0]) < n:
        tour_next()


def topic_text(tid):
    return js(f"tourSteps([TOUR_TOPICS.find(t => t.id === '{tid}')]).map(s => s.title + (typeof s.text === 'function' ? s.text() : s.text)).join(' ')")


@section("導覽：手機走一趟", 8, slow=True)
def _():
    device(True)
    check_tour(True, tour_fixture())


@section("導覽：電腦走一趟", 6, slow=True)
def _():
    device(False)
    check_tour(False, tour_fixture())


@section("導覽：完整介紹", 18, slow=True)
def _():
    helper()
    call("POST", "/api/register", session="a5", kind="codex", name="閒人")
    call("POST", "/api/off", session="a5", on=1); sync()
    # 「?」：如何使用（導覽）
    ws.cdp("Emulation.setDeviceMetricsOverride", width=1400, height=900, deviceScaleFactor=1, mobile=False)
    ws.cdp("Network.enable")
    js("window.addEventListener('error', e => { window.__err = e.message; })")
    TOTAL = js("tourSteps(TOUR_TOPICS).length")
    TOPICS = js("TOUR_TOPICS.map(t => t.name)")
    check("導覽有 17 個主題、每個至少一步", len(TOPICS) == 17 and js("TOUR_TOPICS.every(t => tourSteps([t]).length > 0)"))
    ws.cdp("Network.setBlockedURLs", urls=["*cdnjs.cloudflare.com*"])          # 離線：載不到 driver.js 時改用頁面裡的對話框
    js("document.getElementById('help').click()"); settle(0.4)
    check("按「?」打開如何使用，還沒開始導覽", js("document.getElementById('helpPanel') !== null && document.getElementById('helpPanel').querySelector('h3').textContent") == "如何使用"
          and not js("!!document.querySelector('.driver-popover') || tourActive()"))
    check("面板有完整介紹和每個主題", js("!!document.getElementById('tourAll')") and js("document.querySelectorAll('#helpPanel [data-topic]').length") == len(TOPICS))
    shot("如何使用面板")
    js("document.getElementById('tourAll').click()"); settle(1.5)
    check("載不到 driver.js 時用頁面裡的對話框", js("!!document.getElementById('tourPlain')") and f"1 / {TOTAL}" in js("document.getElementById('tourPlain').innerText"))
    js("[...document.querySelectorAll('#tourPlain button')].find(b => b.textContent === '下一步').click()"); settle(0.2)
    check("離線版可以下一步", f"2 / {TOTAL}" in js("document.getElementById('tourPlain').innerText"))
    key("Escape"); settle(0.3)
    check("離線版 Esc 關掉", js("document.getElementById('tourPlain')") is None and js("tourActive()") is False)
    ws.cdp("Network.setBlockedURLs", urls=[])
    js("document.getElementById('help').click()"); settle(0.3)
    key("Escape"); settle(0.3)
    check("面板按 Esc 關掉", js("document.getElementById('helpPanel')") is None)

    js("document.getElementById('help').click()"); settle(0.3)
    js("document.getElementById('tourAll').click()")
    check("完整介紹：driver.js 載入後開始", tour_wait())
    check("完整介紹：進度的總步數是所有主題加起來", tour_prog().strip() == f"1 / {TOTAL}")
    check("導覽標出房間時，畫布不會把超出範圍的房間切掉", js("getComputedStyle(document.getElementById('svg')).overflow") == "visible"
          and js("!!document.querySelector('#svg > .driver-active-element')"))
    seen_titles, n = [], 1
    while True:
        seen_titles.append(js("document.querySelector('.driver-popover-title').textContent"))
        if seen_titles[-1] in ("維修與常駐：兩個職位鈕", "點開職位鈕", "指定：選一個對話", "卸任與換人"):
            shot("職位-導覽-" + seen_titles[-1].split("：")[0])
        if seen_titles[-1] == "指定：選一個對話":
            check("導覽示範指定清單（只看不指定）", js("!!document.querySelector('.dialog .pick')"))
        if js("document.querySelector('.driver-popover-next-btn').textContent") == "完成":
            break
        tour_next(); n += 1
        if n > TOTAL + 2:
            break
    check("完整介紹：一步不少走完，最後一顆鈕是「完成」", n == TOTAL and len(seen_titles) == TOTAL)
    check("完整介紹：每個主題的每一步都出現過", seen_titles == js("tourSteps(TOUR_TOPICS).map(s => s.title)"))
    click(*center('.driver-popover-next-btn')); settle(0.5)
    check("按「完成」收掉", not js("!!document.querySelector('.driver-popover')") and js("tourActive()") is False)
    js("document.getElementById('help').click()"); settle(0.3)
    js("document.getElementById('tourAll').click()"); tour_wait(); settle(0.4)
    tour_next(); tour_next()
    check("導覽中走了幾步", tour_prog().strip() == f"3 / {TOTAL}")
    key("Escape"); settle(0.6)
    check("導覽中按 Esc 關掉", not js("!!document.querySelector('.driver-popover')") and js("tourActive()") is False)
    js("document.getElementById('help').click()"); settle(0.3)
    js("document.getElementById('tourAll').click()"); tour_wait(); settle(0.3)
    click(*center('.driver-popover-close-btn')); settle(0.5)
    check("導覽中按 × 關掉", not js("!!document.querySelector('.driver-popover')") and js("tourActive()") is False)
    js("document.getElementById('help').click()"); settle(0.3)
    js("document.getElementById('tourAll').click()"); tour_wait(); settle(0.3)
    click(*json.loads(js("""(() => { const out = (x, y) => [...document.querySelectorAll('.driver-active-element, .driver-popover')].every(n => {
        const r = n.getBoundingClientRect(); return x < r.left - 20 || x > r.right + 20 || y < r.top - 20 || y > r.bottom + 20; });
        return JSON.stringify([[700, 450], [200, 800], [1200, 800], [1200, 200]].find(p => out(...p))); })()"""))); settle(0.6)
    check("導覽中點旁邊關掉", not js("!!document.querySelector('.driver-popover')") and js("tourActive()") is False)


@section("導覽：各主題", 41, slow=True)
def _():
    helper()
    call("POST", "/api/register", session="a5", kind="codex", name="閒人")
    call("POST", "/api/off", session="a5", on=1); sync()
    # 單一主題：說話，標出底下的「送到」
    js("document.getElementById('help').click()"); settle(0.3)
    js("document.querySelector('#helpPanel [data-topic=\"talk\"]').click()"); tour_wait(); settle(0.6)
    nt = js("tourSteps([TOUR_TOPICS.find(t => t.id === 'talk')]).length")
    check("主題「說話」：進度只算這個主題", tour_prog().strip() == f"1 / {nt}")
    check("標出「送到」", js("document.querySelector('#target').classList.contains('driver-active-element')"))
    shot("導覽：送到")
    key("Escape"); settle(0.5)
    # 單一主題：本機小幫手，有圖
    js("document.getElementById('help').click()"); settle(0.3)
    js("document.querySelector('#helpPanel [data-topic=\"helper\"]').click()"); tour_wait(); settle(0.4)
    nh = js("tourSteps([TOUR_TOPICS.find(t => t.id === 'helper')]).length")
    check("主題「本機小幫手」：進度只算這個主題", tour_prog().strip() == f"1 / {nh}")
    check("小幫手第一步寫出現在有沒有開", ("正在跑" if js("!!S.local") else "偵測不到") in js("document.querySelector('.driver-popover-description').innerText"))
    tour_next(); settle(0.5)
    check("小幫手圖：popover 裡有 SVG，五個功能、核心都畫出來", js("""(() => { const v = document.querySelector('.driver-popover svg'); const t = v ? v.textContent : '';
        return !!v && ['瀏覽器', '本機小幫手', '開成員視窗', '打開房間資料夾', '讀帳號額度', '啟動／停止本機工具', 'acc 目標與建議', '房間核心', '房間、訊息、成員'].every(x => t.includes(x)); })()"""))
    check("小幫手圖：畫在畫面裡、沒被切掉", js("""(() => { const p = document.querySelector('.driver-popover').getBoundingClientRect(), v = document.querySelector('.driver-popover svg').getBoundingClientRect();
        return v.width > 300 && p.left >= 0 && p.right <= innerWidth && p.top >= 0 && p.bottom <= innerHeight; })()"""))
    shot("導覽：本機小幫手的圖")
    tour_next(); settle(0.3)
    check("小幫手最後一步寫出指令", "bin/rooms-dispatch" in js("document.querySelector('.driver-popover-description').innerText") and "bin/room local" in js("document.querySelector('.driver-popover-description').innerText"))
    key("Escape"); settle(0.5)
    # 說話：真的選房、打開對話視窗、打 @ 跳出名單；結束後一切還原
    js("S.sel = null; S.mode = null; render()"); settle(0.3)
    base = snap()
    open_topic("talk")
    check("說話：第一步替你選了一間房（送到顯示那間房）", js("!!S.sel") and js("document.getElementById('targetName').textContent") != "")
    goto(3); settle(0.3)
    check("說話：真的打開了對話視窗並標出來", js("document.querySelectorAll('.win').length") == 1 and js("document.querySelector('.win').classList.contains('driver-active-element')"))
    goto(4); settle(0.3)
    check("說話：標出視窗自己的輸入框", js("document.querySelector('.win .wform textarea').classList.contains('driver-active-element')"))
    goto(5); settle(0.3)
    check("說話：標出視窗自己的附檔鈕", js("document.querySelector('.win .wclip').classList.contains('driver-active-element')"))
    goto(6); settle(0.5)
    check("說話：視窗的輸入框打了 @、名單真的跳出來並標出來", js("document.querySelector('.win .wform textarea').value") == "@" and js("document.getElementById('suggest').style.display") == "block"
          and js("document.querySelectorAll('#suggest div').length") >= 2 and js("document.getElementById('suggest').classList.contains('driver-active-element')"))
    shot("導覽：說話的真視窗與@名單")
    tour_next(); settle(0.4)
    check("說話：下一步名單收起來、輸入框清空", js("document.getElementById('suggest').style.display") == "none" and js("document.querySelector('.win .wform textarea').value") == "")
    check("說話：標出視窗裡的「搜尋」", js("((document.querySelector('.driver-active-element') || {}).dataset || {}).act") == "find")
    key("Escape"); settle(0.8)
    check("說話：中途按 Esc，視窗關回去、選取與輸入原樣還原", snap() == base)
    open_topic("talk")
    n_talk = js("tourSteps([TOUR_TOPICS.find(t => t.id === 'talk')]).length")
    goto(n_talk); settle(0.3)
    check("說話：走到最後一步視窗已關回去", js("document.querySelectorAll('.win').length") == 0)
    tour_next(); settle(0.8)
    check("說話：做完整個主題，狀態還原", snap() == base)
    # 點成員選單、整理面板這類「真的打開」的步驟，結束後面板都收掉
    open_topic("top")
    goto(js("tourSteps([TOUR_TOPICS.find(t => t.id === 'top')]).findIndex(s => s.title === '下線 N') + 1")); settle(0.4)
    check("狀態列：下線 N 真的打開了整理面板並標出來", js("document.querySelector('.tidy-pop') !== null") and js("document.querySelector('.tidy-pop').classList.contains('driver-active-element')"))
    key("Escape"); settle(0.8)
    check("狀態列：中途關掉，整理面板收掉", js("document.querySelector('.tidy-pop')") is None and snap() == base)
    # 決策模型
    open_topic("judge")
    check("決策模型：第一步標題寫「決策模型（判官）」", "決策模型（判官）" in title())
    judge_txt = js("tourSteps([TOUR_TOPICS.find(t => t.id === 'judge')]).map(s => s.title + (typeof s.text === 'function' ? s.text() : s.text)).join(' ')")
    check("決策模型：講到 OpenRouter key、三個環境變數、關掉的方法、沒 key 的退路", all(k in judge_txt for k in ("OpenRouter", "ROOMS_JUDGE_KEY_FILE", "ROOMS_JUDGE_KEY", "OPENROUTER_API_KEY", "ROOMS_JUDGE=off", "不留資料", "叫醒房間的負責人", "工具把關不能用")))
    check("決策模型：講到五件事（沒 @、@ 別人影響到 B、送出前檢查、負責人申請、工具把關）", all(k in judge_txt for k in ("沒有 @", "沒有點你的名", "授權", "原話", "工具把關")))
    shot("導覽：決策模型")
    key("Escape"); settle(0.6)
    # 雲端助理
    open_topic("cloud")
    cloud_txt = js("tourSteps([TOUR_TOPICS.find(t => t.id === 'cloud')]).map(s => s.title + (typeof s.text === 'function' ? s.text() : s.text)).join(' ')")
    check("雲端助理：三種接法、金鑰、環境變數、已知問題、README 章節都寫了", all(k in cloud_txt for k in ("檸檬黃", "Ed25519", "bin/room pubkey", "ROOMS_SLACK_MEMBERS", "ROOMS_FIRE_MEMBERS", "Fire URL", "Tailscale", "從網路連進來", "只能從 Slack 叫醒的助手", "平時睡著、只能用網址叫醒的助手")))
    goto(4); settle(0.4)
    shot("導覽：雲端助理")
    key("Escape"); settle(0.6)
    # 近期功能寫進電腦版的「？」：私訊、通知與設定、手機與 App 三個主題，其他的併在原主題裡
    js("document.getElementById('help').click()"); settle(0.3)
    check("電腦「？」有私訊、通知與設定、手機與 App 三個主題", js("['dm', 'settings', 'phone'].every(id => document.querySelector(`#helpPanel [data-topic=\\\"${id}\\\"]`))"))
    key("Escape"); settle(0.3)
    for tid, words in (("dm", ("輸入框左邊這顆", "按「私訊」", "訊息標題列的名字", "背景成員和遠端成員", "小泡泡", "小紅點", "主動私訊", "正在回答…", "立刻送", "不能立刻送", "成員自己的視窗")),
                       ("talk", ("時間旁邊會出現「回覆」", "跳到那間房的那一則", "輸入框貼上截圖", "把檔案拖進視窗", "程式碼、表格", "電腦視窗", "原話查到", "查無", "原本的檔名", "負責人排第一")),
                       ("view", ("點空白處取消選取",)), ("member", ("做事中先不打擾",)), ("join", ("--worktree", "room merge", "沒合的東西")),
                       ("pending", ("超過三條",)),
                       ("settings", ("不分層", "記下名稱和網址", "正開著那個對話", "送一則測試", "@ 別人", "語言", "成員上下文", "有新版本", "重新載入", "連線中斷", "上面「設定」、下面「?」", "密碼管理程式標成機密的不送", "狀態通知上的「傳到電腦」", "展開「通知裝置與對話框」")),
                       ("phone", ("常駐連線", "跳出式（緊急）", "保持喚醒", "修改連線", "語言跟著核心", "room handoff", "傳到電腦", "這台的鑰匙", "點空白", "按住 0.6 秒", "直接拖", "長按職位鈕拿起時震動"))):
        text = topic_text(tid)
        check(f"電腦「？」{tid}：寫到 " + "、".join(words), all(w in text for w in words))
    open_topic("settings")
    goto(js("tourSteps([TOUR_TOPICS.find(t => t.id === 'settings')]).findIndex(s => s.title === '語言') + 1")); settle(0.4)
    check("通知與設定：真的打開設定面板並標出語言", js("!!document.querySelector('.mobilePanel .line.driver-active-element [data-lang]')"))
    shot("導覽：設定裡的語言")
    key("Escape"); settle(0.8)
    check("通知與設定：中途關掉，設定面板收掉", js("document.querySelector('.mobilePanel')") is None and snap() == base)
    open_topic("dm")
    check("私訊：標出成員選單的「私訊」", js("!!document.querySelector('#memberMenu [data-dm].driver-active-element')"))
    shot("導覽：私訊")
    key("Escape"); settle(0.8)
    check("私訊：中途關掉，選單收掉", js("document.getElementById('memberMenu')") is None and snap() == base)
    check("本機工具：寫明右邊是放本機網頁、拖到房間接上", all(k in js("JSON.stringify(tourSteps([TOUR_TOPICS.find(t => t.id === 'tools')]).map(s => s.title + s.text))") for k in ("＋ 加工具", "拖到房間上", "room tools", "◆")))
    # 左邊的面板：每個項目各一步，標出行程卡
    js("document.getElementById('help').click()"); settle(0.3)
    js("document.querySelector('#helpPanel [data-topic=\"left\"]').click()"); tour_wait(); settle(0.4)
    left_titles = js("tourSteps([TOUR_TOPICS.find(t => t.id === 'left')]).map(s => s.title)")
    check("「左邊的面板」涵蓋等你決定、個人、OpenRouter key、帳號額度", all(any(k in x for x in left_titles) for k in ("等你決定", "個人", "OpenRouter key", "額度")))
    tour_next(); settle(0.5)
    check("個人那一步講行程與待辦、標出個人面板", js("document.querySelector('.driver-popover-title').textContent") == "個人：行程與待辦"
          and js("!!document.querySelector('.dialog.mep')")
          and all(k in (js("document.querySelector('.driver-popover-description').textContent") or "") for k in ("行程", "記事本", "看板", "看板管理者")))
    shot("導覽：左邊的個人")
    key("Escape"); settle(0.5)
    # 每個有 sel 的步驟，選到的元件都是有效的選擇器
    check("每一步的選擇器都寫得對", js("TOUR_TOPICS.every(t => t.steps.every(s => { try { if (typeof s.sel === 'string') document.querySelector(s.sel); return true; } catch (e) { return false; } }))"))
    # 有開小幫手時，說現在有在跑
    check("沒標到的元件放在中間", js("(() => { const s = tourSteps([TOUR_TOPICS.find(t => t.id === 'left')]).find(x => x.title === 'OpenRouter key：切換'); return tourText(s, null).includes('本機小幫手開著'); })()"))


@section("全名與視窗大小", 10)
def _():
    # 全名開關：短名與全名
    call("POST", "/api/register", session="long1", kind="claude", name="這是一個非常長的對話名稱AAAA")
    call("POST", "/api/touch", session="long1"); sync()
    js("localStorage.removeItem('rooms.fullNames')"); js("document.getElementById('nameSwitch') && document.getElementById('nameSwitch').click()"); settle(0.2)
    chip = lambda: js("(document.querySelector('#outside [data-session=\"long1\"]') || {}).textContent") or ""
    if js("localStorage.getItem('rooms.fullNames')") == "true":
        js("document.getElementById('nameSwitch').click()"); settle(0.2)
    check("全名關著：只顯示開頭", chip().startswith("這是一個非") and "…" in chip() and "AAAA" not in chip())
    js("document.getElementById('nameSwitch').click()"); settle(0.3)
    check("全名打開：顯示完整名字", "這是一個非常長的對話名稱AAAA" in chip() and js("document.getElementById('nameSwitch').classList.contains('on')"))
    js("document.getElementById('nameSwitch').click()"); settle(0.3)
    check("再按一次回到短名", "AAAA" not in chip() and js("localStorage.getItem('rooms.fullNames')") == "false")
    # 對話視窗：能拖到頂列上面、能拉大、最小是預設大小
    js("localStorage.removeItem('rooms.winGeo')")
    for _ in range(3):
        if js("document.querySelectorAll('.win').length"):
            break
        js(f"openWin({json.dumps(r1)})"); settle(1)
    winbox = lambda: js("(() => { const b = document.querySelector('.win').getBoundingClientRect(); return [b.left, b.top, b.width, b.height]; })()")
    h0 = js("(() => { const b = document.querySelector('.win header .t').getBoundingClientRect(); return [b.left, b.top]; })()")
    hx, hy = h0[0] + 20, h0[1] + 8                 # 按在標題字上：標題列右邊是按鈕（工具、搜尋…），按鈕不拖視窗
    drag((hx, hy), (hx + 60, 12))
    check("視窗拖到最上面（在頂列上面）停得住", winbox()[1] <= 1 and winbox()[1] < js("document.getElementById('top').offsetHeight"))
    check("標題列沒有離開畫面", js("document.querySelector('.win header').getBoundingClientRect().top >= 0"))
    settle(1.2)                                   # 等一輪更新：不會被推回頂列底下
    check("更新後還在最上面", winbox()[1] <= 1)
    b0 = winbox()
    drag(center('.win .rz[data-dir="se"]'), (b0[0] + b0[2] + 120, b0[1] + b0[3] + 90))
    b1 = winbox()
    check("拉右下角視窗變大", b1[2] >= b0[2] + 100 and b1[3] >= b0[3] + 80)
    shot("拉大的對話視窗")
    drag(center('.win .rz[data-dir="se"]'), (b1[0] + 100, b1[1] + 100))
    b2 = winbox()
    check("縮小不會小過 460×420", abs(b2[2] - 460) <= 1 and abs(b2[3] - 420) <= 1)
    sync()
    check("更新後大小還在", abs(winbox()[2] - 460) <= 1)
    drag(center('.win .rz[data-dir="se"]'), (b2[0] + 700, b2[1] + 600))
    b3 = winbox()
    check("拉大的尺寸記在這個瀏覽器", js("Object.keys(JSON.parse(localStorage.getItem('rooms.winGeo') || '{}')).length") >= 1 and b3[2] > 600)
    js("Object.keys(S.wins).forEach(closeWin)"); settle(0.5)


# 上面那排人再多，最後新開的也看得到、拖得動
def spawn(a, b):
    for i in range(a, b):
        call("POST", "/api/register", session=f"n{i}", kind="claude", name=f"新開成員{i}")
        call("POST", "/api/touch", session=f"n{i}")
    sync()
def last_chip_ok():
    return js("""(() => { const c = [...document.querySelectorAll('#loose .lchip')].pop(), o = document.getElementById('loose');
        const b = c.getBoundingClientRect(), v = o.getBoundingClientRect();
        return b.left >= v.left - 1 && b.right <= v.right + 1 && b.top >= v.top - 1 && b.bottom <= v.bottom + 1 && b.right <= innerWidth; })()""")
def to_end():
    js("(() => { const o = document.getElementById('loose'); o.scrollTop = o.scrollHeight; o.scrollLeft = o.scrollWidth; })()"); settle(0.3)
# 上面那排：職位鈕、下線、「沒進房：」固定在左邊，捲沒進房那塊時它們不動、看得到、點得到
def fixed_ok():
    return js("""(() => { const ns = [...document.querySelectorAll('#outfix > *')].filter(n => n.offsetWidth && !n.classList.contains('sep'));
        return ns.length >= 3 && ns.every(n => { const b = n.getBoundingClientRect(), t = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);
            return b.left >= 0 && b.right <= innerWidth && b.top >= 0 && t && n.contains(t); }); })()""")
# 手機：依目前可見的晶片中線分群
ROWS = """(() => { const o = document.getElementById('outside'), v = document.getElementById('loose').getBoundingClientRect();
    const ns = [...document.querySelectorAll('#outfix > *, #loose .lchip')].filter(n => n.offsetWidth && !n.classList.contains('sep')).map(n => n.getBoundingClientRect())
        .filter(b => b.bottom > v.top && b.top < v.bottom);
    const ys = ns.map(b => (b.top + b.bottom) / 2).sort((a, b) => a - b);
    return ys.filter((y, i) => i === 0 || y - ys[i - 1] > 8).length; })()"""   # 中線相差 8px 以上算另一行


# 用實際位置分行，也點測晶片兩端，避免邊界正確但被遮住。
# 右上角：「設定」疊在「?」正上方、右緣對齊，沒進房清單讓出這一欄
def check_corner(label):
    got = js("""(() => { const r = id => $(id).getBoundingClientRect(), font = id => getComputedStyle($(id)).fontSize,
        s = r('deskSettings'), h = r('help'), l = r('loose'), t = r('top'), n = r('newRoom');
        return { right: Math.abs(s.right - h.right) < 1, inside: s.top >= t.top && h.bottom <= t.bottom,
                 height: s.height === n.height && h.height === n.height, square: h.width === h.height,
                 font: ['deskSettings', 'help'].every(id => font(id) === font('newRoom')),
                 top: s.top - t.top, aligned: s.top === n.top, gap: h.top - s.bottom,
                 clear: Math.min(s.left, h.left) - l.right }; })()""")
    check(label + "：設定在說明鈕正上方、右緣對齊", got["gap"] >= 0 and got["right"])
    check(label + "：兩顆鈕在頂列內", got["inside"])
    check(label + "：設定、說明和開房間同高", got["height"])
    check(label + "：字級跟開房間相同、說明鈕等寬高", got["font"] and got["square"])
    check(label + "：設定上緣跟開房間對齊、距頂至少 4px", got["aligned"] and got["top"] >= 4)
    check(label + "：設定和說明鈕相隔至少 4px", got["gap"] >= 4)
    check(label + "：右欄離清單含捲軸至少 8px", got["clear"] >= 8)


def check_top(count, width):
    ws.cdp("Emulation.setDeviceMetricsOverride", width=width, height=900, deviceScaleFactor=1, mobile=False)
    settle()
    js("$('loose').scrollTop = 0"); settle()
    label = f"電腦 {width} 寬 {count} 人"
    layout = js("""(() => {
        const rect = n => n.getBoundingClientRect(), mid = b => b.top + b.height / 2;
        const fixed = [...document.querySelectorAll('#top .title, #newRoom, #newTalk, #hiddenRooms, #fit, #outfix > :not(.sep)')];
        const boxes = fixed.map(rect), first = boxes[0], list = $('loose'), v = rect(list);
        const chips = [...list.querySelectorAll('.lchip')].map(rect), rows = [];
        for (const b of chips) {
            if (!rows.length || Math.abs(rows.at(-1)[0].top - b.top) > 1) rows.push([]);
            rows.at(-1).push(b);
        }
        const right = v.left + list.clientWidth;
        return {
            width: innerWidth,
            three: rows.filter(([b]) => b.top < v.bottom).length === 3 && rect($('top')).height <= 108,
            fixed: first.left < 24 && fixed.at(-1).id === 'nameSwitch' &&
                [...boxes, chips[0]].every((b,i) => Math.abs(mid(b)-mid(first)) < 5 &&
                    (!i || (b.left >= boxes[i-1].right && b.left - boxes[i-1].right < 30))),
            aligned: rows.slice(1).every(([b]) => Math.abs(b.left - first.left) < 1),
            packed: rows.every((row,i) => row.at(-1).right <= right + 1 &&
                (!i || right - rows[i-1].at(-1).right < row[0].width + 8)),
        };
    })()""")
    check(label + "：頂列正好三行", layout["width"] == width and layout["three"])
    check(label + "：固定鈕依序排，第一顆緊接全名", layout["fixed"])
    check(label + "：從第二行起每行左緣對齊房間", layout["aligned"])
    check(label + "：每行放不下下一顆（含 8px 間距）才換行", layout["packed"])
    visible = """(() => {
        const rect = n => n.getBoundingClientRect(), v = rect($('loose'));
        const hit = n => {
            const b = rect(n), y = b.top + b.height / 2;
            return [b.left+2, b.right-2].every(x => n.contains(document.elementFromPoint(x,y)));
        };
        const chips = [...document.querySelectorAll('#loose .lchip')].filter(n => {
            const b = rect(n);
            // 已經捲到固定首行背後的晶片不在可見範圍。
            return b.bottom > v.top && b.top < v.bottom && (n.closest('.chip-head') || b.bottom > v.top + 28);
        });
        const fixed = [...document.querySelectorAll('#newRoom, #newTalk, #hiddenRooms, #fit, #outfix .gchip, #outfix .tchip, #nameSwitch')];
        return new Set(chips.map(n => Math.round(rect(n).top))).size === 3 && fixed.every(hit) &&
            chips.every(n => rect(n).top >= v.top && rect(n).bottom <= v.bottom && hit(n));
    })()"""
    check(label + "：頂端晶片完整、固定鈕可點", js(visible))
    check_corner(label)
    if width == 1400:
        shot(f"電腦頂列{count}人")
    js("$('loose').scrollTop = ($('loose').scrollHeight - $('loose').clientHeight) / 2"); settle()
    check(label + "：捲到中間晶片完整、固定鈕可點", js(visible))
    if width == 1400 and count == 300:
        shot("電腦頂列300人捲到中間")
    to_end()
    check(label + "：捲到底看見最後一顆、晶片完整、固定鈕可點", last_chip_ok() and js(visible))


count_visible = """(() => { const s = $('stage').getBoundingClientRect();
    return [...document.querySelectorAll('#svg [data-room]')].filter(n => { const b = n.getBoundingClientRect();
        return b.right > s.left && b.left < s.right && b.bottom > s.top && b.top < s.bottom; }).length; })()"""


@section("頂列", 80)
def _():
    # 前面留下的對話視窗、工具窄窗會蓋住頂列左邊和房間：先收掉，這段只看頂列
    js("Object.keys(S.wins).forEach(closeWin)")
    for _ in range(3):
        if js("getComputedStyle(document.getElementById('toolpane')).display") == "none":
            break
        key("Escape"); settle(0.4)

    # 清單只有一行時，頂列要容得下直排的兩顆鈕，畫面也跟著往下讓。
    ws.cdp("Emulation.setDeviceMetricsOverride", width=1400, height=900, deviceScaleFactor=1, mobile=False); settle()
    check_corner("電腦清單一行")
    check("電腦清單一行：畫面在頂列下方", js("$('loose').scrollHeight <= 28 && Math.abs($('stage').getBoundingClientRect().top - $('top').offsetHeight) < 1"))
    shot("電腦頂列一行")
    spawn(0, 60)
    # 窄版電腦會縮小左側按鈕間距，右欄仍要避開捲軸。
    ws.cdp("Emulation.setDeviceMetricsOverride", width=900, height=900, deviceScaleFactor=1, mobile=False); settle()
    check_corner("電腦 900 寬 60 人")
    check_top(60, 1400)
    check_top(60, 1100)
    check("畫面跟著頂列往下讓", js("Math.abs(document.getElementById('stage').getBoundingClientRect().top - document.getElementById('top').offsetHeight) < 1 && document.getElementById('top').offsetHeight > 44"))
    spawn(60, 300)
    check_top(300, 1100)
    check_top(300, 1400)
    js("$('loose').scrollTop = 0"); settle()
    lx, ly = center("#loose .lchip")
    ws.cdp("Input.dispatchMouseEvent", type="mouseWheel", x=lx, y=ly, deltaX=0, deltaY=120); settle(0.5)
    check("電腦：滾輪在晶片區直著捲", js("document.getElementById('loose').scrollTop") > 0)
    to_end()
    sync()
    check("300 人：更新後不會捲回去", last_chip_ok())
    shot("電腦頂列300人捲到底")
    js("document.getElementById('fit').click()"); settle(0.6)
    goal = js("""(() => { const g = document.querySelector('[data-room]'); const ps = g.querySelectorAll('polygon'); const p = ps[ps.length - 1];
        const b = p.getBoundingClientRect(); return [g.dataset.room, b.left + b.width / 2, b.top + b.height / 2]; })()""")
    check("全部看得到：房間在頂列底下", goal[2] > js("document.getElementById('top').offsetHeight"))
    drag(center('#outside [data-session="n299"]'), goal[1:]); settle(1.5)
    check("最後一個拖得進房", next(x for x in call("GET", "/api/overview")["agents"] if x["session"] == "n299")["room_id"] == goal[0])
    js("S.view.x = -100000; applyView()")
    check("壞視角：畫面內一間房都沒有", js(count_visible) == 0)
    sync()
    check("更新時自動找回畫面外的房間", js(count_visible) > 0)
    # 桌面小視窗擠滿，虛線房借的位移不能存進下次開啟的視角。
    call("POST", "/api/desk", session="m"); sync()
    ws.cdp("Emulation.setDeviceMetricsOverride", width=740, height=460, deviceScaleFactor=1, mobile=False)
    js("store.set('deskFloat:maintainer', null); fitAll()"); settle()
    old_view = js("store.get('view')")
    click(*center('[data-global="m"]')); settle()
    check("電腦：小視窗浮出專屬管道不擋房也不寫入暫時視角", js(float_hits) == 0 and js("store.get('view')") == old_view)
    click(*center('[data-global="m"]')); settle()
    check("電腦：收起專屬管道後房間還在", js(count_visible) > 0 and js("!$('deskFloat')"))


centered = """(() => {
    const rs = [...document.querySelectorAll('#svg [data-room]')].map(n => n.getBoundingClientRect());
    const l = Math.min(...rs.map(r => r.left)), t = Math.min(...rs.map(r => r.top));
    const r = Math.max(...rs.map(r => r.right)), b = Math.max(...rs.map(r => r.bottom));
    const top = $('top').getBoundingClientRect().bottom, bottom = $('bar').getBoundingClientRect().top;
    return rs.length === rooms().length && l >= 0 && r <= innerWidth && t >= top && b <= bottom &&
        Math.abs(l + r - innerWidth) < 6 && Math.abs(t + b - top - bottom) < 30 &&
        Math.max((r-l)/innerWidth, (b-t)/(bottom-top)) > .7;
})()"""


def hold_touch(start, end, photo=None, cancel=False, hold=MAP_HOLD_S):
    x, y = start
    def finger(kind, x, y):
        ws.cdp("Input.dispatchTouchEvent", type=kind, touchPoints=[dict(x=x, y=y)])
    finger("touchStart", x, y)
    time.sleep(hold)
    for i in range(1, 9):
        finger("touchMove", x+(end[0]-x)*i/8, y+(end[1]-y)*i/8)
        time.sleep(.03)
    if photo:
        shot(photo)
    ws.cdp("Input.dispatchTouchEvent", type="touchCancel" if cancel else "touchEnd", touchPoints=[])
    settle()

def has_actions(sel, *labels):
    words = js(f"document.querySelector({json.dumps(sel)})?.innerText") or ""
    return all(label in words for label in labels)

def tap_dropdown(button, menu=".menu-pop"):
    rect = js(f"document.querySelector({json.dumps(button)}).getBoundingClientRect().toJSON()")
    tap(button)
    return js(f"""(() => {{
        const b = {json.dumps(rect)}, m = document.querySelector({json.dumps(menu)})?.getBoundingClientRect();
        const top = $('top').getBoundingClientRect().bottom, bar = $('bar').getBoundingClientRect();
        const bottom = bar.height ? bar.top : innerHeight;
        return m && m.height > 0 && m.top >= top && m.bottom <= bottom && m.left >= 0 && m.right <= innerWidth
            && m.left < b.right && m.right > b.left
            && (m.top >= b.bottom && m.top - b.bottom <= 8 || m.bottom <= b.top && b.top - m.bottom <= 8);
    }})()""")


@section("手機首頁", 154, slow=True)
def _():
    helper()
    spawn(0, 300)
    for sid in ("m", "r"):
        call("POST", "/api/desk", session=sid)
    kit = call("POST", "/api/tools", name="測試儀表板", category="dashboard", url=BASE + "/")
    call("POST", "/api/register", session="hid-x", kind="codex", name="藏工")
    call("POST", "/api/register", session="a5", kind="codex", name="閒人")
    call("POST", "/api/off", session="a5", on=1)
    for title, status in (("網站改版", "doing"), ("季報", "blocked"), ("還沒想好放哪的事", "todo")):
        call("POST", "/api/plan", title=title, status=status, rooms=[r1])
    sync()
    desk = call("POST", "/api/desk", session="r")["room_id"]
    call("POST", f"/api/rooms/{desk}/post", text="這件我先看一下", **{"as": "r"}); sync()     # 職位鈕旁有一個未讀泡泡
    # 手機首頁（含 300 個沒進房的對話）：點清單進房，底下的輸入列跟著房間走。
    ws.cdp("Emulation.setDeviceMetricsOverride", width=412, height=860, deviceScaleFactor=1, mobile=True); settle(1)
    ws.cdp("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
    hidden = call("POST", "/api/rooms", name="手機隱藏測試")["room_id"]
    call("POST", f"/api/rooms/{hidden}/hide", hidden=1)
    call("POST", "/api/move", session="hid-x", room_id=r1)
    call("POST", "/api/touch", session="hid-x")
    call("POST", f"/api/rooms/{r1}/post", text="@user 首頁和對話都看得到嗎？", **{"as": "hid-x"}); sync()
    js("$('toast').style.display = 'none'")
    mobile_room = f'[data-chat="{r1}"]'
    check("手機：首頁收起左欄", not visible("#quota"))
    check("手機：預設地圖，收起清單和工具小球", visible("#stage") and not visible("#mobileRooms, #tooldock, #toolpane"))
    check("手機：進入地圖時全部房間置中", js(centered))
    shot("手機首頁")
    tap("#fit")
    check("手機：可切清單", visible(mobile_room) and not visible("#stage"))
    tap("#fit")
    check("手機：清單切回地圖時房間置中", visible("#stage") and js(centered))
    shot("手機切回地圖")
    roof = f'#svg [data-room="{r1}"] polygon:last-of-type'
    x, y = center(roof)
    pos = call("GET", f"/api/rooms/{r1}").get("pos")
    scale = js("S.view.k")
    gesture((x - 12, y, -18, 0), (x + 12, y, 18, 0))
    check("手機：雙指落在房間也能放大，不搬房、不開窗", js("S.view.k") > scale * 2 and not visible(".win")
          and call("GET", f"/api/rooms/{r1}").get("pos") == pos)
    x, y = center(roof)
    view = js("S.view")
    gesture((x, y, 32, -40))
    check("手機：單指從房間平移地圖", abs(js("S.view.x") - view["x"] - 32) < 2 and abs(js("S.view.y") - view["y"] + 40) < 2)
    tap("#fit"); tap("#fit")
    check("手機：平移縮放後再切回會重新置中", js(centered))
    unread = visible(".bubble.fixed .x")
    if unread:
        tap(".bubble.fixed .x")
    check("手機：能收起職位的未讀泡泡", unread and not visible(".bubble.fixed .x"))
    # 固定相機與兩個測試房的位置，其餘操作都送瀏覽器多點觸控。
    src, dst = [call("POST", "/api/rooms", name=n)["room_id"] for n in ("行動版設計", "驗收")]
    for rid, y in [(src, 0), (dst, 340)]:
        call("POST", f"/api/rooms/{rid}/pos", x=-1000, y=y)
    call("POST", "/api/register", session="phone-test", name="小青", kind="claude")
    call("POST", "/api/move", session="phone-test", room_id=src)
    call("POST", "/api/touch", session="phone-test")
    sync()
    js("S.view = {x:902, y:54, k:.8}; applyView()")
    dot = '#svg .dot[data-session="phone-test"] circle:last-of-type'
    roof_src = f'#svg [data-room="{src}"] polygon:last-of-type'
    roof_dst = f'#svg [data-room="{dst}"] polygon:last-of-type'
    x, y = center(dot)
    js("S.local.open = true; S.local.window_accounts.claude = ['claude','claude2']")
    touch_at(x+19, y)
    check("手機：成員縮小後仍可點到直徑 40px", has_actions(".pop", "小青", "改名"))
    touch_at(15, 510)
    tap(dot)
    check("手機：觸控點成員開同一份選單", has_actions(".pop", "小青", "私訊", "開視窗", "改名", "在做什麼", "更多"))
    shot("手機成員選單")
    check("手機：開視窗、換帳號入口", visible("#memberMenu .acctarrow") and has_actions("#memberMenu", "開視窗"))
    check("手機：換帳號選單緊貼箭頭且在畫面內", tap_dropdown("#memberMenu .acctarrow", ".acctmenu"))
    shot("手機換帳號選單")
    tap('.acctmenu [data-account="claude2"]')
    with open(opened_file, encoding="utf-8") as f:
        check("手機：小幫手用指定帳號開成員視窗", json.load(f) == {"session": "phone-test", "account": "claude2"})
    tap(dot)
    tap("#memberMore")
    check("手機：「更多」有其他操作", has_actions("#memberMenu", "@ 他", "移房", "勿擾", "標下線", "做事中先不打擾", "acc"))
    tap("#memberMenu [data-acc]")
    check("手機：成員 acc 讀到小幫手資料", has_actions(".accp", "我要整理標註"))
    tap(".accp .row button:last-child")
    tap(roof_src)
    check("手機：點房先選取並切換送到", visible("#roombar") and not visible(".win") and js("targetInfo().room") == src)
    check("手機：房間選單完整", has_actions("#roombar", "房間對話", "白板", "資料夾", "隱藏", "管理"))
    shot("手機房間選單")
    tap("#roomManage")
    check("手機：管理面板有房間設定", has_actions("#roomSettings", "改房名", "互相 @", "工具把關", "暫停", "多選", "刪除"))
    check("手機：工具把關選單緊貼按鈕原位且在畫面內", tap_dropdown("#roomSettings [data-gate]"))
    shot("手機工具把關選單")
    check("手機：工具把關三種模式", len(js("[...document.querySelectorAll('.menu-pop button')].map(b=>b.innerText)")) == 3)
    key("Escape"); settle()
    tap("#roombar .split-arrow")
    check("手機：隱藏並暫停", has_actions(".menu-pop", "隱藏並暫停"))
    key("Escape"); settle()
    tap("#roomManage"); tap("#roomSettings [data-hops]")
    tap(".dialog input"); type_text("23")
    tap(".dialog .row button:last-child"); sync()
    check("手機：互相 @ 上限存進核心", call("GET", f"/api/rooms/{src}").get("max_hops") == 23)
    tap("#roomBoard")
    check("手機：從功能列編輯白板", visible(".board-edit"))
    tap(".dialog .row button:first-child")
    tap("#viewChat")
    check("手機：房間對話才進滿版，只有共用輸入框", visible(".activeChat") and visible("#input")
          and not visible(".wform,#roombar") and js("[...document.querySelectorAll('textarea')].filter(n=>n.offsetWidth).length === 1"))
    tap(".activeChat header > button:last-child")
    tap("#roomManage"); tap("#addRooms")
    tap(roof_dst)
    check("手機：多選接在一起與批次刪除", has_actions("#roombar", "接在一起", "取消選取", "刪除"))
    touch_at(24, 310)
    x, y = center(roof_src)
    hold_touch((x, y), (x + 28, y), cancel=True)
    check("手機：取消拖曳不寫入", not js("S.dragging") and call("GET", f"/api/rooms/{src}")["pos"] == [-1000, 0])
    x, y = center(f'#svg [data-room="{src}"] .room-label')
    hold_touch((x, y), (x-48, y+20), "手機長按拖房中")
    sync()
    saved = call("GET", f"/api/rooms/{src}")["pos"]
    check("手機：長按房間標題不到 0.6 秒就能搬房，儲存位置", abs(saved[0] + 1060) < .01 and abs(saved[1] - 25) < .01)
    hold_touch(center(dot), center(roof_dst), "手機長按拖成員中")
    sync()
    check("手機：長按成員不到 0.6 秒就能拖進別房", any(m["session"] == "phone-test" for m in call("GET", f"/api/rooms/{dst}")["members"]))
    hold_touch(center(dot), center(f'#svg [data-seat="{src}"]'))
    sync()
    check("手機：拖到主持位上任", call("GET", f"/api/rooms/{src}")["owner"] == "phone-test")
    hold_touch(center(dot), (25, 335))
    sync()
    check("手機：拖到空白出房卸任", not call("GET", f"/api/rooms/{src}")["members"] and call("GET", f"/api/rooms/{src}")["owner"] == "user")
    hold_touch((20, 240), (315, 685))
    check("手機：長按空白拖框選多房", has_actions("#roombar", "選了 2 間", "接在一起"))
    touch_at(25, 335)
    tap("#mobileTools")
    ball = f'.tool-ball[data-tool="{kit["id"]}"] .orb'
    tap(ball)
    check("手機：工具球選單含開窗、分頁、編輯、刪除與接房", has_actions(".pop", "開窄窗", "開成分頁", "改", "刪", "接到房間"))
    key("Escape"); settle()
    hold_touch(center(ball), center(roof_dst), hold=.03)
    sync()
    check("手機：工具球直接拖進房間", dst in next(t for t in call("GET", "/api/tools") if t["id"] == kit["id"])["rooms"])
    back()
    check("手機：返回收起工具欄", not visible("#tooldock .tool-ball"))
    if visible(f'.bubble[data-bubble="{dst}"] .x'):
        tap(f'.bubble[data-bubble="{dst}"] .x')
    tap(f'#svg [data-room="{dst}"] [data-room-tool]')
    check("手機：點房間工具可開窗與拔除", has_actions(".pop", "開窄窗", "拿掉"))
    key("Escape"); settle()
    tap(roof_dst)
    tap("#viewChat")
    check("手機：對話列能點到已接工具", visible(".win [data-win-tool]"))
    tap('.win [data-act="manage"]')
    check("手機：對話管理也有相同房間設定", has_actions("#roomSettings", "互相 @", "改房名", "工具把關", "隱藏", "刪除"))
    check("手機：管理收起後工具把關選單仍緊貼原按鈕", tap_dropdown("#roomSettings [data-gate]"))
    check("手機：管理的把關選項未被遮罩擋住", visible(".menu-pop button") and not visible(".mobilePanel"))
    key("Escape"); settle()
    tap(".activeChat header > button:last-child")
    touch_at(25, 335)
    call("POST", "/api/tools/link", id=kit["id"], room_id=dst, on=0)
    sync()
    call("POST", "/api/move", session="m", room_id=dst); sync()
    # 這兩間房佔滿中間，左上角擺虛線房會蓋到「行動版設計」的房名。
    mobile_view = js("[S.view, store.get('view'), $('world').style.transform]")
    for sid, title, extra in (("r", "常駐", "資料夾"), ("m", "已進房的維修", "白板")):
        role = f'#outside [data-global="{sid}"]'
        desk_id = js(f"S.ov.rooms.find(r => r.desk === '{sid}').room_id")
        tap(role)
        check(f"手機：單點{title}顯示完整選項，不直接開對話", visible("#roombar") and not visible(".win")
              and has_actions("#roombar", "房間對話", extra, "私訊", "管理"))
        check(f"手機：{title}浮出專屬管道虛線房", visible("#deskFloat")
              and js(f"""!!document.querySelector('#deskFloat [data-desk-room="{desk_id}"] polygon[stroke-dasharray]')"""))
        check(f"手機：{title}虛線房不蓋住任何房間或房名", js(float_hits) == 0 and js("""(() => {
            const f = $('deskFloat').getBoundingClientRect(), bar = $('roombar').getBoundingClientRect();
            return f.top >= $('top').getBoundingClientRect().bottom && f.bottom <= bar.top && f.left >= 0 && f.right <= innerWidth &&
                [...document.querySelectorAll('#svg [data-room]')].every(n => { const b = n.getBoundingClientRect();
                    return f.right <= b.left || f.left >= b.right || f.top >= b.bottom || f.bottom <= b.top; });
        })()"""))
        check(f"手機：開{title}仍看得到原本兩間房、暫時視角不寫回", js(f"""['{src}', '{dst}'].every(id => {{
            const b = document.querySelector('#svg [data-room="' + id + '"]').getBoundingClientRect();
            return b.left >= 0 && b.right <= innerWidth && b.top >= $('top').getBoundingClientRect().bottom &&
                b.bottom <= $('roombar').getBoundingClientRect().top; }})""") and js("store.get('view')") == mobile_view[1])
        if sid == "m":
            shot("手機單點維修")
        tap(role)
        check(f"手機：再點{title}收起選項和虛線房", not visible("#roombar, #deskFloat, .win"))
        check(f"手機：收起{title}恢復原視角", js("[S.view, store.get('view'), $('world').style.transform]") == mobile_view)
    shot("手機收起維修")
    tap('[data-global="r"]')
    tap('[data-global="m"]')
    check("手機：直接切職位也不擋房", js(float_hits) == 0)
    tap("#roombar button:first-child")
    check("手機：選「房間對話」才打開維修的專屬管道對話", visible(".activeChat") and js("S.ov.rooms.find(r => r.room_id === chatId)?.desk === 'm'"))
    tap(".activeChat header > button:last-child")
    tap('[data-global="m"]')
    check("手機：切職位並看房間對話後收起也恢復原視角", js("[S.view, store.get('view'), $('world').style.transform]") == mobile_view)
    call("POST", "/api/move", session="m", room_id="")
    call("POST", "/api/move", session="phone-test", room_id="")
    for rid in (src, dst):
        call("POST", f"/api/rooms/{rid}/delete")
    sync()
    js("fitMobileMap()")
    tap("#hiddenRooms")
    row = f'[data-hidden-room="{hidden}"]'
    js(f"document.querySelector('{row}').scrollIntoView({{block:'center'}})")
    tap(row)
    check("手機：隱藏房縮圖、分組與操作", js("!!document.querySelector('.hid-thumb')?.getBoundingClientRect().width")
          and has_actions(".hid-pop", "照常運作", "暫停中", "房間對話", "改名", "工具把關", "暫停", "刪除"))
    check_hidden_actions(hidden)
    tap("#hiddenRooms")
    for button, content in (("#mobileNotes", mobile_room + " .light"), ("#hiddenRooms", row),
                            ("[data-tidy]", ".tidy-tools input"), ("#mobileTools", "#tooldock .tool-ball"),
                            ("#mobileSettings", ".mobilePanel [data-reload]"),
                            ("#mobileHelp", "#helpPanel [data-topic]"), ("#newRoom", ".topForm")):
        tap(button)
        opened = visible(content) and visible(button)
        if button == "#mobileNotes":
            shot("手機地圖提醒")
        if button == "[data-tidy]":
            check("手機：下線原面板含篩選和整理", visible(".tidy-tools select") and has_actions("#tidyPanel", "判官建議收起"))
        if button == "#mobileTools":
            check("手機：工具欄可捲動並有加工具入口", visible(".tool-col") and visible(".tool-ball:not([data-tool])"))
        tap(button)
        check("手機：地圖上開關 " + button, opened and visible("#stage") and not visible("#mobileRooms, .topForm"))
    # 手機的「？」：每個主題一段，近期功能都寫到
    tap("#mobileHelp"); tap("#helpText")
    check("手機「？」分段：房間、私訊、訊息、傳東西、通知與 App、成員、設定",
          js("[...document.querySelectorAll('#mobileRooms h4[data-help]')].map(h => h.dataset.help).join()") == "rooms,dm,message,pass,notify,member,settings")
    help_text = js("$('mobileRooms').textContent")
    for words in (("複製整則文字", "表格太寬"), ("取消選取", "先列這間房的人"), ("小泡泡", "小紅點", "主動私訊", "正在回答…", "立刻送", "成員自己的視窗", "背景成員和遠端成員"),
                  ("「手機」或「電腦」", "原話查到", "原本的檔名", "超過三條"), ("傳到手機", "傳到電腦", "這台的鑰匙"),
                  ("常駐連線", "跳出式（緊急）", "保持喚醒", "@ 別人"), ("做事中先不打擾", "獨立副本"), ("語言 Language", "成員上下文", "重新載入", "有新版本", "連線中斷", "長按職位鈕拿起時震動"),
                  ("按住 0.6 秒",)):
        check("手機「？」寫到 " + "、".join(words), all(w in help_text for w in words))
    shot("手機說明")
    check("手機「？」捲得到最後一段", js("(() => { const b = $('mobileRooms'); b.scrollTop = b.scrollHeight; const r = b.lastElementChild.getBoundingClientRect(); return b.scrollTop > 0 && r.bottom <= $('bar').getBoundingClientRect().top + 1; })()"))
    shot("手機說明：最後")
    tap("#mobileHelp")
    check("手機「？」：看全部文字時再按一次收起", not visible("#mobileRooms"))
    check("手機：全名開關在沒進房格子內", visible(".loose-label #nameSwitch") and js("$('nameSwitch').offsetWidth < 40"))
    full = js("store.get('fullNames', false)")
    tap("#nameSwitch")
    check("手機：全名開關可切換", js("store.get('fullNames', false)") != full)
    tap("#nameSwitch")
    js("$('loose').scrollLeft = 0")
    before_tap = js("$('input').value")
    tap("#loose .lchip")
    check("手機：沒進房也有成員選單，沒有誤按 @ 他", has_actions("#memberMenu", "沒進房", "改名", "更多")
          and js("$('input').value") == before_tap)
    key("Escape"); settle()
    tap("#fit")
    check("手機：下線在第一排、晶片佔滿寬", js("""$('loose').clientWidth >= innerWidth * .95 &&
          Math.abs(document.querySelector('[data-tidy]').getBoundingClientRect().top - $('mobileSettings').getBoundingClientRect().top) < 2"""))
    check("手機：清單看得到在線的人、最後一則、未讀與提醒", js(f"""(() => {{
        const row = document.querySelector('{mobile_room}');
        return row && ['藏工', '首頁和對話', '新', '@你'].every(x => row.innerText.includes(x)); }})()"""))
    check("手機：未進房的對話一次看得到至少六個", js("""[...document.querySelectorAll('#loose .lchip')].filter(n => {
        const b = n.getBoundingClientRect(), list = $('loose').getBoundingClientRect();
        return b.left >= list.left && b.right <= list.right && b.top >= list.top && b.bottom <= list.bottom;
    }).length >= 6"""))
    shot("手機清單")
    chat_count = """[...document.querySelectorAll('[data-chat]')].filter(n => { const b = n.getBoundingClientRect();
        return b.top >= $('top').getBoundingClientRect().bottom && b.bottom <= $('bar').getBoundingClientRect().top; }).length"""
    before = js(chat_count)
    tap('[data-global="m"]')
    check("手機：清單模式點職位鈕只出按鈕，不出現地圖房間", visible("#roombar") and visible(mobile_room) and not visible(".win")
          and not js("!!document.querySelector('#deskFloat')"))
    shot("手機清單點維修")
    tap('[data-global="m"]')
    check("手機：再按職位收起，畫面內房間數一樣", before > 0 and js(chat_count) == before and not visible(".win, #deskFloat, #roombar"))
    tap("#hiddenRooms")
    check("手機：隱藏的房間按鈕留在面板外", visible(row) and visible("#hiddenRooms"))
    tap("#hiddenRooms")
    check("手機：同一顆隱藏的房間按鈕收起", visible(mobile_room) and not visible(row))
    for button in ("#mobileHelp", "#mobileTools", "#mobileSettings", "#newRoom", "[data-tidy]"):
        tap(button)
        opened = visible(".topForm,.tidy-pop,#tooldock .tool-ball") or not visible(mobile_room)
        tap(button)
        check("手機：再按開關 " + button, opened and visible(mobile_room) and not visible(".topForm"))
    tap("#hiddenRooms")
    tap("#fit")
    check("手機：隱藏頁切回地圖再回清單", visible("#stage") and not visible("#mobileRooms"))
    tap("#fit")
    check("手機：地圖按鈕可回房間清單", visible(mobile_room))
    tap("#mobileMenu")
    check("手機：可打開左欄", visible("#mobileMenu") and visible("#quota [data-mecard]"))
    shot("手機左欄")
    check("手機：抽屜可見管理 key 與帳號額度", visible("#quota [data-keytoggle]") and visible("#quota .qcard .pct"))
    if visible("#quota [data-keytoggle]"):
        expanded = visible("#quota [data-keycard]")
        tap("#quota [data-keytoggle]")
        switched = visible("#quota [data-keycard]") != expanded
        tap("#quota [data-keytoggle]")
        check("手機：管理 key 同一顆按鈕可展開、收合", switched and visible("#quota [data-keycard]") == expanded)
    tap("#mobileMenu")
    check("手機：可收回左欄", not visible("#quota") and visible(mobile_room))
    js("(() => { const o = document.getElementById('loose'); o.scrollTop = 0; o.scrollLeft = 0; })()"); settle(0.3)
    check("手機：沒進房的對話排滿兩行（300 人）", js(ROWS) == 2 and js("(() => { const o = document.getElementById('loose'); return o.scrollHeight <= o.clientHeight + 1; })()"))
    check("手機：頂列不超過畫面兩成", js("document.getElementById('top').offsetHeight <= innerHeight * 0.2"))
    to_end()
    check("手機：上方列捲得到最後一個", last_chip_ok())
    check("手機：捲到底職位鈕、下線、沒進房：還在畫面內", fixed_ok())
    shot("手機上方列捲到底")

    tap("#mobileNotes")
    check("手機：只看亮燈房間", js("[...document.querySelectorAll('[data-chat]')].every(b => b.querySelector('.light'))") and visible(mobile_room))
    js(f"document.querySelector('{mobile_room}').scrollIntoView({{block:'center'}})")
    tap(mobile_room)
    check("手機：點房間讀到訊息和提醒", js("document.querySelector('.win .log').innerText.includes('首頁和對話')") and visible(".win .notes .nr"))
    check("手機：對話只有一組輸入和送出、可附檔", visible("#input") and visible("#send") and visible("#clip") and not visible(".win .wform"))
    check("手機：對話輸入列送到打開的房間", js(f"targetInfo().room === '{r1}' && $('targetName').innerText.includes('{r1}')"))
    shot("手機進房")
    check_notes_clamp("手機", r1)
    check("手機：輸入框佔畫面七成以上寬", js("document.getElementById('input').getBoundingClientRect().width >= innerWidth * 0.7"))
    # 提示（toast）不能壓在任何輸入框上：底下那欄、開著的對話視窗裡那格
    js("toast('送到 專案甲')"); settle(0.2)
    check("手機：提示不擋輸入框", js("""(() => { const t = document.getElementById('toast').getBoundingClientRect();
        return t.height > 0 && [...document.querySelectorAll('#input, .win textarea')].every(n => { const b = n.getBoundingClientRect();
            return b.bottom <= t.top || b.top >= t.bottom || b.right <= t.left || b.left >= t.right; }); })()"""))
    # 鍵盤打開：可見區域（visualViewport）變矮、版面高度不變（安卓 Chrome 預設 resizes-visual 就是這樣）。
    # headless 沒有螢幕鍵盤，用 CDP 在頁面裡把 visualViewport.height 改成 540 再送出 resize，跟鍵盤升起時瀏覽器送的一樣
    KB = 540
    js(f"""(() => {{ document.getElementById('input').focus();
        Object.defineProperty(visualViewport, 'height', {{ configurable: true, get: () => {KB} }});
        visualViewport.dispatchEvent(new Event('resize')); }})()"""); settle(0.5)
    kb_ok = js(f"""(() => {{ const bar = document.getElementById('bar').getBoundingClientRect(), i = document.getElementById('input'), r = i.getBoundingClientRect();
        const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
        return Math.abs(bar.bottom - {KB}) <= 1 && r.bottom <= {KB} && hit === i
            && document.querySelector('.win').getBoundingClientRect().bottom <= bar.top + 1
            && document.querySelector('.win .log').clientHeight >= 120; }})()""")
    check("手機鍵盤打開：輸入區貼在可見區域底部、沒被蓋住", kb_ok)
    check("手機：鍵盤打開仍看得到最下面一則", js("""(() => { const log = document.querySelector('.win .log');
        return log.scrollHeight - log.scrollTop - log.clientHeight < 3; })()"""))
    type_text("手機打字")
    key("Enter"); settle(0.5)
    check("手機：Enter 不送出（換行用）", js("document.getElementById('input').value").startswith("手機打字"))
    js("$('toast').style.display = 'none'")
    shot("手機鍵盤打開")
    BLUR = "(() => { const i = document.getElementById('input'); window.__blurs = 0; i.onblur = () => window.__blurs++; })()"
    js("document.getElementById('toast').style.display = 'none'"); js(BLUR)
    tap("#send")
    check("手機鍵盤開著點送出：輸入框不失焦、有送出", js("window.__blurs === 0 && document.activeElement === document.getElementById('input')")
          and js("document.getElementById('toast').style.display") == "block")
    check("手機：鍵盤開著在對話送出、訊息進了這間房", any(e.get("text") == "手機打字" for e in posts(r1))
          and js("$('input').value === '' && window.__blurs === 0"))
    type_text("@新開成員29"); settle(0.5)
    js(BLUR)
    check("手機：對話的 @ 名單整塊在鍵盤和輸入框上方", js("""(() => { const b = $('suggest').getBoundingClientRect();
        return b.height > 0 && b.top >= 0 && b.right <= innerWidth && b.bottom <= $('input').getBoundingClientRect().top; })()"""))
    tap("#suggest > div")
    check("手機鍵盤開著點 @ 名單：輸入框不失焦、名字填進去", js("window.__blurs === 0 && document.activeElement === document.getElementById('input')")
          and "@新開成員29" in js("document.getElementById('input').value") and js("document.getElementById('suggest').style.display") == "none")
    js("document.getElementById('input').onblur = null; document.getElementById('input').value = ''")
    js("delete visualViewport.height; visualViewport.dispatchEvent(new Event('resize')); document.activeElement.blur()"); settle(0.3)
    check("手機鍵盤收回：輸入區回到最底下", js("Math.abs(document.getElementById('bar').getBoundingClientRect().bottom - innerHeight) <= 1"))
    # 鍵盤收起後，即使已經打好字也不要主動叫出鍵盤。
    js("""window.__focusCalls = 0; const nativeFocus = HTMLElement.prototype.focus;
        HTMLElement.prototype.focus = function(...args) {
            if (this.matches('input,textarea')) window.__focusCalls++;
            return nativeFocus.apply(this, args);
        }""")
    tap('.win [data-act="find"]')
    check("手機：搜尋不主動叫鍵盤、只有搜尋輸入欄", visible(".find input") and not visible("#bar") and js("__focusCalls === 0"))
    tap(".find button:last-child")
    tap('.win [data-act="manage"]')
    check("手機：管理有暫停、換主持、移房和上下線", js("""(() => { const b = document.querySelector('.mobilePanel');
        return b && ['暫停', '換' + OWNER(), '移房', '標下線'].every(t => b.innerText.includes(t)); })()"""))
    for pause in (True, False):
        tap("#roomPause")
        sync()
        check("手機：暫停切換 " + str(pause), bool(call("GET", f"/api/rooms/{r1}").get("paused")) == pause)
        tap('.win [data-act="manage"]')
    for off in (True, False):
        if not off:
            tap(".mobilePanel .awayMore")                 # 下線之後收在「另 N 人下線」裡
        tap('.mobilePanel [data-member="hid-x"] button:last-child')
        sync()
        member = next(m for m in call("GET", f"/api/rooms/{r1}")["members"] if m["session"] == "hid-x")
        check("手機：下線切換 " + str(off), bool(member["off"]) == off)
        tap('.win [data-act="manage"]')
    tap('.mobilePanel [data-member="hid-x"] button:first-of-type')
    tap(".dialog .pick div:first-child")
    tap(".dialog .row button:last-child")
    sync()
    check("手機：點選移房", all(m["session"] != "hid-x" for m in call("GET", f"/api/rooms/{r1}")["members"]))
    tap('.win [data-act="manage"]')
    tap("#changeOwner")
    tap(".dialog .pick div:first-child")
    previous = call("GET", f"/api/rooms/{r1}")["owner"]
    tap(".dialog .row button:last-child")
    sync()
    check("手機：點選更換主持", call("GET", f"/api/rooms/{r1}")["owner"] != previous)
    tap(".win header > button:last-child")
    tap("#mobileNotes")
    js("$('input').value = '首頁收著鍵盤送出'")
    tap("#send")
    check("手機：首頁送給常駐不開視窗、不叫鍵盤", not visible(".win") and js("__focusCalls === 0 && !$('input').value && !typingOpen()")
          and any(e["text"] == "首頁收著鍵盤送出" for e in posts(js("S.ov.rooms.find(r => r.desk === targetInfo().sid).room_id"))))
    tap("#mobileMenu")
    tap("#quota [data-mecard]")
    tap("[data-metab=cal]")
    check("手機：行程日期、時間、標題和新增", all(visible(s) for s in ("[data-caldate]", "[data-caltime]", "[data-caltitle]", "[data-caladd]")))
    tap("[data-metab=todo]")
    tap("[data-todolayer=note]")
    check("手機：記事本不自動叫鍵盤", visible(".notebook") and js("__focusCalls === 0"))
    js("""HTMLElement.prototype.focus = nativeFocus; document.querySelector('.notebook').focus();
        Object.defineProperty(visualViewport, 'height', { configurable: true, get: () => 540 });
        visualViewport.dispatchEvent(new Event('resize'))"""); settle(0.5)
    check("手機：鍵盤打開，個人面板和記事本留在可見區", js("""['.mep','.notebook'].every(s => {
        const r = document.querySelector(s).getBoundingClientRect();
        return r.top >= 0 && r.bottom <= 540 && r.right <= innerWidth && r.height > 60; })"""))
    js("delete visualViewport.height; visualViewport.dispatchEvent(new Event('resize'))"); settle(0.3)
    js("store.set('boardMode', 'cols'); store.set('boardZoom', 1)")
    tap("[data-todolayer=board]")
    check("手機：看板直排可捲動", visible(".plan-cols .plan-card") and js("document.querySelector('.plan-stage').scrollWidth <= innerWidth"))
    check("手機：分欄標題可拖，卡片可收合、改房和開始做", js("""
        getComputedStyle(document.querySelector('.plan-cols .ptitle')).touchAction === 'none' &&
        ['[data-cardfold]', '[data-cardrooms]', '[data-cardstart]'].every(q=>document.querySelector(q))"""))
    shot("手機看板")
    check("手機：分欄可切畫布", visible("[data-boardmode]"))
    if visible("[data-boardmode]"):
        tap("[data-boardmode]")
        check("手機：看板畫布顯示卡片和縮放", visible(".plan-world .plan-card") and visible("[data-zoomlevel]"))
        shot("手機看板畫布")
        stage = "document.querySelector('.plan-stage')"
        left, top = js(f"[{stage}.getBoundingClientRect().left, {stage}.getBoundingClientRect().top]")
        y = js(origin)[1]
        gesture((left + 8, top + 150, 0, 44))
        check("手機：單指平移看板畫布", abs(js(origin)[1] - y - 44) < 2)
        gesture((left + 80, top + 140, -20, 0), (left + 240, top + 140, 20, 0))
        check("手機：雙指縮放看板", abs(js("store.get('boardZoom', 1)") - 1.25) < .03)
        tap("[data-zoom=reset]")
        pick = js("""(() => { const s = document.querySelector('.plan-stage').getBoundingClientRect();
            for (const n of document.querySelectorAll('.plan-world .plan-card:not(.behind)')) {
                const t = n.querySelector('.ptitle').getBoundingClientRect();
                if (t.left > s.left && t.right < s.right && t.top > s.top && t.bottom < s.bottom - 40)
                    return [n.dataset.card, n.offsetLeft, n.offsetTop];
            } })()""")
        if pick:
            cid, x0, y0 = pick
            at = center(f'[data-card="{cid}"] .ptitle')
            hold_touch(at, (at[0] + 24, at[1] + 32), "手機拖卡中", hold=.03)
        check("手機：直接拖卡並儲存位置", pick and card_of(cid).get("pos") == {"x": x0 + 24, "y": y0 + 32})
        check("手機：分類選單緊貼按鈕且在畫面內", tap_dropdown("[data-boardgroup]", "[data-groupmenu]"))
        tap("[data-pickgroup=status]")
        check("手機：看板可回分欄", visible(".plan-cols .plan-card"))

    js("document.querySelector('[data-cardstatus]').scrollIntoView({block:'center'})")
    card = js("document.querySelector('[data-cardstatus]').dataset.cardstatus")
    tap("[data-cardstatus]")
    tap("[data-pickstatus=ready]")
    check("手機：可點看板更改狀態", next(c for c in call("GET", "/api/plan")["cards"] if c["id"] == card)["status"] == "ready")
    tap(".me-close")
    tap("#mobileMenu")
    ws.cdp("Emulation.setTouchEmulationEnabled", enabled=False)


@section("橫拿", 2)
def _():
    # 橫拿的手機（寬 860、高 400、觸控）也是手機版
    ws.cdp("Emulation.setDeviceMetricsOverride", width=860, height=400, deviceScaleFactor=1, mobile=True)
    ws.cdp("Emulation.setEmitTouchEventsForMouse", enabled=True)
    ws.cdp("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5); settle(0.8)
    check("橫拿手機：用手機版", js("mobileLayout() && getComputedStyle(document.getElementById('bar')).display === 'grid'"))
    ws.cdp("Emulation.setTouchEmulationEnabled", enabled=False)
    ws.cdp("Emulation.setEmitTouchEventsForMouse", enabled=False)
    ws.cdp("Emulation.setDeviceMetricsOverride", width=1400, height=900, deviceScaleFactor=1, mobile=False); settle(0.8)
    js("fitAll()"); settle()
    shot("桌面功能對照")
    check("電腦：Enter 照舊送出", (js("document.getElementById('input').focus(); document.getElementById('input').value = 'x'; 1"), key("Enter"), settle(0.5),
          js("document.getElementById('input').value") == "")[-1])


@section("網路入口", 49, slow=True)
def _():
    spawn(0, 1)
    mobile_room = f'[data-chat="{r1}"]'
    # 從網路入口（要鑰匙）打開：每 2.5 秒的更新都拿到 401，問鑰匙的視窗只能有一個，不能一層層疊上來蓋住貼好的那層
    ws.cdp("Emulation.setDeviceMetricsOverride", width=412, height=860, deviceScaleFactor=1, mobile=True)
    ws.cdp("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
    abandoned = call("POST", "/api/rooms", name="全部下線")["room_id"]
    call("POST", "/api/move", session="n0", room_id=abandoned)
    call("POST", "/api/off", session="n0", on=1)
    good = call("POST", "/api/keys", identity="user", label="手機")["key"]
    ws.cdp("Page.navigate", url=f"http://127.0.0.1:{REMOTE}/"); time.sleep(8)
    dialogs = "document.querySelectorAll('.layer .dialog').length"
    check("網路入口沒鑰匙：問鑰匙的視窗只有一個", js(dialogs) == 1)
    def answer(text):
        js(f"(() => {{ const f = document.querySelector('.layer .dialog input'); f.value = {json.dumps(text)};"
           " [...document.querySelectorAll('.layer .dialog button')].find(b => b.textContent === '記住').click(); })()")
    answer("wrong-key"); time.sleep(1.5)
    check("鑰匙不對：再問一次並說不對，還是只有一個", js(dialogs) == 1 and "不對" in js("document.querySelector('.layer .dialog').textContent"))
    js("""(() => {
        const fetchPage = window.fetch;
        window.testEventStream = new AbortController();
        window.testOverviewCalls = 0;
        // 核心照常發 K0 的票，瀏覽器端模擬主機轉送，測試絕不碰真實的 key 與額度。
        window.helperTest = { tickets: 0, exchanges: 0, failed: false, expired: false };
        window.fetch = (url, opts) => {
            const u = new URL(url, location.origin), h = helperTest;
            if (u.port === "18800") {
                if (opts.credentials !== "include" || opts.redirect !== "error" || new Headers(opts.headers).has("Authorization")) h.failed = true;
                if (u.pathname === "/.rooms-ticket") {
                    h.exchanges++; h.expired = false;
                    if (!opts.body || opts.method !== "POST") h.failed = true;
                    return Promise.resolve(new Response(null, { status: 204 }));
                }
                if (h.expired) return Promise.resolve(new Response(null, { status: 403 }));
                if (opts.headers["X-Rooms-Local"] !== "1") h.failed = true;
                if (u.pathname === "/local/caps") return Promise.resolve(Response.json({open: true, window_batch: true, window_accounts: {claude:["甲","乙"]}}));
                if (u.pathname === "/local/tools/status") return Promise.resolve(Response.json({}));
                if (u.pathname === "/local/windows") return Promise.resolve(Response.json({}));
                if (u.pathname === "/local/clipboard") {
                    h.clip = JSON.parse(opts.body);
                    return Promise.resolve(Response.json(h.clipReply || { copied: true }));
                }
                if (u.pathname === "/local/open" || u.pathname === "/local/folder") {
                    h.last = JSON.parse(opts.body);
                    return Promise.resolve(Response.json({opened:true}));
                }
                if (u.pathname === "/local/accounts") return Promise.resolve(Response.json([
                    { name: "Claude", kind: "claude", usage: {five_hours: {used: 58}, week: {used: 27}} },
                    { name: "Codex", kind: "codex", usage: {five_hours: {used: 36}, week: {used: 12}} }]));
                if (u.pathname === "/local/keys") return Promise.resolve(Response.json({
                    configured: true, active: "1", keys: [{slot: "1", name: "工作", tail: "abc"}]}));
                h.failed = true;
                return Promise.resolve(new Response(null, {status: 403}));
            }
            if (u.pathname === "/api/tools/ticket" && JSON.parse(opts.body).id === "K0") h.tickets++;
            if (u.pathname === "/api/overview") window.testOverviewCalls++;
            if (url === "/api/events") opts = { ...opts, signal: AbortSignal.any([opts.signal, testEventStream.signal]) };
            return fetchPage(url, opts);
        };
    })()""")
    answer("  " + good[:20] + " " + good[20:] + "\n"); until(dialogs + " === 0 && !!(S.ov && S.ov.rooms.length)", 6)
    check("貼上時夾到空白也收：視窗關掉、讀得到房間", js(dialogs) == 0 and js("!!(S.ov && S.ov.rooms.length)"))
    shot("網路入口貼好鑰匙")
    check("手機：遠端首頁房間置中", js(centered))
    tap("#mobileMenu")
    check("手機：遠端個人抽屜顯示主機 key 與額度", visible("#quota [data-keytoggle]") and js("$('quota').innerText.includes('58%')"))
    shot("手機遠端個人")
    if visible("#quota [data-keytoggle]"):
        tap("#quota [data-keytoggle]")
        check("手機：遠端展開管理 key", visible("#quota [data-keycard] [data-key]"))
        tap("#quota [data-keytoggle]")
        tap("#quota .qcard .nm")
        check("手機：點帳號開額度選單", visible(".pop .acts"))
        key("Escape"); settle()
    js("Promise.all([refreshKeys(), refreshAccounts()])")
    check("手機：遠端共用一張工具票", js("helperTest.tickets === 1 && helperTest.exchanges === 1 && !helperTest.failed"))
    js("helperTest.expired = true; Promise.all([refreshKeys(), refreshAccounts()])")
    check("手機：授權過期只補一張票", js("helperTest.tickets === 2 && helperTest.exchanges === 2 && !helperTest.failed"))
    tap("#mobileMenu")
    check("手機：有全員下線的房，首頁附檔鈕仍點得到", js("""(() => { const b = $('clip').getBoundingClientRect();
        return b.width && document.elementFromPoint(b.x + b.width/2, b.y + b.height/2) === $('clip'); })()"""))
    tap("#fit")
    js(f"document.querySelector('{mobile_room}').scrollIntoView({{block:'center'}})")
    tap(mobile_room)
    check("手機：網路入口從清單進入指定房間", js(f"targetInfo().room === '{r1}'"))
    # CDP 代替系統選檔，從真正的觸控開始，檢查檔案清單和訊息指向同一份圖片。
    js("window.__picked = false; $('filepick').addEventListener('click', e => { window.__picked = true; e.preventDefault(); }, {once:true})")
    tap("#clip"); tap("[data-item=file]")
    check("手機：點附檔、選檔案會叫選檔器", js("__picked"))
    doc = ws.cdp("DOM.getDocument")["root"]["nodeId"]
    node = ws.cdp("DOM.querySelector", nodeId=doc, selector="#filepick")["nodeId"]
    png, second = shot("要傳的第一張"), shot("要傳的第二張")
    ws.cdp("DOM.setFileInputFiles", nodeId=node, files=[png, second]); settle(0.5)
    check("手機：迴紋針一次選兩個檔案", js("S.attach.map(a => a.name)") == [os.path.basename(f) for f in (png, second)]
          and js("document.querySelectorAll('#attach .chip').length") == 2)
    check("手機：選的截圖縮圖在輸入列上方", js("""(() => { const img = document.querySelector('#attach img'), r = img.getBoundingClientRect();
        return img.naturalWidth === 412 && r.bottom <= $('bar').getBoundingClientRect().top
            && document.elementFromPoint(r.x + r.width/2, r.y + r.height/2) === img; })()"""))
    tap("#send")
    until("!S.attach.length")
    files = call("GET", f"/api/rooms/{r1}/files")
    sent = posts(r1)[-1].get("files", [])
    check("手機：只附截圖也能送到房裡，資料夾和訊息的檔案一致", len(sent) == 2 and all(
          a["name"] == os.path.basename(path) and any(f["rel"] == a["rel"] and f["size"] == os.path.getsize(path) for f in files)
          for a, path in zip(sent, (png, second))))
    tap('.win [data-act="folder"]')
    check("手機：網路入口可直接瀏覽房間資料夾", visible(".mobilePanel a") and os.path.basename(png) in js("document.querySelector('.mobilePanel').innerText"))
    tap("#openHostFolder")
    check("手機：經 K0 請主機開資料夾", js("helperTest.last?.room_id") == r1)
    tap('.win [data-act="manage"]')
    member_sel = '.mobilePanel [data-member="a1"] > span'
    tap(member_sel)
    tap("#memberMenu .acctarrow")
    tap('.acctmenu [data-account="乙"]')
    check("手機：經 K0 在指定帳號開視窗", js("helperTest.last") == {"session": "a1", "account": "乙"} and not js("helperTest.failed"))
    tap(".win header > button:last-child")
    check_handoff(True, good)
    tap("#mobileMenu"); tap("#toComputer")
    check("手機：個人裡有「傳到電腦」", visible("#toComputerText"))
    js("$('toComputerText').focus()"); type_text("手機來的 $x`"); shot("傳到電腦")
    js("helperTest.clipReply = { copied: false, why: '要裝 xclip' }")
    tap("#toComputerSend"); settle()
    check("手機：電腦寫不進剪貼簿就說原因，文字留著", "要裝 xclip" in js("document.querySelector('.mobilePanel').innerText")
          and js("$('toComputerText').value") == "手機來的 $x`")
    js("helperTest.clipReply = null")
    tap("#toComputerSend"); until("!$('toComputerText')", 5)
    check("手機：傳到電腦經 K0 請小幫手寫剪貼簿，不經過核心", js("helperTest.clip") == {"text": "手機來的 $x`"} and not js("helperTest.failed")
          and js("!$('toComputerText')") and not call("GET", "/api/overview")["handoff"])
    js("mobileDrawer(false)"); settle()
    ws.cdp("Emulation.setTouchEmulationEnabled", enabled=False)
    ws.cdp("Emulation.setDeviceMetricsOverride", width=1400, height=900, deviceScaleFactor=1, mobile=False); settle()
    # 換成電腦寬度，頁面會問那間全員下線的房要不要清掉：跟這段無關，按留著（不再問），不然它蓋住輸入框
    keep = "[...document.querySelectorAll('.layer .dialog button')].find(b => b.textContent === '留著')"
    js("refresh()"); until(f"!!{keep}", 6); js(f"{keep}?.click()"); settle()
    check_handoff(False, good)
    ws.cdp("Emulation.setDeviceMetricsOverride", width=412, height=860, deviceScaleFactor=1, mobile=True)
    ws.cdp("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5); settle()
    size = 26 * 1024 ** 2
    uploaded = js(f"uploadOne({json.dumps(r1)}, {{ name: '手機.bin', file: new File([new Uint8Array({size})], '手機.bin') }})")
    check("網路入口用使用者鑰匙上傳超過 25 MB 的檔案", bool(uploaded) and uploaded["size"] == size)
    requests = js("testOverviewCalls")
    time.sleep(2.8)
    check("事件串流連上後停止每 2.5 秒拉總覽", js("testOverviewCalls") == requests)
    pushed = call("POST", "/api/rooms", name="串流更新")["room_id"]
    pushed_room = f"S.ov.rooms.some(r => r.room_id === {json.dumps(pushed)})"
    until(pushed_room, 1.5)
    check("網路入口收到事件後自動更新總覽", js(pushed_room))
    requests = js("testOverviewCalls")
    js("testEventStream.abort()")
    until(f"testOverviewCalls > {requests}")
    polled = call("POST", "/api/rooms", name="輪詢更新")["room_id"]
    polled_room = f"S.ov.rooms.some(r => r.room_id === {json.dumps(polled)})"
    until(polled_room)
    check("事件串流斷線後以輪詢更新總覽", js(polled_room))


@section("斷線（電腦）", 27, slow=True)
def _():
    device(False)
    check_link(False, r1)
    check_gateway_page(False)


@section("斷線（手機）", 26, slow=True)
def _():
    device(True)
    check_link(True, r1)
    check_gateway_page(True)


@section("下載（鑰匙）", 10)
def _():
    for mobile in (False, True):
        device(mobile)
        check_download(mobile, "鑰匙入口")


@section("名字與複製", 43)
def _():
    # 標題列的名字可點：放最後、開自己的房，不動到前面幾段的房間和成員
    for sid, name in (("na", "點名甲"), ("nb", "點名乙"), ("nc", "點名丙丁戊己")):
        call("POST", "/api/register", session=sid, kind="claude", name=name)
    name_room = call("POST", "/api/rooms", name="點名房", owner="na")["room_id"]
    for sid in ("na", "nb", "nc"):
        call("POST", "/api/move", session=sid, room_id=name_room, **{"as": sid})
    ov = call("GET", "/api/overview")
    boss = next((s for s, g in ov["globals"].items() if g["kind"] == "maintainer"), None)
    if not boss:
        boss = "m"
        call("POST", "/api/global", session=boss, kind="maintainer", alias="維修")
    boss_name = next(a["name"] for a in ov["agents"] if a["session"] == boss)
    call("POST", "/api/move", session=boss, room_id=name_room, **{"as": boss})
    for i in range(14):
        call("POST", f"/api/rooms/{name_room}/post", text=f"墊高的第 {i} 則，讓對話捲得動。", **{"as": "nb"})
    call("POST", f"/api/rooms/{name_room}/post", text=f"我是現任維修。", **{"as": boss})
    call("POST", f"/api/rooms/{name_room}/post", text=f"@點名甲 @點名丙丁戊己 @{boss_name} 看一下這份。", **{"as": "nb"})
    for i in range(3):
        call("POST", f"/api/rooms/{name_room}/post", text=f"後面的第 {i} 則。", **{"as": "nc"})
    for _mobile in (False, True):
        check_name_tap(_mobile, name_room)
    check_copy_msg(name_room, "nc")
    check_apk(name_room)


def run(name):
    """跑一段，回傳 (秒數, 對不上或出錯的原因)。一段出錯不擋其他段。"""
    expected, body = SECTIONS[name]
    done.clear()
    began, lost, wrong = time.monotonic(), awake.lost, ""
    try:
        fresh(name)
        body()
    except Exception as error:
        if tally.stopped:                             # 外面叫停：不是這一段的錯，整支收掉
            raise
        traceback.print_exc(file=sys.stdout)
        wrong = f"「{name}」中途出錯（跑了 {len(done)}／{expected} 項）：{type(error).__name__}: {str(error)[:200]}"
    else:
        if len(done) != expected:
            wrong = f"「{name}」跑了 {len(done)} 項，預計 {expected} 項：加減檢查就改它的 @section"
    took = time.monotonic() - began
    frozen = awake.lost - lost
    print(f"── {name}：{len(done)} 項，{took:.1f} 秒" + (f"（電腦凍住 {frozen:.0f} 秒）" if frozen >= 1 else ""), flush=True)
    return took, wrong


def work(names, share):
    """分組跑的其中一組：從共用的清單領一段、跑完把結果寫成檔，再領下一段。"""
    for name in names:
        try:
            os.close(os.open(os.path.join(share, name + ".taken"), os.O_CREAT | os.O_EXCL))
        except FileExistsError:
            continue
        text = io.StringIO()
        with contextlib.redirect_stdout(text):
            took, wrong = run(name)
        with open(os.path.join(share, name + ".tmp"), "w", encoding="utf-8") as fh:
            json.dump({"done": done, "wrong": wrong, "took": took, "text": text.getvalue()}, fh, ensure_ascii=False)
        os.replace(fh.name, os.path.join(share, name + ".json"))


def split(names, jobs):
    """開幾組同時跑，每組是這支腳本自己、自己的埠、核心和 Chrome；誰有空誰領下一段。"""
    for k in range(jobs):
        tally.require_free(*(port + 10 * k for port in (PORT, REMOTE, HELPER, DEBUG)))
    share = os.path.join(home, "share")
    os.mkdir(share)
    logs = [open(os.path.join(share, f"{k}.log"), "w+", encoding="utf-8") for k in range(jobs)]
    teams = [tally.spawn([sys.executable, os.path.abspath(__file__), "--share", share, "--only", ",".join(names)],
                         env=dict(os.environ, UI_CHECK_PORT=str(PORT + 10 * k), PYTHONIOENCODING="utf-8"), stdout=log, stderr=subprocess.STDOUT)
             for k, log in enumerate(logs)]
    left = list(names)
    while left:
        alive = any(team.poll() is None for team in teams)
        for name in [n for n in left if os.path.exists(os.path.join(share, n + ".json"))]:
            left.remove(name)
            with open(os.path.join(share, name + ".json"), encoding="utf-8") as fh:
                got = json.load(fh)
            print(got["text"], end="", flush=True)
            for item, ok in got["done"]:
                tally.add(item, ok)
            if got["wrong"]:
                tally.wrong.append(got["wrong"])
        if not alive:
            break
        time.sleep(0.1)
    if left:
        tally.wrong.append("沒跑到：" + "、".join(left))
    for k, (team, log) in enumerate(zip(teams, logs)):
        code = team.wait()
        log.seek(0)
        text = log.read()
        if code or text.strip():
            print(f"第 {k + 1} 組（結束碼 {code}）：\n{text}")


def free_mb():
    try:
        with open("/proc/meminfo") as fh:
            return next(int(line.split()[1]) // 1024 for line in fh if line.startswith("MemAvailable"))
    except (OSError, StopIteration):
        return None                                   # macOS 沒有 /proc：只看 CPU


def default_jobs():
    jobs, free = max(1, min(JOBS, (os.cpu_count() or 2) // 2)), free_mb()
    return jobs if free is None else max(1, min(jobs, (free - 1000) // TEAM_MB))      # 留 1 GB 給別的程式


def main():
    global home, throwaway, OUT, PORT, REMOTE, HELPER, DEBUG, BASE, env
    parse = argparse.ArgumentParser(description="介面的互動檢查")
    parse.add_argument("--only", default="", help="只跑名字裡有這些字的段，用逗號分開")
    parse.add_argument("--list", action="store_true", help="列出所有段名和項數")
    parse.add_argument("-j", "--jobs", type=int, default=0, help="分幾組同時跑（預設看 CPU 和記憶體，最多 %d 組）" % JOBS)
    parse.add_argument("--share", help=argparse.SUPPRESS)
    args = parse.parse_args()
    if args.list:
        print("\n".join(f"{name}（{expected} 項）" for name, (expected, _) in SECTIONS.items()))
        tally.finished = True
        return 0
    wanted = [w.strip() for w in args.only.split(",") if w.strip()]
    if args.share:
        names = wanted
    else:
        lost = [w for w in wanted if not any(w in name for name in SECTIONS)]
        if lost:
            tally.error = "沒有這個段：" + "、".join(lost) + "（--list 看段名）"
            sys.exit(tally.error)
        names = [name for name in SECTIONS if not wanted or any(w in name for w in wanted)]
    tally.expected = sum(SECTIONS[name][0] for name in names)
    if not args.share:
        tally.queue()
    home = tempfile.mkdtemp(prefix="rooms-ui-", dir=args.share and os.path.dirname(args.share))
    OUT = os.path.join(home, "shot")
    jobs = 1 if args.share else min(args.jobs or default_jobs(), len(names))
    PORT = tally.base_port(jobs)
    HELPER, DEBUG = PORT + 2, 9333 + PORT - 8795
    REMOTE = PORT + 1
    BASE = f"http://127.0.0.1:{PORT}"
    env = dict(clean(dict(os.environ)), ROOMS_PORT=str(PORT), ROOMS_REMOTE_PORT=str(REMOTE), ROOMS_JUDGE="off", ROOMS_LANG="zh", HELPER_PORT=str(HELPER), ROOMS_USER_ID="user", ROOMS_USER_NAME="使用者",
               PYTHONPATH=ROOT)
    if not args.share:
        print(f"暫存資料與截圖：{home}\n{len(names)} 段、{tally.expected} 項，{f'分 {jobs} 組同時跑' if jobs > 1 else '一段一段跑'}", flush=True)
    if jobs > 1:
        # 久的先跑，最後才不會剩一段長的在等
        split(sorted(names, key=lambda n: (n not in SLOW, -SECTIONS[n][0])), jobs)
        return tally.finish()
    tally.require_free(PORT, REMOTE, HELPER, DEBUG)
    throwaway = env["ROOMS_DATA"] = scratch()
    tally.folders.append(throwaway)
    start_core()
    start_chrome()
    if args.share:
        work(names, args.share)
        tally.finished = True
        return 0
    for name in names:
        wrong = run(name)[1]
        if wrong:
            tally.wrong.append(wrong)
    return tally.finish()


if __name__ == "__main__":
    sys.exit(main())
