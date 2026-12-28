"""陌生人的瀏覽器：跟陌生人的電腦共用網路（開的就是 http://127.0.0.1:8775），檔案系統分開。check.py 用 docker exec -i 跑它。

每一項印一行 JSON；要在陌生人的電腦上做事（照頁面寫的指令打字、看檔案）就印 {"ask": 指令}，從標準輸入收結果。
只按畫面上看得到的東西，不呼叫頁面裡的函式、不塞 localStorage：陌生人做不到的，這裡也不做。
"""
import json
import re
import sys
import time
import traceback
import urllib.error
import urllib.request

from playwright.sync_api import Error, expect, sync_playwright

URL = "http://127.0.0.1:8775"
INVITER = "http://inviter:8775"
REPLY = "收到，這是替身的回話"
WAIT = 15000


class Broken(Exception):
    """這一項沒過，內容是寫給人看的原因。"""


def tell(**row):
    print(json.dumps(row, ensure_ascii=False), flush=True)


def box(command):
    """在陌生人的電腦上（他的終端機、repo 資料夾裡）跑一行指令。"""
    tell(ask=command)
    return json.loads(sys.stdin.readline())


def until(what, why, seconds=WAIT / 1000):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        got = what()
        if got:
            return got
        time.sleep(.25)
    raise Broken(why() if callable(why) else why)


class Inviter:
    """邀請人那邊：已經設好中繼的核心，直接用它的 API（這項檢查看的是陌生人的畫面）。"""
    def __init__(self):
        self.post("/api/register", session="helper", kind="claude", name="安安的助手")
        self.key = self.post("/api/keys", identity="ann")["key"]
        self.friends(op="settings", contacts=["helper"])

    def post(self, path, key="", **body):
        request = urllib.request.Request(INVITER + path, json.dumps({"as": "ann", **body}).encode(), {
            "Content-Type": "application/json", **({"Authorization": "Bearer " + key} if key else {})})
        try:
            with urllib.request.urlopen(request, timeout=10) as answer:
                return json.load(answer)["result"]
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"邀請人的核心 {path} {body.get('op', '')}：{error.read().decode()[:300]}")

    def friends(self, **body):
        return self.post("/api/friends", self.key, **body)

    def view(self):
        return self.friends(op="view")["friends"][-1]

    def send(self, text, reply=""):
        fid = self.view()["id"]
        self.friends(op="draft", fid=fid, text=text, reply=reply)
        draft = self.view()["drafts"][-1]
        self.friends(op="approve", fid=fid, draft=draft["id"], text=draft["text"], approve=True)


