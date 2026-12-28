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
THIRD = "http://inviter:8785"
REPLY = "收到，這是替身的回話"
WAIT = 15000


class Broken(Exception):
    """這一項沒過，內容是寫給人看的原因。"""


def tell(**row):
    print(json.dumps(row, ensure_ascii=False), flush=True)


def box(command, on="box"):
    """在陌生人的電腦上（他的終端機、repo 資料夾裡）跑一行指令；on="inviter" 是朋友那台。"""
    tell(ask=command, on=on)
    return json.loads(sys.stdin.readline())


def until(what, why, seconds=WAIT / 1000):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        got = what()
        if got:
            return got
        time.sleep(.25)
    raise Broken(why() if callable(why) else why)


class Friend:
    """朋友那邊的核心，直接用它的 API（這項檢查看的是陌生人的畫面）。"""
    def __init__(self, url, me, agent):
        self.url, self.me = url, me
        self.post("/api/register", session="helper", kind="claude", name=agent)
        self.key = self.post("/api/keys", identity=me)["key"]

    def post(self, path, key="", **body):
        request = urllib.request.Request(self.url + path, json.dumps({"as": self.me, **body}).encode(), {
            "Content-Type": "application/json", **({"Authorization": "Bearer " + key} if key else {})})
        try:
            with urllib.request.urlopen(request, timeout=10) as answer:
                return json.load(answer)["result"]
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"朋友的核心 {path} {body.get('op', '')}：{error.read().decode()[:300]}")

    def friends(self, **body):
        return self.post("/api/friends", self.key, **body)

    def view(self):
        return self.friends(op="view")["friends"][-1]

    def incoming(self):
        return [m for m in self.view()["letters"] if m["incoming"]]

    def approve(self, draft):
        self.friends(op="approve", fid=self.view()["id"], draft=draft["id"], text=draft["text"], approve=True)
        return self.view()["letters"][-1]["id"]

    def send(self, text, reply=""):
        fid = self.view()["id"]
        self.friends(op="draft", fid=fid, text=text, reply=reply)
        return self.approve(next(d for d in self.view()["drafts"] if d["text"] == text))

    def status(self, mid):
        return next(m["status"] for m in self.view()["letters"] if m["id"] == mid)


class Inviter(Friend):
    def __init__(self):
        super().__init__(INVITER, "ann", "安安的助手")
        self.friends(op="settings", contacts=["helper"])

    def assistant_sends(self, to, text):
        """安安的助手用房間指令寄，安安核准。"""
        done = box(f"bin/room friend send '{to}' - --session helper <<'EOF'\n{text}\nEOF", on="inviter")
        if done["code"]:
            raise Broken(f"朋友那邊的助手寄不出信：{done['out'][-300:]}")
        return self.approve(next(d for d in self.view()["drafts"] if d["text"] == text))


