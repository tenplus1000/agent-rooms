"""介面的互動檢查（不在 unittest 裡跑，要有 headless Chrome）：
另開一個用暫存資料的核心（8795），建假房間假成員，用 Chrome 除錯協定點、拖、打字，每步截圖。

  CHROME=/path/to/chrome-headless-shell python3 tests/ui_check.py
截圖在印出來的暫存資料夾裡。
"""
import base64, json, os, re, socket, subprocess, sys, tempfile, time, urllib.request
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "adapters", "codex_cli"))
from cli_bridge import WS  # noqa: E402

PORT = 8795
FAKE_LOCAL = """
import json, os
from rooms import local
waiting = [{"id": "s1", "title": "這個對話改掛到「甲」？", "reason": "連續 3 個", "evidence": []},
           {"id": "s2", "title": "這個對話改掛到「乙」？", "reason": "連續 3 個", "evidence": []}]
local.caps = lambda: {"acc": True, "jl": True, "window_accounts": {"claude": ["claude", "claude2"], "codex": ["codex"]}}
OPENED = os.environ["OPENED_FILE"]               # 「開視窗」送來的對話與帳號寫進這個檔，測試讀它
def open_window(session, account=""):
    json.dump({"session": session, "account": account}, open(OPENED, "w", encoding="utf-8"))
    return {"opened": True}
local.open_window = open_window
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
local.tool_status = lambda: {}
accts = [{"name": "claude", "kind": "claude", "home": "/h/.claude", "warn": 80, "running": 1, "running_names": ["工人A"],
          "usage": {"five_hours": {"used": 85, "resets_at": "2026-10-28T20:00:00+00:00"}, "week": {"used": 30}}},
         {"name": "codex", "kind": "codex", "home": "/h/.codex", "warn": 80, "running": 0, "usage": {"error": "這個帳號沒有登入"}}]
local.accounts_view = lambda force=False: accts
from rooms import quota
def upsert(d):
    accts.append({"name": d["name"], "kind": d["kind"], "home": d["home"], "warn": 80, "running": 0, "usage": {}})
quota.upsert = upsert
local.serve(8797)
"""
data = tempfile.mkdtemp(prefix="rooms-ui-")
OUT = os.path.join(data, "shot")
print("暫存資料與截圖：", data)
REMOTE = 8796
env = dict(os.environ, ROOMS_DATA=data, ROOMS_PORT=str(PORT), ROOMS_REMOTE_PORT=str(REMOTE), ROOMS_JUDGE="off", ROOMS_USER_ID="user", ROOMS_USER_NAME="使用者",
           PYTHONPATH=ROOT)