class Visit:
    def __init__(self, page):
        self.page, self.errors, self.member = page, [], ""
        page.on("pageerror", lambda error: self.errors.append(str(error)))

    def button(self, name, where=None):
        return (where or self.page).get_by_role("button", name=name, exact=True).first

    def toast(self):
        return self.page.locator("#toast").inner_text()

    # ── 清單，照順序 ──
    def page_opens(self):
        """網頁打得開，介面是中文，左邊有這台的帳號"""
        self.page.goto(URL)
        expect(self.page.locator("#newRoom")).to_contain_text("開房間")
        quota = self.page.locator("#quota")
        for account in ("claude", "codex"):
            expect(quota, f"左邊的額度欄沒有列出 {account} 帳號").to_contain_text(re.compile(account, re.I))
        return self.page.title()

    def empty_map(self):
        """空地圖中間有「開一個新對話」，而且本機小幫手已經在跑"""
        box_ = self.page.locator("#emptyMap")
        expect(box_.get_by_role("button", name="開一個新對話"), "空地圖沒有「開一個新對話」").to_be_visible()
        expect(box_, "頁面說本機小幫手沒開").not_to_contain_text("要先開本機小幫手")
        return box_.inner_text()

    def new_room(self):
        """在畫面上開一間房"""
        self.page.click("#newRoom")
        self.page.locator(".dialog input").first.fill("測試")
        self.button("開房", self.page.locator(".dialog")).click()
        expect(self.page.locator("#svg [data-room=R1]"), "地圖上沒有多出房間").to_have_count(1)

    def select_room(self):
        bar = self.page.locator("#roombar")
        if not bar.is_visible():
            spot = self.page.locator("#svg [data-room=R1] polygon").first.bounding_box()
            self.page.mouse.click(spot["x"] + spot["width"] / 2, spot["y"] + spot["height"] / 2)
        expect(bar, "點了房間，按鈕列沒有出現").to_be_visible()
        return bar

    def folder(self):
        """按「資料夾」，真的打開這間房的資料夾"""
        self.button("資料夾", self.select_room()).click()
        until(lambda: "資料夾" in self.toast(), lambda: "按了「資料夾」沒有任何回應")
        said = self.toast()
        if said != "打開了 R1 的資料夾":
            raise Broken(f"按「資料夾」，頁面說：{said}")
        opened = box("tail -n1 ~/opened-folders.log")["out"].strip()
        if not opened.endswith("/files/R1"):
            raise Broken(f"頁面說打開了，檔案管理員收到的卻是「{opened or '（沒有）'}」")
        return opened

    def new_talk(self):
        """按「開一個新對話」，新的 Claude 自己出現在「沒進房」"""
        self.page.click("#newTalk")
        self.page.click("#newTalkGo")
        dot = self.page.locator("#loose [data-session]")
        try:
            expect(dot.first).to_be_visible(timeout=20000)
        except AssertionError:
            layer = self.page.locator(".newtalk")
            raise Broken("新對話沒有出現在「沒進房」" + (f"，頁面說：{layer.inner_text()}" if layer.count() else ""))
        self.member = dot.first.get_attribute("data-session")
        return dot.first.inner_text().strip()

    def hook_registers(self):
        """自己在終端機開的 Claude 打一句話，靠第 4 步接的 hook 出現在「沒進房」"""
        started = box("cd ~ && (setsid x-terminal-emulator -T mine -e claude 你好 </dev/null >/dev/null 2>&1 &)")
        if started["code"]:
            raise Broken(started["out"][-300:])
        expect(self.page.locator("#loose [data-session]"), "打了一句話，對話沒有出現在「沒進房」").to_have_count(2, timeout=20000)

    def drag_in(self):
        """把它拖進剛開的房"""
        dot = self.page.locator(f'#loose [data-session="{self.member}"]').bounding_box()
        cube = self.page.locator("#svg [data-room=R1] polygon").first.bounding_box()
        mouse = self.page.mouse
        mouse.move(dot["x"] + dot["width"] / 2, dot["y"] + dot["height"] / 2)
        mouse.down()
        mouse.move(cube["x"] + cube["width"] / 2, cube["y"] + cube["height"] / 2, steps=12)
        mouse.up()
        expect(self.page.locator(f'#svg [data-room=R1] [data-session="{self.member}"]'), "拖進去之後，房裡沒有它").to_have_count(1)

    def reply(self):
        """在房裡 @ 它，它被叫醒，回話出現在房間的對話視窗"""
        name = json.loads(box("bin/room who --room R1 --user")["out"])["members"][0]["name"]
        self.button("房間對話", self.select_room()).click()
        window = self.page.locator('.win[data-win="R1"]')
        expect(window).to_be_visible()
        self.page.fill("#input", f"@{name} 請回我一句話")
        self.page.click("#send")
        expect(window, "它沒有回話").to_contain_text(REPLY, timeout=40000)
        return name

    def window_button(self):
        """點那個成員，選單裡有「開視窗」"""
        close = self.page.locator('.win[data-win="R1"]').get_by_role("button", name=re.compile("關"))
        if close.count():
            close.first.click()
        self.page.locator(f'#svg [data-room=R1] [data-session="{self.member}"] circle').last.click()
        expect(self.page.locator("#memberMenu, .pop").first, "成員選單裡沒有「開視窗」").to_contain_text("開視窗")
        self.page.keyboard.press("Escape")

    def friends_entry(self):
        """「個人 → 朋友」找得到貼邀請連結的地方"""
        self.page.keyboard.press("Escape")
        self.page.click("[data-mecard]")
        panel = self.page.locator(".mep")
        expect(panel).to_be_visible()
        tab = panel.locator("[data-metab=friends]")
        if not tab.count():
            tabs = "、".join(panel.locator("[data-metab]").all_inner_texts())
            raise Broken(f"沒有貼邀請的入口：剛裝好的核心，「個人」裡只有 {tabs}，沒有「朋友」分頁")
        tab.click()
        form = panel.locator("form.friend-key")          # 只認表單：「讀取中…」也掛同一個 class
        frame = panel.frame_locator("iframe")
        paste = frame.locator("#first")
        command = None
        until(lambda: form.count() or paste.count(), "按了「朋友」分頁，裡面是空的")
        if form.count():                    # 要鑰匙：照頁面自己寫的指令拿
            command = re.search(r"bin/room key [\w-]+(?: --\w+(?: [^\s-]\S*)?)*", form.inner_text())
            if not command:
                raise Broken("「朋友」分頁要輸入鑰匙，頁面卻沒說怎麼拿到鑰匙")
            made = box(command[0])
            if made["code"]:
                raise Broken(f"照頁面寫的跑「{command[0]}」失敗：{made['out'][-300:]}")
            key = box(f"cat '{json.loads(made['out'])['written']}'")["out"].strip()
            form.locator("input").fill(key)
            form.get_by_role("button").first.click()
        expect(paste, "沒有貼邀請的入口：「朋友」分頁裡沒有貼連結的格子").to_be_visible()
        self.frame, self.asked_key = frame, command[0] if command else ""

    def friends_no_key(self):
        """看得到貼邀請的格子之前，不用先開終端機拿鑰匙"""
        if self.asked_key:
            raise Broken(f"「朋友」分頁先要陌生人開終端機跑「{self.asked_key}」、把鑰匙貼回網頁，才看得到貼邀請的格子")

    def friends_join(self):
        """貼上邀請連結，看得到誰邀請、哪個中繼，確認後兩邊核對碼一樣"""
        self.inviter = Inviter()
        self.inviter.friends(op="invite")
        frame = self.frame
        frame.locator("#first").fill(self.inviter.view()["invitation"])
        self.button("核對邀請", frame).click()
        problem = frame.locator("#error")
        offer = frame.locator("#offer")
        until(lambda: offer.is_visible() or problem.is_visible(), "按了「核對邀請」沒有反應")
        if problem.is_visible():
            raise Broken(f"核對邀請時，頁面說：{problem.inner_text()}")
        expect(offer).to_contain_text("安安")
        expect(offer).to_contain_text("https://relay.stranger.test")
        self.button("接上這個中繼並接受邀請", frame).click()
        until(lambda: frame.locator("code").count() or problem.is_visible(), "按了接受邀請，沒有出現核對碼")
        if problem.is_visible():
            raise Broken(f"接受邀請時，頁面說：{problem.inner_text()}")
        mine = re.sub(r"\s", "", frame.locator("code").inner_text())
        theirs = until(lambda: self.inviter.view().get("code"), "邀請人那邊沒有出現核對碼")
        if mine != re.sub(r"\s", "", theirs):
            raise Broken(f"兩邊核對碼不一樣：{mine} 和 {theirs}")
        self.button("已核對，號碼相同", frame).click()
        self.inviter.friends(op="confirm", fid=self.inviter.view()["id"], code=theirs)
        expect(frame.locator("#composer"), "兩邊都核對完，還是不能寫信").to_be_visible()

    def friends_letters(self):
        """兩邊各寄一封，都收到"""
        frame = self.frame
        frame.locator("#letter").fill("安安你好，我裝好了。")
        self.button("預覽全文", frame).click()
        self.button("確認送出這一則", frame).click()
        letter = until(lambda: next((m for m in self.inviter.view()["letters"] if m["incoming"]), None), "邀請人沒有收到陌生人的信")
        if letter["text"] != "安安你好，我裝好了。":
            raise Broken(f"邀請人收到的內容不對：{letter['text']}")
        self.inviter.send("收到，歡迎！", reply=letter["id"])
        expect(frame.locator(".letter:not(.mine)"), "陌生人沒有收到回信").to_contain_text("收到，歡迎！")

    def no_errors(self):
        """整趟下來網頁沒有程式錯誤"""
        if self.errors:
            raise Broken("；".join(self.errors)[:600])