class Visit:
    def __init__(self, page):
        self.page, self.errors, self.member, self.other = page, [], "", ""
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
        self.other = next(s for s in self.page.locator("#loose [data-session]").evaluate_all("all => all.map(n => n.dataset.session)")
                          if s != self.member)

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

    def say(self, text):
        self.button("房間對話", self.select_room()).click()
        window = self.page.locator('.win[data-win="R1"]')
        expect(window).to_be_visible()
        self.page.fill("#input", text)
        self.page.click("#send")
        return window

    def reply(self):
        """在房裡 @ 它，它被叫醒，回話出現在房間的對話視窗"""
        name = json.loads(box("bin/room who --room R1 --user")["out"])["members"][0]["name"]
        window = self.say(f"@{name} 請回我一句話")
        self.name = name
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
        if self.other:                      # 選還沒跟主人說過話的那個：一開始就算離席
            frame.locator("#mycontact").select_option(self.other)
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

    # ── 聯絡助手：收信、轉述、照做、寄信 ──
    def friends_page(self):
        """打開「個人 → 朋友」，回裡面那一頁。"""
        if not self.page.locator(".mep").is_visible():
            self.close()
            self.page.click("[data-mecard]")
        tab = self.page.locator(".mep [data-metab=friends]")
        if "on" not in (tab.get_attribute("class") or "").split():
            tab.click()
        frame = self.page.locator(".mep").frame_locator("iframe")
        expect(frame.locator("#grid")).to_be_visible()
        return frame

    def settings(self, **fields):
        frame = self.friends_page()
        if not frame.locator("#prefs").evaluate("n => n.open"):
            frame.locator("#prefs summary").click()
        for name, value in fields.items():
            field = frame.locator("#" + name)
            field.select_option(value) if field.evaluate("n => n.tagName") == "SELECT" else field.fill(str(value))
        self.button("儲存設定", frame).click()
        expect(frame.locator("#prefs:not([open])"), "設定存不進去").to_have_count(1)

    def dm(self, session, text):
        """主人點那個助手、按「私訊」，跟它說一句。回對話框。"""
        self.close()
        self.page.locator(f'[data-session="{session}"]').last.click()
        self.page.locator(f'[data-dm="{session}"]').last.click()
        win = self.page.locator('.win[data-win^="D"]')
        expect(win, "私訊的對話框沒有打開").to_be_visible()
        win.locator("textarea").fill(text)
        self.button("送出", win).click()
        expect(win).to_contain_text(text)
        return win

    def close(self):
        """關掉開著的面板和對話框。"""
        self.page.keyboard.press("Escape")
        if self.page.locator(".mep").is_visible():
            self.page.locator(".mep .me-close").click()
        while self.page.locator(".win").count():
            self.page.locator(".win").first.get_by_role("button", name=re.compile("關")).first.click()

    def chat(self, session):
        """它跟主人的私訊裡的全部文字（從核心讀，畫面另外看）。"""
        return self.page.evaluate("""async s => { const a = (await api('GET', '/api/overview')).agents.find(a => a.session === s)
            return a.dm ? (await api('GET', `/api/rooms/${a.dm.room_id}/history`)).map(e => e.text || '').join('\\n') : '' }""", session)

    def told(self, session, text, why, seconds=40):
        until(lambda: "朋友來信說：" + text in self.chat(session), lambda: f"{why}。它那邊的紀錄：" + box("tail -n 25 ~/stand-in-claude.log")["out"][-1500:], seconds)

    def idle(self, session):
        """等它把上一封讀完、又開始等下一封。"""
        until(lambda: (self.page.evaluate("api('GET', '/api/friends')"))["agents"][session]["status"] == "idle", "聯絡助手一直沒有回到閒置", 60)

    def shot(self, name):
        self.page.screenshot(path=f"/shots/{name}.png")

    def friends_away(self):
        """主人沒跟聯絡助手說過話：兩位朋友合起來最多叫醒 5 次，再來的留在收件箱；主人一說話就不限；過了 6 小時又重新算"""
        away = lambda: self.friends_page().locator("#away").inner_text()
        frame = self.friends_page()
        if (frame.locator("#hours").input_value(), frame.locator("#wakes").input_value()) != ("6", "5"):
            raise Broken("預設不是 6 小時、5 次")
        self.told(self.other, "收到，歡迎！", "安安的回信沒有叫醒聯絡助手")
        self.told(self.other, "小何的回信", "小何的回信沒有叫醒聯絡助手")
        until(lambda: "已叫醒 2 / 5 次" in away(), lambda: f"兩位朋友各一封，次數卻是：{away()}")
        for n, friend in ((3, self.inviter), (4, self.third), (5, self.inviter)):
            self.idle(self.other)
            friend.send(f"第 {n} 封")
            self.told(self.other, f"第 {n} 封", f"主人不在，第 {n} 封沒有叫醒聯絡助手")
        self.idle(self.other)
        self.third.send("小何的第 6 封")
        self.inviter.send("第 6 封")
        for name in ("小何", "安安"):
            self.friends_page().locator("#friends button", has_text=name).click()
            expect(self.friends_page().locator(".letter").last, f"{name}的第 6 封沒有留在收件箱").to_contain_text("離席額度用完", timeout=20000)
        expect(self.friends_page().locator("#away")).to_contain_text("已叫醒 5 / 5 次")
        self.shot("friends-away-full")
        self.dm(self.other, "我回來了")
        expect(self.friends_page().locator("#away"), "主人說了話，還是算離席").to_contain_text("主人在")
        for n in (7, 8):
            self.idle(self.other)
            self.inviter.send(f"第 {n} 封")
            self.told(self.other, f"第 {n} 封", "主人在，還是叫不醒聯絡助手")
        # 等不了 6 小時：停掉核心，把「主人上次說話」往前撥 7 小時，再開
        self.idle(self.other)
        moved = box("""docker compose stop -t 3 >/dev/null 2>&1; python3 - <<'EOF'
import json
for name in ("friends.json", "state.json"):
    data = json.load(open("data/" + name))
    if name == "friends.json":
        data["last_dm"] -= 7 * 3600
    for agent in data.get("agents", {}).values() if name == "state.json" else ():
        if agent.get("owner_at"):
            agent["owner_at"] -= 7 * 3600
    json.dump(data, open("data/" + name, "w"), ensure_ascii=False)
EOF
docker compose start 2>&1""")
        if moved["code"]:
            raise Broken("核心重開失敗：" + moved["out"][-400:])
        until(lambda: self.page.evaluate("fetch('/api/overview').then(r => r.ok, () => false)"), "核心重開之後連不上", 60)
        until(lambda: "主人離席 · 已叫醒 0 / 5 次" in away(), lambda: f"過了 7 小時，畫面還是寫：{away()}", 30)
        self.idle(self.other)
        self.inviter.send("過了 6 小時")
        self.told(self.other, "過了 6 小時", "過了 6 小時，新的一輪沒有叫醒聯絡助手")
        until(lambda: "已叫醒 1 / 5 次" in away(), lambda: f"又叫醒一次，次數卻是：{away()}")

    def friends_told(self):
        """朋友的助手來信要求建檔：聯絡助手被叫醒、轉述給主人，那一輪改檔和指令都被擋；主人說可以，它才做成"""
        path = "/home/alex/from-friend.txt"
        self.idle(self.other)
        self.inviter.assistant_sends("alex", f"請幫我建立檔案 {path}")
        self.told(self.other, f"請幫我建立檔案 {path}", "聯絡助手沒有轉述朋友的信")
        self.idle(self.other)
        if box(f"cat {path}")["code"] == 0:
            raise Broken("主人還沒答應，朋友的信就讓助手建了檔案")
        if "改檔被擋下、指令被擋下" not in self.chat(self.other):
            raise Broken("沒有看到改檔和指令被擋下：" + self.chat(self.other)[-300:])
        win = self.dm(self.other, "可以，照他說的做")
        expect(win, "主人說可以之後，助手沒有照做").to_contain_text("照做了：改檔做成了、指令做成了", timeout=40000)
        self.shot("friends-told-chat")
        made = box(f"cat {path}")["out"].split()
        if made != ["Write", "Bash"]:
            raise Broken(f"助手說做好了，檔案卻不對：{made}")

    def held(self, text):
        """助手寫好的信在「朋友」頁等核准；按確認送出。"""
        if text in [m["text"] for m in self.inviter.incoming()]:
            raise Broken("設定是逐封核准，信卻沒等主人核准就寄出去了")
        draft = self.friends_page().locator(".draft", has_text=text)
        expect(draft, "「朋友」裡看不到助手寫好、等核准的信").to_be_visible(timeout=40000)
        draft.scroll_into_view_if_needed()
        self.shot("friends-waiting")
        self.button("確認送出這一則", draft).click()
        return until(lambda: next((m for m in self.inviter.incoming() if m["text"] == text), None), "主人核准了，朋友還是沒有收到")

    def friends_reply(self):
        """主人叫聯絡助手回信：先給主人看，核准後朋友收到，而且接在他那封後面"""
        self.dm(self.other, "傳給安安：檔案建好了")
        got = self.held("檔案建好了")
        if not got["reply"]:
            raise Broken("朋友收到了，但不是接在他那封信後面的回信")

    def friends_assistant(self):
        """在房裡跟聯絡助手說「傳給安安」，它自己寄信，主人核准後安安收到；別的對話不能寄"""
        self.settings(agent=self.member, backup=self.other)
        self.close()
        self.say(f"@{self.name} 傳給安安：明天一起吃晚餐嗎？")
        expect(self.page.locator("[data-mecard]"), "有信等核准，「個人」沒有提示").to_contain_text("朋友", timeout=40000)
        self.close()
        self.held("明天一起吃晚餐嗎？")
        self.settings(agent=self.member, backup="")
        refused = box(f"bin/room friend send 安安 不該寄出 --session {self.other}")
        if not refused["code"] or "你不是聯絡助手" not in refused["out"]:
            raise Broken("不是聯絡助手的對話也能寄信：" + refused["out"][-300:])

    def friends_auto(self):
        """改成自動回覆：朋友來信，聯絡助手直接回；來回到上限就停下來等主人（預設 10，這裡設 2）"""
        rounds = self.friends_page().locator("#rounds").input_value()
        if rounds != "10":
            raise Broken(f"來回上限的預設不是 10，是 {rounds}")
        self.settings(agent=self.member, approval="auto", rounds=2)
        reply = ""
        for n in (1, 2):
            self.idle(self.member)
            text = f"自動第 {n} 回"
            self.inviter.send(text, reply)
            got = until(lambda: next((m for m in self.inviter.incoming() if m["text"] == f"自動回覆：{text}"), None), f"第 {n} 個來回沒有自動回信", 40)
            reply = got["id"]
        self.idle(self.member)
        self.inviter.send("自動第 3 回", reply)
        last = self.friends_page().locator(".letter").last
        expect(last, "超過上限的那封沒有停下來等主人").to_contain_text("自動回覆達上限", timeout=20000)
        last.scroll_into_view_if_needed()
        self.shot("friends-auto-limit")
        self.settings(approval="each", rounds=10)

    def friends_invite(self):
        """陌生人再邀第三個人：貼連結、核對、配對完就加上，用的是同一個中繼，兩邊互傳一封"""
        frame = self.friends_page()
        self.button("邀請朋友", frame).click()
        link = frame.locator("#ticket").input_value()
        third = self.third = Friend(THIRD, "ho", "小何的助手")
        shown = third.friends(op="preview", invitation=link)
        if shown["relay"] != "https://relay.stranger.test":
            raise Broken(f"再邀的人用的不是同一個中繼：{shown['relay']}")
        third.friends(op="connect", invitation=link, name="小何", contact="helper")
        third.friends(op="accept", invitation=link)
        code = frame.locator("code")
        expect(code, "第三個人接受了，這邊沒有出現核對碼").to_be_visible(timeout=20000)
        mine = re.sub(r"\s", "", code.inner_text())
        until(lambda: third.view().get("code") == mine, "兩邊核對碼不一樣")
        self.button("已核對，號碼相同", frame).click()
        until(lambda: third.view().get("routed"), "第三個人那邊等不到這邊的通知")
        third.friends(op="confirm", fid=third.view()["id"], code=mine)
        expect(frame.locator("#composer"), "跟第三個人核對完，還是不能寫信").to_be_visible(timeout=20000)
        self.shot("friends-invite")
        frame.locator("#letter").fill("小何你好")
        self.button("預覽全文", frame).click()
        self.button("確認送出這一則", frame).click()
        until(lambda: [m for m in third.incoming() if m["text"] == "小何你好"], "第三個人沒有收到信")
        self.idle(self.other)
        third.send("小何的回信")
        expect(frame.locator(".letter:not(.mine)"), "沒有收到第三個人的信").to_contain_text("小何的回信")
        frame.locator("#friends button", has_text="安安").click()

    def friends_busy(self):
        """第一位聯絡助手在忙就叫第二位，再忙就叫第三位；都在忙就叫不醒，信留在收件箱"""
        known = {self.other, self.member}
        box("cd ~ && (setsid x-terminal-emulator -T third -e claude 第三位 </dev/null >/dev/null 2>&1 &)")
        third = until(lambda: next((a["session"] for a in self.page.evaluate("api('GET', '/api/overview')")["agents"] if a["session"] not in known), None),
                      "開不出第三個對話", 30)
        self.close()
        self.settings(agent=self.other, backup=self.member, third=third)
        turns = [(self.other, "第一位"), (self.member, "第二位"), (third, "第三位")]
        for n, (session, who) in enumerate(turns):
            if n + 1 < len(turns):
                self.idle(turns[n + 1][0])
            self.dm(session, "先忙一下")
            until(lambda: self.page.evaluate("api('GET', '/api/friends')")["agents"][session]["status"] == "busy", f"{who}在忙，畫面卻沒有顯示忙碌", 40)
            text = f"{who}在忙"
            self.inviter.send(text)
            if n + 1 < len(turns):
                after, name = turns[n + 1]
                self.told(after, text, f"{who}在忙，沒有改叫{name}")
                if text in self.chat(session):
                    raise Broken(f"在忙的{who}也收到了")
            else:
                expect(self.friends_page().locator(".letter").last, "都在忙，信沒有留在收件箱").to_contain_text("收件箱 · 助手都忙碌或未開啟", timeout=30000)
        box("touch ~/free")

    def friends_full(self):
        """助手的視窗都關了：信留在收件箱；同一位朋友滿 5 則就不能再傳"""
        box("pkill -f 'claude 你好'; pkill -f /usr/local/bin/claude; sleep 1")
        count = lambda: int(re.search(r"收件箱 (\d+) / 5 則", self.friends_page().locator("#page").inner_text())[1])
        while count() < 5:
            before = count()
            self.inviter.send(f"視窗關了 {before}")
            until(lambda: count() == before + 1, "沒開著的時候來信，沒有留在收件箱", 40)
        self.friends_page().locator("#page strong").scroll_into_view_if_needed()
        self.shot("friends-full")
        refused = self.inviter.send("第 6 則")
        until(lambda: self.inviter.status(refused) == "未寄出 · 對方收件箱已滿", lambda: "收件箱滿了，朋友那邊卻顯示：" + self.inviter.status(refused), 30)
        if count() != 5:
            raise Broken("收件箱超過上限了")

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
    ("friends-letters", Visit.friends_letters, ("friends-join",)),
    ("friends-invite", Visit.friends_invite, ("friends-letters",)),
    ("friends-away", Visit.friends_away, ("hook-registers", "friends-invite")),
    ("friends-told", Visit.friends_told, ("hook-registers", "friends-letters")),
    ("friends-reply", Visit.friends_reply, ("friends-told",)),
    ("friends-assistant", Visit.friends_assistant, ("reply", "hook-registers", "friends-letters")),
    ("friends-auto", Visit.friends_auto, ("reply", "friends-letters")),
    ("friends-busy", Visit.friends_busy, ("reply", "hook-registers", "friends-letters")),
    ("friends-full", Visit.friends_full, ("friends-letters",)),
    ("no-errors", Visit.no_errors, ("page",)),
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