core = subprocess.Popen([sys.executable, "-m", "rooms.server"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(1.2)
BASE = f"http://127.0.0.1:{PORT}"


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


import urllib.parse  # noqa: E402


def call_raw(method, path, **p):
    """跟 call 一樣，但被擋下時回 (狀態碼, 內容)，用來檢查核心拒絕。"""
    p.setdefault("as", "user")
    req = urllib.request.Request(BASE + path, data=json.dumps(p).encode(), method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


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

import glob  # noqa: E402
H = os.environ.get("CHROME") or next(iter(sorted(glob.glob(os.path.expanduser(
    "~/.cache/ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell")))), "")
if not H:
    sys.exit("找不到 headless Chrome：用 CHROME=<路徑> 指定")
chrome = subprocess.Popen([H, "--no-sandbox", "--hide-scrollbars", "--remote-debugging-port=9333", "--window-size=1400,900",
                           f"--user-data-dir={data}/chrome", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(1.5)


class TcpWS(WS):
    def __init__(self, url):
        host, rest = url[len("ws://"):].split("/", 1)
        h, p = host.split(":")
        self.timeout, self.buf, self.serial = 30, b"", 0
        self.sock = socket.create_connection((h, int(p)))
        self.deadline = time.monotonic() + 30
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET /{rest} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {key}\r\n\r\n").encode())
        while b"\r\n\r\n" not in self.buf:
            self._read()
        self.buf = self.buf.split(b"\r\n\r\n", 1)[1]

    def cdp(self, method, **params):
        self.serial += 1
        rid = self.serial
        self.deadline = time.monotonic() + 30
        self.send({"id": rid, "method": method, "params": params})
        while True:
            msg = self.recv()
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg.get("result", {})


page = [t for t in json.loads(urllib.request.urlopen("http://127.0.0.1:9333/json").read()) if t["type"] == "page"][0]
ws = TcpWS(page["webSocketDebuggerUrl"])
ws.cdp("Emulation.setEmulatedMedia", features=[{"name": "prefers-reduced-motion", "value": "reduce"}])   # 系統設了減少動態：導覽換步不播動畫
ws.cdp("Page.navigate", url=BASE + "/")
time.sleep(2.5)
shot_n = [0]


def shot(name):
    shot_n[0] += 1
    png = base64.b64decode(ws.cdp("Page.captureScreenshot")["data"])
    path = f"{OUT}-{shot_n[0]}-{name}.png"
    open(path, "wb").write(png)
    print("截圖", path)


def js(expr):
    got = ws.cdp("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
    return got.get("result", {}).get("value")


def center(selector):
    return js(f"""(() => {{ const n = document.querySelector({json.dumps(selector)}); if (!n) return null;
        const b = n.getBoundingClientRect(); return [b.left + b.width / 2, b.top + b.height / 2]; }})()""")


def mouse(kind, x, y, mods=0):
    ws.cdp("Input.dispatchMouseEvent", type=kind, x=x, y=y, button="left", clickCount=1, modifiers=mods)


def click(x, y):
    mouse("mousePressed", x, y); mouse("mouseReleased", x, y)


def drag(a, b, mods=0):
    mouse("mouseMoved", *a, mods); mouse("mousePressed", *a, mods)
    for k in range(1, 11):
        mouse("mouseMoved", a[0] + (b[0] - a[0]) * k / 10, a[1] + (b[1] - a[1]) * k / 10, mods)
        time.sleep(0.03)
    mouse("mouseReleased", *b, mods)
    settle(1.2)


def type_text(text):
    ws.cdp("Input.insertText", text=text)


def key(k):
    ws.cdp("Input.dispatchKeyEvent", type="keyDown", key=k, code=k, windowsVirtualKeyCode={"Enter": 13, "Escape": 27}[k])
    ws.cdp("Input.dispatchKeyEvent", type="keyUp", key=k, code=k, windowsVirtualKeyCode={"Enter": 13, "Escape": 27}[k])


# ── 等待：等到畫面真的好了就往下，不寫死秒數（原本的秒數當上限，不會比以前慢）──
QUIET_JS = """(() => { if (!window.__q) { const q = window.__q = { busy: 0, last: performance.now() };
  const f = window.fetch; window.fetch = (...a) => { q.busy++; return f(...a).finally(() => { q.busy--; q.last = performance.now(); }); };
  new MutationObserver(() => { q.last = performance.now(); }).observe(document, { subtree: true, childList: true, attributes: true, characterData: true }); }
  return window.__q.busy === 0 && performance.now() - window.__q.last > 100; })()"""


def settle(cap=1.5):
    """沒有請求在跑、畫面 0.1 秒沒變就回來；最多等 cap 秒。"""
    end = time.monotonic() + max(cap, 0.3)
    time.sleep(0.05)
    while time.monotonic() < end:
        if js(QUIET_JS):
            return
        time.sleep(0.03)


def until(expr, cap=5):
    """等到 expr（頁面上的 JS）成立；最多 cap 秒。看板每 3 秒才重抓一次，用 API 改了要等它畫出來。"""
    end = time.monotonic() + cap
    while time.monotonic() < end and not js(expr):
        time.sleep(0.1)
    settle(0.5)


def sync(cap=4.5):
    """核心那邊變了：叫頁面馬上重抓一次（不等每 2.5 秒那一輪），再等畫面畫好。"""
    js("Promise.resolve(typeof refresh === 'function' && refresh()).then(() => 1, () => 1)")
    settle(cap)


def wait_load(cap=8):
    end = time.monotonic() + cap
    time.sleep(0.2)
    while time.monotonic() < end and not js("document.readyState === 'complete' && !!(window.S && S.ov)"):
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

results = []


def check(name, ok):
    results.append((name, bool(ok)))
    print("✓" if ok else "✗", name)


try:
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
    # 點常駐 → 模式；送出 → 專屬管道
    click(*center('#outside [data-global="r"]')); settle(0.8)
    check("點總管進入常駐模式", "總管" in js("document.getElementById('targetName').textContent"))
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
          and all(t in (js("[...document.querySelectorAll('.pop .acts button')].map(b => b.textContent).join('|')") or "") for t in ("改名", "標下線")))
    shot("浮出房的成員選單")
    key("Escape"); settle(0.4)
    lab = center('#deskFloat .room-label'); x0 = js("S.floatAt.x")
    drag(lab, (lab[0] - 60, lab[1] + 30))
    check("拖房名搬浮出的房（不動地圖上的房）", abs(js("S.floatAt.x") - x0 + 60) < 2 and js("!!store.get('deskFloat:resident', null)")
          and call("GET", "/api/overview")["rooms"] and not next(r for r in call("GET", "/api/overview")["rooms"] if r["room_id"] == desk["room_id"]).get("pos"))
    # 拖過的位置：收起後地圖移到讓某間房落在那個位置，再打開不能沿用（會擋房），改放空處；記著的位置不被改掉
    float_hits = """(() => { const f = document.querySelector('#deskFloat [data-desk-room]').getBoundingClientRect();
        return [...document.querySelectorAll('#svg [data-room]')].filter(n => { const b = n.getBoundingClientRect();
          return b.width && f.left < b.right && f.right > b.left && f.top < b.bottom && f.bottom > b.top; }).length; })()"""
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
    # 打開時拖地圖：把一間房平移到浮出的房底下，放手後浮出的房自己挪到空處
    start = js("""(() => { const s = document.getElementById('stage').getBoundingClientRect();
        for (let y = s.top + 20; y < s.bottom - 20; y += 12) for (let x = s.left + 20; x < s.right - 20; x += 12) {
          const t = document.elementFromPoint(x, y);
          if (t && (t.id === 'stage' || t.id === 'svg' || t.id === 'world')) return [x, y]; } return null; })()""")
    delta = js(f"""(() => {{ const f = document.querySelector('#deskFloat [data-desk-room]').getBoundingClientRect();
        const b = document.querySelector('#svg [data-room="{r2}"] polygon').getBoundingClientRect();
        return [f.left + f.width / 2 - (b.left + b.width / 2), f.top + f.height / 2 - (b.top + b.height / 2)]; }})()""")
    x_before = js("[S.floatAt.x, S.floatAt.y]")
    drag(start, (start[0] + delta[0], start[1] + delta[1])); settle(0.8)
    check("（重現）拖地圖真的動了地圖、讓房落到浮出的房原本的位置", js(f"""(() => {{ const b = document.querySelector('#svg [data-room="{r2}"] polygon').getBoundingClientRect();
        const [x, y] = {x_before}; return x < b.right && x + 290 * S.floatAt.k > b.left && y < b.bottom && y + 330 * S.floatAt.k > b.top; }})()"""))
    check("打開時拖地圖讓房擋到浮出的房：浮出的房自己挪到不擋房的空處", js(float_hits) == 0)
    shot("拖地圖後虛線房讓開")
    js(f"S.view = {view0}; applyView()"); settle(0.5)
    js("store.set('deskFloat:resident', null)")
    js("document.querySelector('#roombar [data-perms=\"resident\"]').click()"); settle(0.5)
    items = js("[...document.querySelectorAll('.menu-pop button')].map(b => b.textContent)") or []
    check("職位鈕底下有「權限」：三個開關", len(items) == 3 and all(any(k in t for t in items) for k in ("允許改檔", "允許開成員", "允許跨房傳訊")))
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
    # 開房間（自製對話框）
    click(*center("#newRoom")); settle(0.6)
    check("開房間是自製對話框", js("document.querySelectorAll('.layer .dialog').length") == 1)
    type_text("專案丙"); key("Enter"); settle(1.8)
    check("開好專案丙", any(r["name"] == "專案丙" for r in call("GET", "/api/overview")["rooms"]))
    shot("開房後")
    # 刪房（空房）：自製確認框
    r3 = next(r["room_id"] for r in call("GET", "/api/overview")["rooms"] if r["name"] == "專案丙")
    js("document.getElementById('roombar').querySelector('.danger').click()"); settle(0.6)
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
    # 泡泡收起：再來一則訊息 → 泡泡 ✕ → 不見；選房「看對話」叫回來
    call("POST", f"/api/rooms/{r2}/post", text="乙這邊有個問題", **{"as": "a2"}); sync()
    n = js("document.querySelectorAll('.bubble').length")
    js("document.querySelector('.bubble .x').click()"); settle(0.8)
    check("泡泡 ✕ 收起", js("document.querySelectorAll('.bubble').length") == n - 1)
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
    # 專屬管道的對話叫得回來：點總管 → 看對話
    click(*center('#outside [data-global="r"]')); settle(0.8)
    js("[...document.querySelectorAll('#roombar button')].find(b => b.textContent === '看對話').click()"); settle(1.5)
    check("常駐模式按「看對話」叫回對話", "今天先做哪一件？" in (js("[...document.querySelectorAll('.win .log')].map(l => l.innerText).join('|')") or ""))
    check("常駐、維修、沒進房的都在狀態列", js("document.querySelectorAll('#outside .gchip').length") == 2)
    # @ 名單：列出全部的人（包含別房的、下線的、沒進房的），可以捲動
    js("document.getElementById('input').value=''; document.getElementById('input').focus()")
    type_text("@"); js("onInput()"); settle(0.4)
    names = js("[...document.querySelectorAll('#suggest div')].map(d => d.firstChild.textContent)") or []
    check("@ 名單有全部的人", all("@" + n in names for n in ("全部", "主持甲", "工人A", "工人B", "散客", "總管", "維修")))
    key("Escape"); js("document.getElementById('input').value=''")
    # 兩個職位鈕一直在：卸任、沒人時改名稱、從上方欄指定，都有確認窗
    def bar_buttons():
        return js("[...document.querySelectorAll('#roombar button')].map(b => b.textContent)") or []
    def press(text):
        js(f"[...document.querySelectorAll('#roombar button')].find(b => b.textContent === '{text}').click()"); settle(0.6)
    def dialog_ok():
        js("document.querySelector('.dialog .row button:last-child').click()"); settle(1.5)
    js("Object.keys(S.wins).forEach(closeWin); S.mode = null; render()"); settle(0.3)
    click(*center('#outside [data-global="m"]')); settle(0.6)
    check("維修職位選單的按鈕上沒有壓著別的東西", roombar_clear())
    check("維修鈕有看對話、改職位、改名、卸任", all(t in bar_buttons() for t in ("看對話", "改職位", "改名", "卸任")))
    shot("職位-有人當點開")
    press("卸任")
    shot("職位-卸任確認")
    check("卸任先跳確認窗", "卸任" in (js("document.querySelector('.dialog h3').textContent") or ""))
    dialog_ok()
    ov = call("GET", "/api/overview")
    check("卸任後沒有維修、名字改回來", "m" not in ov["globals"] and next(a for a in ov["agents"] if a["session"] == "m")["name"] == "修房")
    check("沒人當的職位鈕還在、標未指定", js("!!document.querySelector('#outside .gchip.empty[data-role=\"maintainer\"]')") and
          "未指定" in (js("document.querySelector('#outside [data-role=\"maintainer\"]').textContent") or ""))
    sync()                                           # 卸任後停在這個職位鈕上，等畫面更新
    shot("職位-未指定點開")
    check("沒人當時：指定、改職位，沒有看對話和改名", "指定" in bar_buttons() and "改職位" in bar_buttons() and not {"看對話", "改名"} & set(bar_buttons()))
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
    # 下線的人：狀態列有「下線 N」，打開整理、收起來
    call("POST", "/api/register", session="a5", kind="codex", name="閒人")
    call("POST", "/api/off", session="a5", on=1); sync()
    check("狀態列出現下線整理", "下線" in (js("document.querySelector('[data-tidy]') && document.querySelector('[data-tidy]').textContent") or ""))
    click(*center('[data-tidy]')); settle(0.6)
    check("整理區列出閒人", js("!!document.querySelector('.tidy-pop [data-session=\"a5\"]')"))
    # 判官建議收起：畫面上排在最上面、寫出依據（判官的結果在測試裡直接塞進總覽）
    js("S.ov.agents.find(a => a.session === 'a5').shelve_hint = {suggest: true, done: 0.9, pending: 0.1, why: '交件了'}; S.tidyFill()")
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
    shot("相連前")
    btn = js("""(() => { const b = [...document.querySelectorAll('#roombar button')].find(b => b.textContent === '連同相連的');
        if (!b) return null; const r = b.getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2]; })()""")
    check("有「連同相連的」", bool(btn))
    if btn:
        click(*btn); settle(0.8)
        shot("相連後")
        check("按「連同相連的」選起整組", sorted(js("[...S.multi]") or []) == sorted([ra, rb]))
    # 工具把關：一顆按鈕，點開才是關／觀察／開
    js(f"S.multi.clear(); S.sel = '{ra}'; render()"); settle(0.5)
    gb = js("""(() => { const b = [...document.querySelectorAll('#roombar button')].find(b => b.textContent.startsWith('工具把關')); return b && b.textContent; })()""")
    check("工具把關是一顆按鈕、寫出現在的模式", gb == "工具把關：關 ▾")
    order = js("[...document.querySelectorAll('#roombar button')].map(b => b.textContent.split('：')[0])")
    check("按鈕順序：看對話、改名…工具把關、隱藏▾、刪除", order and order[:2] == ["看對話", "改名"] and order[-4:] == ["工具把關", "隱藏", "▾", "刪除"])
    js("[...document.querySelectorAll('#roombar button')].find(b => b.textContent.startsWith('工具把關')).click()"); settle(0.4)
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
    check("上面那組的操作：看對話、改名、工具把關、暫停▾、刪除", acts() == ["看對話", "改名", "工具把關", "暫停", "▾", "刪除"])
    shot("隱藏的房間（運作中）")
    js("[...document.querySelectorAll('.hid-acts button')].find(b => b.textContent === '暫停').click()"); sync()
    check("按暫停：核心記成暫停、還隱藏著", room().get("paused") and room().get("hidden"))
    check("暫停的移到下面那組", group() == "暫停中")
    check("下面那組的操作是啟用▾", "啟用" in (acts() or []))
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

    # 本機小幫手（acc、判斷層的建議）：假的小幫手，a1 有兩則等決定
    loose_file = os.path.join(data, "loose.json")
    opened_file = os.path.join(data, "opened.json")
    # key 總開關：真的 keyswitch，暫存資料夾、假 key
    keys_dir = tempfile.mkdtemp(); scan_tree = tempfile.mkdtemp()
    KA, KB = "sk-or-v1-" + "a" * 61 + "aaa", "sk-or-v1-" + "b" * 61 + "bbb"
    open(keys_dir + "/key1", "w").write(KA); open(keys_dir + "/key2", "w").write(KB)
    far = keys_dir + "/app.env"; open(far, "w").write(f"A=1\nP={KA}\nQ={KB}\n")
    raw = keys_dir + "/raw.key"; open(raw, "w").write(KA)
    open(keys_dir + "/targets.json", "w").write(json.dumps({"hosts": {"": {"via": [], "scan": [scan_tree]}}, "targets": [
        {"id": "raw", "project": "判官甲", "path": raw, "mode": "raw", "note": "每一發重讀"},
        {"id": "env", "project": "主站乙", "host": "", "path": far, "var": "P", "backup_var": "Q"}]}))
    open(scan_tree + "/new.env", "w").write(f"X={KB}\n")
    fake = subprocess.Popen([sys.executable, "-c", FAKE_LOCAL], env=dict(env, ROOMS_LOCAL_ORIGINS=BASE, LOOSE_FILE=loose_file, ROOMS_KEYS_DIR=keys_dir, OPENED_FILE=opened_file),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):                                 # 假的小幫手是另一支程式：等它真的開始收連線，頁面重載才找得到它
        try:
            socket.create_connection(("127.0.0.1", 8797), timeout=0.2).close(); break
        except OSError:
            time.sleep(0.05)
    js("localStorage.setItem('rooms.localUrl', JSON.stringify('http://127.0.0.1:8797')); location.reload()"); wait_load()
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
    check("點的選單有 acc 鈕", js("[...document.querySelectorAll('.pop button')].some(b => b.textContent.startsWith('acc'))"))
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
    # 個人：行程與待辦
    check("左欄的個人是一顆按鈕、沒有箭頭", js("(() => { const b = document.querySelector('[data-mecard]'); return b.tagName === 'BUTTON' && b.innerText.trim() === '個人' && !b.innerText.includes('▸'); })()"))
    check("待辦、行程都是 0：不寫數字", not js("!!document.querySelector('[data-mecount]')"))
    shot("左欄個人按鈕（沒有數字）")
    js("document.querySelector('[data-mecard]').click()"); settle(0.5)
    check("個人是大的面板", js("(() => { const b = document.querySelector('.dialog.mep').getBoundingClientRect(); return b.width > innerWidth * 0.8 && b.height > innerHeight * 0.75; })()"))
    check("上面兩個分頁：行程、待辦", js("[...document.querySelectorAll('.mep [data-metab]')].map(b => b.textContent).join()") == "行程,待辦")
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
    # 前面刪掉了專案乙（房號 R2 後來給了維修的專屬管道）：看板另開一間使用者負責的房當第二間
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
    card_of = lambda cid: next(c for c in call("GET", "/api/plan")["cards"] if c["id"] == cid)
    check("有 pos 的卡照位置擺", js(f"(() => {{ const n = document.querySelector('[data-card=\"{p1}\"]'); return n.offsetLeft === 30 && n.offsetTop === 30; }})()"))
    check("沒有 pos 的新卡排在空的地方（不重疊）", js("""(() => { const r = [...document.querySelectorAll('.plan-stage [data-card]')].map(n => n.getBoundingClientRect());
        return r.every((a, i) => r.every((b, j) => i === j || a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top)); })()"""))
    check("卡上有狀態、房間標籤、各列與各列狀態", all(t in (js(f"document.querySelector('[data-card=\"{p1}\"]').innerText") or "")
                                             for t in ("網站改版", "還沒開始", r1, "畫草圖", "已結案", "寫文案", "卡住", "缺授權書")))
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
    js("const s = document.querySelector('.plan-stage'); s.scrollLeft = 1500 * 1.2 - 12; s.scrollTop = 1500 * 1.2 - 12"); settle(0.3)   # 捲到卡片那邊（四周留白 1500）
    before = js(f"(() => {{ const n = document.querySelector('[data-card=\"{p2}\"]'), b = n.getBoundingClientRect(); return [n.offsetLeft, n.offsetTop, b.left, b.top]; }})()")
    a = center(f'[data-card="{p2}"] .ptitle')
    drag(a, (a[0] + 120, a[1] + 60)); settle(1)
    pos = card_of(p2)["pos"]
    after = js(f"(() => {{ const b = document.querySelector('[data-card=\"{p2}\"]').getBoundingClientRect(); return [b.left, b.top]; }})()")
    check("放大後拖卡：存的位置照縮放換算", pos and abs(pos["x"] - (before[0] + 100)) < 3 and abs(pos["y"] - (before[1] + 50)) < 3)
    check("放大後拖卡：卡跟著游標走", abs(after[0] - before[2] - 120) < 4 and abs(after[1] - before[3] - 60) < 4)
    shot("個人：看板放大 120%")
    # 拖畫布本身：按住空白處拖，整張看板跟著捲（放大後畫布比畫面大，捲得動）
    js("const s = document.querySelector('.plan-stage'); s.scrollLeft = 80; s.scrollTop = 60"); settle(0.3)
    sb = js("(() => { const s = document.querySelector('.plan-stage'), b = s.getBoundingClientRect(); return [b.right - 30, b.bottom - 30, s.scrollLeft, s.scrollTop]; })()")
    hit_card = js(f"!!document.elementFromPoint({sb[0]}, {sb[1]}).closest('.plan-card')")
    drag((sb[0], sb[1]), (sb[0] - 70, sb[1] - 40)); settle(0.5)
    sa = js("(() => { const s = document.querySelector('.plan-stage'); return [s.scrollLeft, s.scrollTop]; })()")
    check("拖空白處移動整張看板", not hit_card and sa[0] - sb[2] > 50 and sa[1] - sb[3] > 25)
    # 100% 時也要拖得動（四周有留白），而且往左上也拖得動
    js("document.querySelector('[data-zoom=\"reset\"]') && document.querySelector('[data-zoom=\"reset\"]').click()"); settle(0.4)
    js("const s = document.querySelector('.plan-stage'); s.scrollLeft = 1500 - 12; s.scrollTop = 1500 - 12"); settle(0.3)   # 卡片在左上角的位置（開啟時的樣子）
    s0 = js("(() => { const s = document.querySelector('.plan-stage'), b = s.getBoundingClientRect(); return [b.right - 30, b.bottom - 30, s.scrollLeft, s.scrollTop]; })()")
    drag((s0[0], s0[1]), (s0[0] + 90, s0[1] + 70)); settle(0.5)
    s1 = js("(() => { const s = document.querySelector('.plan-stage'); return [s.scrollLeft, s.scrollTop]; })()")
    check("100% 時拖空白處也能往左上移", s0[2] - s1[0] > 60 and s0[3] - s1[1] > 40)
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
    probe = "(() => { const s = document.querySelector('.plan-stage'), z = parseFloat(document.querySelector('[data-zoomlevel]').textContent) / 100; return [(s.scrollLeft + 220) / z, (s.scrollTop + 160) / z, z]; })()"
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
    check("分欄裡卡片在自己狀態那欄", js(f"!!document.querySelector('[data-col=\"doing\"] [data-card=\"{p1}\"]')") and js(f"!!document.querySelector('[data-col=\"todo\"] [data-card=\"{p3}\"]')"))
    cards = call("GET", "/api/plan")["cards"]
    want = [c["id"] for c in sorted((c for c in cards if c["status"] == "todo"), key=lambda c: (min(c["rank"].values()), int(c["id"][1:])))]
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
    js("const s = document.querySelector('.plan-stage'); s.scrollLeft = 1500 - 12; s.scrollTop = 1500 - 12"); settle(0.3)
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
    js("const s = document.querySelector('.plan-stage'); s.scrollLeft = 1500 - 12; s.scrollTop = 1500 - 12"); settle(0.3)
    # 疊卡：路過不算；停一下才出現提示，放開才接上
    a, t = center(f'[data-card="{p3}"] .ptitle'), center(f'[data-card="{p7}"] .ptitle')
    drag(a, t)
    check("拖過別張卡沒停：不會接上", "after" not in card_of(p3) and not js("!!document.querySelector('[data-drophint]')"))
    call("POST", f"/api/plan/{p3}", pos={"x": 690, "y": 380}); reopen()
    js("const s = document.querySelector('.plan-stage'); s.scrollLeft = 1500 - 12; s.scrollTop = 1500 - 12"); settle(0.3)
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
    posts = lambda rid: [e for e in call("GET", f"/api/rooms/{rid}/history", before=10**9, limit=10**6) if e["type"] == "post"]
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
    js("document.querySelector('[data-keyfold]').click()"); settle(0.4)
    check("按卡上的箭頭收回「管理 key」", js("!document.querySelector('[data-keycard]') && !!document.querySelector('[data-keytoggle]') && store.get('keysOpen', true) === false"))
    check("「管理 key」鈕撐滿左欄、文字置中", js("""(() => { const b = document.querySelector('[data-keytoggle]'), p = document.querySelector('.mebtn'); if (!b || !p) return false;
      const r = b.getBoundingClientRect(), q = p.getBoundingClientRect(), t = b.querySelector('span').getBoundingClientRect();
      const mid = [...b.children].reduce((a, n) => { const x = n.getBoundingClientRect(); return [Math.min(a[0], x.left), Math.max(a[1], x.right)]; }, [1e9, -1e9]);
      return Math.abs(r.width - q.width) < 3 && Math.abs((mid[0] + mid[1]) / 2 - (r.left + r.right) / 2) < 3; })()"""))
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
    fake.terminate()
    # 「?」：如何使用（導覽）
    ws.cdp("Emulation.setDeviceMetricsOverride", width=1400, height=900, deviceScaleFactor=1, mobile=False)
    ws.cdp("Network.enable")
    js("window.addEventListener('error', e => { window.__err = e.message; })")
    TOTAL = js("TOUR_TOPICS.reduce((n, t) => n + t.steps.length, 0)")
    TOPICS = js("TOUR_TOPICS.map(t => t.name)")
    check("導覽有 14 個主題、每個至少一步", len(TOPICS) == 14 and js("TOUR_TOPICS.every(t => t.steps.length > 0)"))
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
        end = time.monotonic() + 3                     # driver.js 換步有動畫：等進度數字變了、新的說明框出來
        while time.monotonic() < end and (tour_prog() == was or not center('.driver-popover-next-btn')):
            time.sleep(0.03)
        settle(0.3)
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
    check("完整介紹：每個主題的每一步都出現過", seen_titles == js("TOUR_TOPICS.flatMap(t => t.steps.map(s => s.title))"))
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
    click(700, 450); settle(0.6)
    check("導覽中點旁邊關掉", not js("!!document.querySelector('.driver-popover')") and js("tourActive()") is False)
    # 單一主題：說話，標出底下的「送到」
    js("document.getElementById('help').click()"); settle(0.3)
    js("document.querySelector('#helpPanel [data-topic=\"talk\"]').click()"); tour_wait(); settle(0.6)
    nt = js("TOUR_TOPICS.find(t => t.id === 'talk').steps.length")
    check("主題「說話」：進度只算這個主題", tour_prog().strip() == f"1 / {nt}")
    check("標出「送到」", js("document.querySelector('#target').classList.contains('driver-active-element')"))
    shot("導覽：送到")
    key("Escape"); settle(0.5)
    # 單一主題：本機小幫手，有圖
    js("document.getElementById('help').click()"); settle(0.3)
    js("document.querySelector('#helpPanel [data-topic=\"helper\"]').click()"); tour_wait(); settle(0.4)
    nh = js("TOUR_TOPICS.find(t => t.id === 'helper').steps.length")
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
    js("S.sel = null; S.mode = null; render()"); settle(0.3)
    base = snap()
    open_topic("talk")
    check("說話：第一步替你選了一間房（送到顯示那間房）", js("!!S.sel") and js("document.getElementById('targetName').textContent") != "")
    goto(3); settle(0.3)
    check("說話：真的打開了對話視窗並標出來", js("document.querySelectorAll('.win').length") == 1 and js("document.querySelector('.win').classList.contains('driver-active-element')"))
    goto(4); settle(0.3)
    check("說話：標出視窗自己的輸入框", js("document.querySelector('.win .wform textarea').classList.contains('driver-active-element')"))
    goto(5); settle(0.5)
    check("說話：視窗的輸入框打了 @、名單真的跳出來並標出來", js("document.querySelector('.win .wform textarea').value") == "@" and js("document.getElementById('suggest').style.display") == "block"
          and js("document.querySelectorAll('#suggest div').length") >= 2 and js("document.getElementById('suggest').classList.contains('driver-active-element')"))
    shot("導覽：說話的真視窗與@名單")
    tour_next(); settle(0.4)
    check("說話：下一步名單收起來、輸入框清空", js("document.getElementById('suggest').style.display") == "none" and js("document.querySelector('.win .wform textarea').value") == "")
    check("說話：標出視窗裡的「搜尋」", js("((document.querySelector('.driver-active-element') || {}).dataset || {}).act") == "find")
    key("Escape"); settle(0.8)
    check("說話：中途按 Esc，視窗關回去、選取與輸入原樣還原", snap() == base)
    open_topic("talk")
    n_talk = js("TOUR_TOPICS.find(t => t.id === 'talk').steps.length")
    goto(n_talk); settle(0.3)
    check("說話：走到最後一步視窗已關回去", js("document.querySelectorAll('.win').length") == 0)
    tour_next(); settle(0.8)
    check("說話：做完整個主題，狀態還原", snap() == base)
    # 點成員選單、整理面板這類「真的打開」的步驟，結束後面板都收掉
    open_topic("top")
    goto(js("TOUR_TOPICS.find(t => t.id === 'top').steps.findIndex(s => s.title === '下線 N') + 1")); settle(0.4)
    check("狀態列：下線 N 真的打開了整理面板並標出來", js("document.querySelector('.tidy-pop') !== null") and js("document.querySelector('.tidy-pop').classList.contains('driver-active-element')"))
    key("Escape"); settle(0.8)
    check("狀態列：中途關掉，整理面板收掉", js("document.querySelector('.tidy-pop')") is None and snap() == base)
    # 決策模型
    open_topic("judge")
    check("決策模型：第一步標題寫「決策模型（判官）」", "決策模型（判官）" in title())
    judge_txt = js("TOUR_TOPICS.find(t => t.id === 'judge').steps.map(s => s.title + (typeof s.text === 'function' ? s.text() : s.text)).join(' ')")
    check("決策模型：講到 OpenRouter key、三個環境變數、關掉的方法、沒 key 的退路", all(k in judge_txt for k in ("OpenRouter", "ROOMS_JUDGE_KEY_FILE", "ROOMS_JUDGE_KEY", "OPENROUTER_API_KEY", "ROOMS_JUDGE=off", "不留資料", "叫醒房間的負責人", "工具把關不能用")))
    check("決策模型：講到五件事（沒 @、@ 別人影響到 B、送出前檢查、負責人申請、工具把關）", all(k in judge_txt for k in ("沒有 @", "沒有點你的名", "授權", "原話", "工具把關")))
    shot("導覽：決策模型")
    key("Escape"); settle(0.6)
    # 雲端助理
    open_topic("cloud")
    cloud_txt = js("TOUR_TOPICS.find(t => t.id === 'cloud').steps.map(s => s.title + (typeof s.text === 'function' ? s.text() : s.text)).join(' ')")
    check("雲端助理：三種接法、金鑰、環境變數、已知問題、README 章節都寫了", all(k in cloud_txt for k in ("檸檬黃", "Ed25519", "bin/room pubkey", "ROOMS_SLACK_MEMBERS", "ROOMS_FIRE_MEMBERS", "Fire URL", "Tailscale", "從網路連進來", "只能從 Slack 叫醒的助手", "平時睡著、只能用網址叫醒的助手")))
    goto(4); settle(0.4)
    shot("導覽：雲端助理")
    key("Escape"); settle(0.6)
    check("導覽任何地方都沒提手機", "手機" not in js("JSON.stringify(TOUR_TOPICS.map(t => t.steps.map(s => [s.title, typeof s.text === 'function' ? s.text() : s.text])))"))
    check("本機工具：寫明右邊是放本機網頁、拖到房間接上", all(k in js("JSON.stringify(TOUR_TOPICS.find(t => t.id === 'tools').steps.map(s => s.title + s.text))") for k in ("＋ 加工具", "拖到房間上", "room tools", "◆")))
    # 左邊的面板：每個項目各一步，標出行程卡
    js("document.getElementById('help').click()"); settle(0.3)
    js("document.querySelector('#helpPanel [data-topic=\"left\"]').click()"); tour_wait(); settle(0.4)
    left_titles = js("TOUR_TOPICS.find(t => t.id === 'left').steps.map(s => s.title)")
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
    check("沒標到的元件放在中間", js("(() => { const s = TOUR_TOPICS.find(t => t.id === 'left').steps[4]; return tourText(s, null).includes('本機小幫手開著'); })()"))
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
    js("document.querySelectorAll('.win').forEach(w => w.querySelector('header button:last-child').click())"); settle(0.5)
    # 上面那排人再多，最後新開的也看得到、拖得動
    def spawn(a, b):
        for i in range(a, b):
            call("POST", "/api/register", session=f"n{i}", kind="claude", name=f"新開成員{i}")
            call("POST", "/api/touch", session=f"n{i}")
        sync()
    def last_chip_ok():
        return js("""(() => { const c = [...document.querySelectorAll('#outside .lchip')].pop(), o = document.getElementById('outside');
            const b = c.getBoundingClientRect(), v = o.getBoundingClientRect();
            return b.left >= v.left && b.right <= v.right + 1 && b.top >= v.top && b.bottom <= v.bottom + 1 && b.right <= innerWidth; })()""")
    spawn(0, 60)
    check("60 人：最後一個完整看得到", last_chip_ok())
    check("60 人：不用捲", js("(() => { const o = document.getElementById('outside'); return o.scrollHeight <= o.clientHeight + 1; })()"))
    check("畫面跟著頂列往下讓", js("Math.abs(document.getElementById('stage').getBoundingClientRect().top - document.getElementById('top').offsetHeight) < 1 && document.getElementById('top').offsetHeight > 44"))
    shot("頂列60人")
    spawn(60, 300)
    check("300 人：頂列不超過畫面四成多", js("document.getElementById('top').offsetHeight <= innerHeight * 0.45"))
    js("(() => { const o = document.getElementById('outside'); o.scrollTop = o.scrollHeight; })()"); settle(0.3)
    check("300 人：捲到底看得到最後一個", last_chip_ok())
    sync()
    check("300 人：更新後不會捲回去", last_chip_ok())
    shot("頂列300人")
    js("document.getElementById('fit').click()"); settle(0.6)
    goal = js("""(() => { const g = document.querySelector('[data-room]'); const ps = g.querySelectorAll('polygon'); const p = ps[ps.length - 1];
        const b = p.getBoundingClientRect(); return [g.dataset.room, b.left + b.width / 2, b.top + b.height / 2]; })()""")
    check("全部看得到：房間在頂列底下", goal[2] > js("document.getElementById('top').offsetHeight"))
    drag(center('#outside [data-session="n299"]'), goal[1:]); settle(1.5)
    check("最後一個拖得進房", next(x for x in call("GET", "/api/overview")["agents"] if x["session"] == "n299")["room_id"] == goal[0])
    ws.cdp("Emulation.setDeviceMetricsOverride", width=420, height=800, deviceScaleFactor=1, mobile=False); settle(1)
    js("(() => { const o = document.getElementById('outside'); o.scrollTop = o.scrollHeight; })()"); settle(0.3)
    check("窄窗：最後一個看得到", last_chip_ok())
    shot("頂列窄窗")

    # 從網路入口（要鑰匙）打開：每 2.5 秒的更新都拿到 401，問鑰匙的視窗只能有一個，不能一層層疊上來蓋住貼好的那層
    ws.cdp("Emulation.setDeviceMetricsOverride", width=412, height=860, deviceScaleFactor=1, mobile=True)
    good = call("POST", "/api/keys", identity="user", label="手機")["key"]
    ws.cdp("Page.navigate", url=f"http://127.0.0.1:{REMOTE}/"); time.sleep(8)
    dialogs = "document.querySelectorAll('.layer .dialog').length"
    check("網路入口沒鑰匙：問鑰匙的視窗只有一個", js(dialogs) == 1)
    def answer(text):
        js(f"(() => {{ const f = document.querySelector('.layer .dialog input'); f.value = {json.dumps(text)};"
           " [...document.querySelectorAll('.layer .dialog button')].find(b => b.textContent === '記住').click(); })()")
    answer("wrong-key"); time.sleep(1.5)
    check("鑰匙不對：再問一次並說不對，還是只有一個", js(dialogs) == 1 and "不對" in js("document.querySelector('.layer .dialog').textContent"))
    answer("  " + good[:20] + " " + good[20:] + "\n"); time.sleep(4)
    check("貼上時夾到空白也收：視窗關掉、讀得到房間", js(dialogs) == 0 and js("!!(S.ov && S.ov.rooms.length)"))
    shot("網路入口貼好鑰匙")
    shot("結束")
finally:
    chrome.terminate(); core.terminate()
    if globals().get("fake") is not None and fake.poll() is None:
        fake.terminate()          # 中途出錯也要收掉假小幫手，不然它佔著 8797，下一輪整段跟著失敗
    bad = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(bad)}／{len(results)} 通過", "；沒過：" + "、".join(bad) if bad else "")