# (代號, 函式, 要先過的)。前面沒過的，後面靠它的就寫「沒跑到」，其餘照跑
STEPS = (
    ("page", Visit.page_opens, ()), ("empty-map", Visit.empty_map, ("page",)), ("new-room", Visit.new_room, ("page",)),
    ("folder", Visit.folder, ("new-room",)), ("new-talk", Visit.new_talk, ("page",)),
    ("hook-registers", Visit.hook_registers, ("new-talk",)), ("drag-in", Visit.drag_in, ("new-room", "new-talk")),
    ("reply", Visit.reply, ("drag-in",)), ("window-button", Visit.window_button, ("drag-in",)),
    ("friends-entry", Visit.friends_entry, ("page",)), ("friends-no-key", Visit.friends_no_key, ("friends-entry",)),
    ("friends-join", Visit.friends_join, ("friends-entry",)),
    ("friends-letters", Visit.friends_letters, ("friends-join",)), ("no-errors", Visit.no_errors, ("page",)),
)


def main():
    expect.set_options(timeout=WAIT)
    failed = set()
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport=dict(width=1400, height=900), locale="zh-TW", timezone_id="Asia/Taipei")
        page.set_default_timeout(WAIT)
        visit = Visit(page)
        for number, (name, step, needs) in enumerate(STEPS, 1):
            missing = [n for n in needs if n in failed]
            if missing:
                failed.add(name)
                tell(step=name, title=step.__doc__, state="unreached", detail=f"前面的 {missing[0]} 沒過，沒跑到")
                continue
            began, state, detail = time.monotonic(), "pass", ""
            try:
                detail = step(visit) or ""
            except (Broken, AssertionError, Error, RuntimeError, OSError, KeyError, IndexError, ValueError) as error:
                state = "fail"
                failed.add(name)
                said = str(error).split("Call log:")[0].strip()
                detail = said if isinstance(error, (Broken, AssertionError)) else f"{said}\n{traceback.format_exc(limit=-2)}"
            shot = f"{number:02}-{name}.png"
            try:
                page.screenshot(path="/shots/" + shot)
            except Error:
                shot = ""
            tell(step=name, title=step.__doc__, state=state, detail=detail[:3000], shot=shot, seconds=round(time.monotonic() - began, 1))
        browser.close()


if __name__ == "__main__":
    main()
