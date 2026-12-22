"""推播的真實收發檢查（要網路和完整版 Chromium，不在 unittest 裡跑）：
另開一個用暫存資料的核心（8795），用手機寬度打開 App 面板、按「開啟」通知，
瀏覽器向自己的推播服務（Chromium 是 FCM）訂閱，核心經推播服務送一則測試，確認 service worker 真的顯示了那則通知。

  CHROMIUM=/path/to/chrome python3 tests/push_check.py
headless shell 沒有推播服務，要用完整版（預設找 Playwright 裝的 chromium）。截圖在印出來的暫存資料夾裡。
"""
import base64, glob, json, os, socket, subprocess, sys, tempfile, time, urllib.request
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "adapters", "codex_cli"))
from cli_bridge import WS  # noqa: E402

PORT, DEBUG = 8795, 9333
H = os.environ.get("CHROMIUM") or next(iter(sorted(glob.glob(os.path.expanduser(
    "~/.cache/ms-playwright/chromium-*/chrome-*/chrome")))), "")
if not H:
    sys.exit("找不到完整版 Chromium：用 CHROMIUM=<路徑> 指定")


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


data = tempfile.mkdtemp(prefix="rooms-push-")
print("暫存資料與截圖：", data)
BASE = f"http://127.0.0.1:{PORT}"
env = dict(os.environ, ROOMS_DATA=data, ROOMS_PORT=str(PORT), ROOMS_REMOTE_PORT="8796", ROOMS_JUDGE="off",
           ROOMS_USER_ID="user", ROOMS_USER_NAME="使用者", PYTHONPATH=ROOT)
core = subprocess.Popen([sys.executable, "-m", "rooms.server"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
chrome = subprocess.Popen([H, "--headless=new", "--no-sandbox", "--hide-scrollbars", f"--remote-debugging-port={DEBUG}",
                           f"--user-data-dir={data}/chrome", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
results = []


def check(name, ok):
    results.append((name, bool(ok)))
    print("✓" if ok else "✗", name)


try:
    time.sleep(2.5)
    page = [t for t in json.loads(urllib.request.urlopen(f"http://127.0.0.1:{DEBUG}/json").read()) if t["type"] == "page"][0]
    ws = TcpWS(page["webSocketDebuggerUrl"])

    def js(expr):
        return ws.cdp("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True).get("result", {}).get("value")

    def until(expr, cap=20):
        end = time.monotonic() + cap
        while time.monotonic() < end:
            got = js(expr)
            if got:
                return got
            time.sleep(0.3)

    def shot(name):
        path = os.path.join(data, name + ".png")
        open(path, "wb").write(base64.b64decode(ws.cdp("Page.captureScreenshot")["data"]))
        print("截圖", path)

    def click(sel):
        js(f"document.querySelector({json.dumps(sel)}).click()")

    ws.cdp("Browser.grantPermissions", permissions=["notifications"], origin=BASE)   # 代替使用者在權限視窗按「允許」
    ws.cdp("Emulation.setDeviceMetricsOverride", width=412, height=860, deviceScaleFactor=1, mobile=True)
    ws.cdp("Page.navigate", url=BASE + "/")
    until("navigator.serviceWorker.getRegistration().then(r => !!(r && r.active)) && !!(window.S && S.ov)")
    click("#mobileMenu")
    until("!!document.getElementById('appCard')", 5)
    click("#appCard")
    until("!!document.querySelector('#appPanel #pushOn')")
    click("#appPanel #pushOn")
    subscribed = until("!!document.querySelector('#appPanel #pushTest')")
    devices = js("api('GET', '/api/push').then(i => i.devices)") or []
    check("按「開啟」：瀏覽器向推播服務訂閱，核心記下這台", subscribed and len(devices) == 1)
    shot("手機通知設定")
    click("#appPanel #pushTest")
    notes = until("""navigator.serviceWorker.ready.then(r => r.getNotifications())
        .then(ns => ns.length && ns.map(n => ({title: n.title, body: n.body, tag: n.tag})))""", 30)
    check("按「測試」：經推播服務送到，service worker 顯示通知", notes == [{"title": "房間", "body": "通知開好了", "tag": "test"}])
    service = devices[0]["service"] if devices else ""
    last_ok = (js("api('GET', '/api/push').then(i => i.devices[0] && i.devices[0].last_ok)") or "")
    check(f"核心記下送達（推播服務：{service}）", bool(last_ok))
    click("#appPanel #pushOff")
    check("按「關閉」：核心刪掉這台", until("api('GET', '/api/push').then(i => i.devices.length === 0)", 10))
finally:
    chrome.terminate(); core.terminate()
    for proc in (chrome, core):
        try:
            proc.wait(timeout=10)            # 收乾淨再結束，下一輪的 8795、9333 才不會被佔
        except subprocess.TimeoutExpired:
            proc.kill()
    bad = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(bad)}／{len(results)} 通過", "；沒過：" + "、".join(bad) if bad else "")
    sys.exit(1 if bad or not results else 0)
