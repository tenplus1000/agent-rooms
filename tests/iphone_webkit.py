"""iPhone 尺寸的 WebKit 冒煙測試。另裝 playwright 和 playwright install webkit。
flock /tmp/agent-rooms-uicheck.lock python3 tests/iphone_webkit.py /tmp/iphone-shots
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from urllib.request import Request, urlopen

from playwright.sync_api import sync_playwright
from clean_env import clean
from core_ports import wait_ports

ROOT = Path(__file__).resolve().parents[1]


def check_push(page, shot):
    # Linux WebKit 沒有 APNs。先確認普通分頁的提示，再補上假的 API 和主畫面模式測開關。
    page.tap("#mobileSettings")
    panel = page.locator(".mobilePanel")
    assert "16.4" in panel.inner_text() and "打開為網頁 App" in panel.inner_text()
    assert not page.locator("#pushOn").count()
    shot("install")
    page.tap(".mobilePanel h3 button")
    page.evaluate("""() => {
        const real = api, endpoint = "https://push.example.invalid/iphone";
        let sub = null, devices = [];
        window.calls = [];
        Object.defineProperty(window, "Notification", {value: {
            permission: "default",
            async requestPermission() {
                calls.push(navigator.userActivation.isActive ? "tap" : "no gesture");
                return this.permission = "granted";
            }
        }});
        Object.defineProperty(window, "PushManager", {value: class {}});
        pwa.reg = {pushManager: {
            async getSubscription() { return sub; },
            async subscribe(options) {
                calls.push(options.userVisibleOnly);
                return sub = {endpoint, options, toJSON: () => ({endpoint}), async unsubscribe() { sub = null; }};
            }
        }};
        api = async (method,path,args,...rest) => {
            if (path === "/api/push") return {supported:true,key:"AA",devices};
            if (!path.startsWith("/api/push/")) return real(method,path,args,...rest);
            calls.push(path);
            if (args?.subscription?.endpoint === endpoint) devices = [{id:await pushHash(endpoint),label:args.label}];
            if (args?.endpoint === endpoint) devices = [];
        };
    }""")
    assert not page.evaluate("pushCapable()")
    page.evaluate("Object.defineProperty(navigator, 'standalone', {value:true})")
    page.tap("#mobileSettings")
    page.tap("#pushOn")
    page.locator("#pushOff").wait_for()
    assert not page.locator("[data-install]").is_visible()
    assert page.evaluate("store.get('pushOn')")
    shot("mock-push")
    page.tap("#pushTest")
    page.wait_for_function("calls.includes('/api/push/test')")
    page.tap("#pushOff")
    page.locator("#pushOn").wait_for()
    assert not page.evaluate("store.get('pushOn')")
    assert page.evaluate("calls") == ["tap", True, "/api/push/subscribe", "/api/push/test", "/api/push/unsubscribe"]
    page.tap(".mobilePanel h3 button")
    page.evaluate("Notification.permission = 'denied'")
    page.tap("#mobileSettings")
    page.locator("#pushOn:disabled").wait_for()
    assert "允許通知" in panel.inner_text()


def check(p, base, post, shots):
    post("/api/register", session="r", kind="claude", name="管家")
    post("/api/global", session="r", kind="resident", alias="常駐")
    post("/api/windows", sessions=["r"], windows=["r"])
    dm = post("/api/dm", session="r")["room_id"]
    key = post("/api/keys", identity="user", label="測試")["key"]
    browser = p.webkit.launch()
    device = p.devices["iPhone 13"]
    print("WebKit", browser.version, device["viewport"])
    page = browser.new_page(**device, locale="zh-TW")
    page.set_default_timeout(10000)
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base + "/") else r.abort())
    tap = page.tap

    def shot(name):
        page.locator("#toast").wait_for(state="hidden")
        page.wait_for_timeout(350)
        page.screenshot(path=shots / (name + ".png"), scale="css")

    try:
        page.goto(base, wait_until="domcontentloaded")
        page.fill(".dialog input", key)
        page.get_by_role("button", name="記住", exact=True).tap()
        page.wait_for_function("!!S.ov")
        page.wait_for_function("!!navigator.serviceWorker.controller")
        page.evaluate("""() => {
            window.sent = [];
            local = async (method, path, data) => {
                if (path === '/local/chat') return {state:'opening'};
                if (path === '/local/clipboard') { sent.push(data.text); return {copied:true}; }
                throw Error(path);
            };
        }""")
        assert page.evaluate("isIOS() && !standalone() && pwa.secure")
        for suffix, value in (("capable", "yes"), ("title", "Agent Rooms"), ("status-bar-style", "black")):
            assert page.locator(f'meta[name="apple-mobile-web-app-{suffix}"]').get_attribute("content") == value
        response = page.request.get(base + "/manifest.webmanifest")
        assert response.headers["content-type"].startswith("application/manifest+json")
        assert page.locator("link[rel=manifest]").get_attribute("href") == "manifest.webmanifest"
        manifest = response.json()
        assert manifest["display"] == "standalone" and manifest["start_url"] == manifest["scope"] == manifest["id"] == "./"
        assert page.evaluate("""async () => {
            const icon = new Image();
            icon.src = document.querySelector('link[rel=apple-touch-icon]').href;
            await icon.decode();
            return [icon.naturalWidth,icon.naturalHeight];
        }""") == [180, 180]
        tap("#newRoom")
        page.fill(".dialog input", "手機測試")
        page.get_by_role("button", name="開房", exact=True).tap()
        page.wait_for_function("S.ov.rooms.some(r => r.name === '手機測試')")
        rid = page.evaluate("S.ov.rooms.find(r => r.name === '手機測試').room_id")
        tap("#fit")
        tap(f'[data-chat="{rid}"]')
        tap("#input")
        page.keyboard.insert_text("測試訊息，收到嗎？")
        tap("#send")
        page.locator(".activeChat .log").get_by_text("測試訊息，收到嗎？").first.wait_for()
        with page.expect_file_chooser() as chooser:
            tap("#clip")
        assert chooser.value.is_multiple()
        assert not page.locator(".typing-pop").count()
        chooser.value.set_files([{"name": name, "mimeType": "text/plain", "buffer": b"sample"} for name in ("a.txt", "b.txt")])
        shot("room")
        tap("#send")
        for name in ("a.txt", "b.txt"):
            page.locator(".activeChat .log").get_by_text(name).first.wait_for()
        tap(".activeChat header button:last-child")
        tap("#fit")
        shot("map")
        # Playwright 的 WebKit 只有原生 tap。用 DOM 事件測翻頁判斷和實際的 iframe 通訊。
        page.locator("#input").evaluate("""node => {
            const {x,y} = node.getBoundingClientRect();
            for (const [type,d] of [["touchstart",0],["touchmove",25],["touchmove",150],["touchend",150]]) {
                const touch = {identifier:1,target:node,clientX:x+40,clientY:y+20-d};
                const touches = type === 'touchend' ? [] : [touch];
                node.dispatchEvent(Object.assign(new Event(type, {bubbles:true,cancelable:true}), {touches,changedTouches:[touch]}));
            }
        }""")
        page.wait_for_function("dm => chatId === dm && S.wins[dm].fromPage", arg=dm)
        tap("#input")
        page.keyboard.insert_text("你好，這是私訊。")
        tap("#send")
        page.locator(".activeChat .log").get_by_text("你好，這是私訊。").first.wait_for()
        post(f"/api/rooms/{dm}/post", text="收到了！", **{"as": "r"})
        page.locator(".activeChat .log").get_by_text("收到了！").first.wait_for()
        shot("dm")
        tap(".activeChat header button:last-child")
        post("/api/handoff", text="測試剪貼簿")
        page.locator("[data-handcopy]").wait_for()
        shot("clipboard")
        tap("[data-handcopy]")
        page.locator("[data-handcopy]").wait_for(state="detached")
        tap("#input")
        page.keyboard.press("Control+v")
        assert page.input_value("#input") == "測試剪貼簿"
        tap("#mobileMenu")
        tap("#toComputer")
        tap("#toComputerText")
        page.keyboard.press("Control+v")
        tap("#toComputerSend")
        page.locator("#toComputerText").wait_for(state="detached")
        assert page.evaluate("sent") == ["測試剪貼簿"]
        check_push(page, shot)
        cached = page.evaluate("""async () => {
            const shell = await caches.open((await caches.keys()).find(k => k.startsWith('rooms-shell-')));
            return (await shell.keys()).map(r => new URL(r.url).pathname);
        }""")
        assert {"/", "/manifest.webmanifest", "/apple-touch-icon.png"} <= set(cached)
        assert not any(path.startswith("/api/") for path in cached)
        # 推播冷啟動的網址，重新載入也會清掉上面的通知替身。
        page.goto(f"{base}/?room={dm}", wait_until="domcontentloaded")
        page.locator(".activeChat .log").get_by_text("收到了！").first.wait_for()
        assert page.evaluate("chatId") == dm
        page.context.set_offline(True)
        page.reload(wait_until="domcontentloaded")
        page.locator("#linkbar.on").wait_for()
        shot("offline")
        assert not errors, errors
        print("通過：開房、送出、附檔、模擬上滑、私訊、剪貼簿、通知（假訂閱）、離線重開")
    except Exception:
        shot("failure")
        print(page.evaluate("document.body.innerText.slice(0,500)"))
        raise
    finally:
        browser.close()


def main():
    shots = Path(sys.argv[1])
    shots.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(clean(dict(os.environ)), HOME=tmp, ROOMS_DATA=tmp + "/data", ROOMS_HOST="127.0.0.1",
                   ROOMS_PORT="0", ROOMS_REMOTE_PORT="auto", ROOMS_JUDGE="off", ROOMS_LANG="zh", ROOMS_USER_ID="user")
        log = Path(tmp) / "core.log"
        with log.open("wb") as out:
            core = subprocess.Popen([sys.executable, "-m", "rooms.server"], cwd=ROOT, env=env, stdout=out, stderr=out)
        try:
            port, remote = wait_ports(core, log)
            assert remote

            def post(path, **args):
                req = Request(f"http://127.0.0.1:{port}" + path, json.dumps({"as": "user", **args}).encode(),
                              {"Content-Type": "application/json"})
                with urlopen(req, timeout=5) as response:
                    return json.load(response)["result"]

            with sync_playwright() as p:
                check(p, f"http://127.0.0.1:{remote}", post, shots)
        finally:
            core.terminate()
            core.wait(timeout=10)


if __name__ == "__main__":
    main()
