"""英文介面的檢查（要有 headless Chrome）：從中文介面按設定換成英文，逐個面板看有沒有漏翻的字、有沒有被切掉的按鈕，並截圖。

  CHROME=/path/to/chrome-headless-shell python3 tests/ui_check_en.py
自動選空埠（也能用 UI_CHECK_PORT 指定），資料、截圖都在印出來的暫存資料夾。

只有每一項都跑完才印通過（tests/ui_tally.py）。預計項數是下面的 EXPECTED：寫死的上次完整跑的數。
不用數原始碼裡的 check（迴圈、手機和電腦各跑一次，數不準），也不記在檔案裡（新的副本沒有上次）。
加減檢查時跟著改；忘了改，跑完會說項數對不上。
"""
import base64, glob, json, os, socket, subprocess, sys, tempfile, time, urllib.request
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "adapters", "codex_cli")]
from cli_bridge import WS  # noqa: E402
from ui_tally import Tally  # noqa: E402

EXPECTED = 65
tally = Tally(EXPECTED)

tally.queue()
PORT = tally.base_port()
HELPER, DEBUG = PORT + 2, 9333 + PORT - 8795
BASE = f"http://127.0.0.1:{PORT}"
FAKE_HELPER = """
from rooms import local, quota
local.caps = lambda: {"acc": True, "jl": True, "open": True, "folder": True, "new": True, "window_accounts": {"claude": ["claude", "claude2"], "codex": ["codex"]}}
local.window_state = lambda session: {"background": False, "pending": False}
local.badges = lambda sids: {s: 0 for s in sids}
local.loose = lambda sids: []
week = {"used": 41, "resets_at": 1893456000}
local.accounts_view = lambda force=False: [{"name": "claude", "kind": "claude", "home": "/h", "warn": 80, "running": 1, "running_names": ["writer"],
    "usage": {"five_hours": {"used": 85, "resets_at": 1893456000}, "week": week}}]
local.serve(%d)
""" % HELPER
tally.require_free(PORT, PORT + 1, HELPER, DEBUG)
CHROME = os.environ.get("CHROME") or next(iter(sorted(glob.glob(os.path.expanduser(
    "~/.cache/ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell")))), "")
if not CHROME:
    sys.exit("找不到 headless Chrome：用 CHROME=<路徑> 指定")
data = tempfile.mkdtemp(prefix="rooms-ui-en-")
print("暫存資料與截圖：", data)
# key 總開關用假 key、假的 OpenRouter：頁面一載入就會問額度，不能讀到這台真的 key
from tests.fakes import FakeOpenRouter  # noqa: E402
KEYS = ["sk-or-v1-" + c * 64 for c in "ab"]
router = FakeOpenRouter({KEYS[0]: {"limit": 10, "limit_remaining": 7.5, "limit_reset": "weekly", "expires_at": "2099-01-01T00:00:00Z"},
                         KEYS[1]: {"limit": None, "usage_weekly": 1.25}})
keys_dir = tempfile.mkdtemp(prefix="rooms-ui-en-keys-")
for name, text in (("key1", KEYS[0]), ("key2", KEYS[1]), ("targets.json", '{"hosts": {}, "targets": []}'), ("state.json", '{"active": "1", "pending": []}')):
    with open(os.path.join(keys_dir, name), "w", encoding="utf-8") as fh:
        fh.write(text)
env = dict(os.environ, ROOMS_KEYS_DIR=keys_dir, ROOMS_OPENROUTER_URL=router.url, ROOMS_DATA=data, ROOMS_PORT=str(PORT), ROOMS_REMOTE_PORT=str(PORT + 1), ROOMS_JUDGE="off", ROOMS_LANG="zh",
           ROOMS_USER_ID="user", ROOMS_USER_NAME="Alex", ROOMS_OWNER_LABEL="", PYTHONPATH=ROOT, ROOMS_URL=BASE,
           ROOMS_LOCAL_ORIGINS=BASE)
quiet = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
procs = [tally.spawn([sys.executable, "-m", "rooms.server"], env=env, **quiet),
         tally.spawn([sys.executable, "-c", FAKE_HELPER], env=env, **quiet),
         tally.spawn([CHROME, "--no-sandbox", "--hide-scrollbars", f"--remote-debugging-port={DEBUG}", "--window-size=1400,900",
                           f"--user-data-dir={data}/chrome", "about:blank"], **quiet)]
def check(name, ok, detail=""):
    tally.add(name, ok)
    print("✓" if ok else "✗", name, "" if ok else detail)


def call(method, path, **p):
    p.setdefault("as", "user")
    req = urllib.request.Request(BASE + path, data=json.dumps(p).encode(), method=method,
                                 headers={"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"})
    return json.loads(urllib.request.urlopen(req).read())["result"]


class Tab(WS):
    def __init__(self, url):
        host, rest = url[len("ws://"):].split("/", 1)
        self.timeout, self.buf, self.serial = 30, b"", 0
        self.sock = socket.create_connection((host.split(":")[0], int(host.split(":")[1])))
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


def js(expr):
    got = tab.cdp("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
    if "exceptionDetails" in got:
        raise RuntimeError(got["exceptionDetails"].get("exception", {}).get("description", "") + " ← " + expr[:120])
    return got.get("result", {}).get("value")


def until(expr, cap=8):
    end = time.monotonic() + cap
    while time.monotonic() < end:
        try:
            if js(expr):
                time.sleep(0.4)
                return True
        except RuntimeError:                      # 頁面正在換
            pass
        time.sleep(0.1)
    return False


LOADED = "document.readyState === 'complete' && !!(window.S || typeof S !== 'undefined') && !!S.ov"
# 畫面上看得到的字和提示裡的中文；「Language 語言」「中文」是語言鈕自己
LEFT = """(() => { const out = new Set(), han = /[\\u3400-\\u9fff]/, ok = t => t.replace(/Language 語言|中文/g, '');
  const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
  for (let n = walk.currentNode; n; n = walk.nextNode()) {
    if (n.nodeType === 3) { if (!n.parentElement.closest('script,style') && han.test(ok(n.data))) out.add(n.data.trim().slice(0, 80)); }
    else for (const a of ['title', 'placeholder', 'aria-label']) { const v = n.getAttribute(a); if (v && han.test(ok(v))) out.add(a + '=' + v.slice(0, 80)); }
  }
  return [...out]; })()"""
# 字比按鈕寬、或按鈕超出畫面（能橫捲的容器裡的不算）
CUT = """(() => [...document.querySelectorAll('button, .tool-group')].filter(b => { const r = b.getBoundingClientRect();
    if (!r.width || !b.offsetParent) return false;
    const scroll = (() => { for (let p = b.parentElement; p; p = p.parentElement) if (/auto|scroll|hidden/.test(getComputedStyle(p).overflowX)) return true; return false; })();
    const range = document.createRange(); range.selectNodeContents(b);      // 量字本身：看板的小按鈕有看不見的感應區，scrollWidth 會多算
    const t = range.getBoundingClientRect();
    return ((t.right > r.right + 1 || t.left < r.left - 1) && getComputedStyle(b).textOverflow !== 'ellipsis') || (!scroll && (r.right > innerWidth + 1 || r.left < -1)); })
  .map(b => b.textContent.slice(0, 40)))()"""


def look(name):
    """這一個畫面：沒有漏翻、沒有被切掉的按鈕，截一張圖。"""
    left, cut = js(LEFT), js(CUT)
    check(f"{name}：沒有漏翻的字", not left, left[:12])
    check(f"{name}：按鈕的字放得下", not cut, cut[:12])
    path = os.path.join(data, f"en-{len(glob.glob(data + '/en-*.png')) + 1:02d}-{name}.png")
    with open(path, "wb") as fh:
        fh.write(base64.b64decode(tab.cdp("Page.captureScreenshot")["data"]))
    print("截圖", path)


def close_layers():
    js("(() => { for (let i = 0; i < 6 && S.layers.length; i++) closeTop(); })()")
    time.sleep(0.3)


def walk(device):
    """同一串面板，電腦和手機各走一次。"""
    look(device + "首頁")
    for name, open_it in (
            ("設定", "openSettings()"), ("隱藏的房間", "$('hiddenRooms').click()"), ("行程", "mePanel('cal')"),
            ("看板", "store.set('todoLayer','board'); mePanel('todo')"), ("記事本", "store.set('todoLayer','note'); mePanel('todo')"),
            ("成員選單", f"dotMenu(agentBy('s-writer'), S.ov.rooms.find(r => r.room_id === '{room}'), 300, 200)"),
            ("開房間", "$('newRoom').click()"), ("開新對話", "newTalk()"), ("加工具", "toolForm()"), ("加帳號", "accountForm()"), ("導覽目錄", "helpPanel()")):
        js("(() => { " + open_it + " })()")
        time.sleep(0.7)
        look(device + name)
        close_layers()
    js("tourStart(TOUR_TOPICS)")
    until("!!document.querySelector('.driver-popover-next-btn')", 10)
    total, left, cut, at = js("tourSteps(TOUR_TOPICS).length"), set(), set(), 0
    while js("!!document.querySelector('.driver-popover')") and at < total:
        at += 1
        left.update(js(LEFT)); cut.update(js(CUT))
        js("document.querySelector('.driver-popover-next-btn').click()")
        until("!document.querySelector('.driver-popover') || document.querySelector('.driver-popover-progress-text').textContent !== '" + f"{at} / {total}'", 3)
    check(f"{device}導覽：{total} 步都沒有漏翻的字", at == total and not left, sorted(left)[:12])
    check(f"{device}導覽：按鈕的字放得下", not cut, sorted(cut)[:12])


try:
    for _ in range(100):
        try:
            urllib.request.urlopen(BASE + "/api/overview", timeout=2).read()
            pages = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{DEBUG}/json", timeout=2).read())
            break
        except OSError:
            time.sleep(0.1)
    for sid, name in (("s-lead", "planner"), ("s-writer", "writer"), ("s-loose", "helper"), ("s-m", "fixer")):
        call("POST", "/api/register", session=sid, kind="claude", name=name)
    call("POST", "/api/global", session="s-m", kind="maintainer")          # 用預設叫法：換語言時要跟著變
    room = call("POST", "/api/rooms", name="docs site", owner="s-lead")["room_id"]
    second = call("POST", "/api/rooms", name="shop")["room_id"]
    for sid in ("s-lead", "s-writer"):
        call("POST", "/api/move", session=sid, room_id=room)
    call("POST", "/api/touch", session="s-loose")
    call("POST", f"/api/rooms/{second}/hide", hidden=True)
    call("POST", "/api/calendar", date="2030-01-02", title="Review", time="14:00")
    card = call("POST", "/api/plan", title="New docs", rooms=[room], status="doing", deadline="2030-01-02")["id"]
    call("POST", f"/api/plan/{card}/rows", text="write the guide", room=room, status="blocked")
    call("POST", "/api/tools", name="stats", url="http://127.0.0.1:8790/", category="dashboard")

    tab = Tab(next(p for p in pages if p["type"] == "page")["webSocketDebuggerUrl"])
    tab.cdp("Page.navigate", url=BASE + "/")
    until(LOADED)
    js(f"localStorage.setItem('rooms.localUrl', JSON.stringify('http://127.0.0.1:{HELPER}')); location.reload()")
    time.sleep(0.5)
    until(LOADED)
    check("一開始是中文", js("document.documentElement.lang") == "zh-Hant" and "開房間" in js("$('newRoom').textContent"))

    js("openSettings()")
    time.sleep(0.4)
    check("設定裡有語言，目前的亮著", js("document.querySelector('[data-lang=zh]').getAttribute('aria-pressed')") == "true")
    js("document.querySelector('[data-lang=en]').click()")
    check("按 English 後整頁換成英文", until("document.documentElement.lang === 'en' && " + LOADED))
    time.sleep(4)
    check("自己換完語言不會再跳「有新版本」", not js("$('updatebar').classList.contains('on')"))
    call("POST", f"/api/rooms/{room}/post", text="@planner please check the first draft")      # 換了語言之後才有的訊息
    call("POST", f"/api/rooms/{room}/post", text="hello", **{"as": "s-writer"})
    js("refresh()")
    until("!!document.querySelector('.qcard')", 5)
    walk("電腦")
    js(f"openWin('{room}')")
    until("!!document.querySelector('.win .msg, .win [data-seq]')", 4)
    look("電腦對話視窗")
    js(f"closeWin && closeWin('{room}')") if js("typeof closeWin === 'function'") else None
    js(f"selectRoom('{room}')")
    time.sleep(0.5)
    look("電腦選了房間")
    js("S.sel = null; S.mode = 's-m'; render()")
    time.sleep(0.5)
    look("電腦點了維修")
    js("S.mode = null; render()")

    call("POST", "/api/settings/language", language="zh")
    js("refresh()")
    check("別的裝置換了語言：這一頁出現更新提示", until("$('updatebar').classList.contains('on')", 5))
    call("POST", "/api/settings/language", language="en")

    tab.cdp("Emulation.setDeviceMetricsOverride", width=412, height=915, deviceScaleFactor=2, mobile=True)
    tab.cdp("Emulation.setTouchEmulationEnabled", enabled=True)
    js("location.reload()")
    time.sleep(0.5)
    until(LOADED)
    walk("手機")
    js(f"openWin('{room}')")
    time.sleep(1)
    look("手機對話")
finally:
    for p in procs:
        p.terminate()
    for p in procs:
        p.wait(timeout=10)
sys.exit(tally.finish())
