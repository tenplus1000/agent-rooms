"""Browser half of tests.friends_app_check. Only accepts the transient test origins."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import urllib.request

from playwright.sync_api import expect, sync_playwright


def only_core(*allowed):
    def route(request_route):
        if request_route.request.url.startswith(allowed):
            request_route.continue_()
        else:
            request_route.abort()
    return route


def check():
    out = Path("data/friends-app")
    out.mkdir(parents=True, exist_ok=True)
    expect.set_options(timeout=20000)
    with ExitStack() as stack:
        pw = stack.enter_context(sync_playwright())
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROME"), args=["--disable-background-networking"])
        stack.callback(browser.close)
        pages, errors = [], []
        given = json.load(sys.stdin)
        for width, base, token, helper in given["endpoints"]:
            p = browser.new_page(viewport=dict(width=width, height=900))
            # Playwright's service_workers="block" reads navigator.serviceWorker
            # even in the opaque friends iframe, where Chromium throws. Block
            # registration only in the owner page and keep iframe errors visible.
            p.add_init_script("""if (window === top && 'serviceWorker' in navigator)
                navigator.serviceWorker.register = () => Promise.reject(new Error('offline UI test'))""")
            p.set_default_timeout(18000)
            p.on("pageerror", lambda error: errors.append(str(error)))
            p.route("**/*", only_core(base, helper) if helper else only_core(base))
            # The remote owner page has its bearer. A local page only knows where its helper listens.
            name, value = ("rooms.key", token) if token else ("rooms.localUrl", helper)
            p.add_init_script("if (window === top && location.href.startsWith(" + json.dumps(base) +
                              ")) localStorage.setItem(" + json.dumps(name) + ", JSON.stringify(" + json.dumps(value) + "))")
            pages.append((p, base))
        (a, url), (b, dest), (c, local), (d, android) = pages

        def enter(p):
            if p.locator("#mobileMenu").is_visible():
                p.click("#mobileMenu")
            p.click("[data-mecard]")
            p.click("[data-metab=friends]")
            return p.frame_locator(".mep iframe")

        def click(frame, label):
            frame.get_by_role("button", name=label, exact=True).first.click()

        def shot(p, name):
            frame = p.frames[-1]
            assert frame.evaluate("document.documentElement.scrollWidth<=innerWidth"), name
            p.screenshot(path=str(out / (name + ".png")), full_page=True)

        def invite():
            before = left.locator("#friends button").count()
            click(left, "邀請朋友")
            expect(left.locator("#friends button")).to_have_count(before + 1)
            link = left.locator("#ticket").input_value()
            assert link.startswith("agentrooms://friends/#invite=")
            return link

        def offer(frame):
            """The guest sees who invites and which relay before anything is connected."""
            expect(frame.locator("#inviter")).to_have_text("小安 邀請你")
            expect(frame.locator("#relay")).to_have_text(given["origin"])

        a.goto(url)
        left = enter(a)
        expect(left.locator("#grid")).to_be_visible()
        invitation = invite()
        b.goto(dest)
        empty = enter(b)
        expect(empty.locator("#setup")).to_be_visible()
        expect(empty.locator("#grid")).to_be_hidden()
        shot(b, "phone-fresh")
        b.goto("about:blank")
        b.goto(dest + "#" + invitation.split("#")[1])
        right = b.frame_locator("#appPage iframe")
        offer(right)
        right.locator("#myname").fill("小林")
        right.locator("#connect").scroll_into_view_if_needed()
        shot(b, "phone-offer")
        click(right, "接上這個中繼並接受邀請")
        assert "#" not in b.url
        for frame in (left, right):
            expect(frame.locator("code")).to_be_visible()
        assert left.locator("code").inner_text() == right.locator("code").inner_text()
        shot(b, "phone-code")
        for frame in (left, right):
            click(frame, "已核對，號碼相同")
        for frame in (left, right):
            expect(frame.locator("#composer")).to_be_visible()
        b.click("#appPage header button")
        left.locator("#letter").fill("週六下午三點在東門集合，方便嗎？")
        click(left, "預覽全文")
        click(left, "確認送出這一則")
        expect(b.locator("[data-mecard]")).to_contain_text("朋友 1")
        b.click("#mobileMenu")
        shot(b, "phone-entry")
        b.click("#mobileMenu")
        b.evaluate("openPushedRoom('friends')")
        expect(right.locator(".letter")).to_be_visible()
        right.locator(".letter").scroll_into_view_if_needed()
        shot(b, "phone")
        click(right, "標為已讀")
        expect(b.locator("[data-mecard]")).not_to_contain_text("朋友")
        click(right, "自己回覆")
        right.locator("#letter").fill("好，週六下午三點見。")
        b.wait_for_function("document.querySelector('#appPage iframe').typed")
        b.evaluate("openPushedRoom('friends')")
        assert right.locator("#letter").input_value() == "好，週六下午三點見。", "點通知弄丟寫到一半的信"
        click(right, "預覽全文")
        click(right, "確認送出這一則")
        expect(left.locator(".letter")).to_have_count(2)
        shot(a, "desktop")
        a.click(".me-close")
        expect(a.locator("[data-mecard]")).to_contain_text("朋友 1")
        shot(a, "desktop-entry")
        b.click("#appPage header button")
        phone = enter(b)
        expect(phone.locator(".letter").first).to_be_visible()
        shot(b, "phone-personal")

        def assistant_writes(text):
            """The guest's contact assistant asks to send a letter, as `room friend send` does."""
            urllib.request.urlopen(urllib.request.Request(dest + "api/friends/send", json.dumps(
                {"as": "assistant", "to": "小安", "text": text}).encode(), {"Content-Type": "application/json"}), timeout=10).read()

        mail = phone.locator(".draft")
        assistant_writes("週六的活動我可以帶點心。")
        assistant_writes("這封不寄。")
        expect(mail).to_have_count(2)
        expect(mail.first).to_contain_text("待核准 · 給 小安 的信 · 維修 寫的")
        expect(phone.locator("#friends")).to_contain_text("2 封待核准")
        expect(b.locator("[data-mecard]")).to_contain_text("朋友 2")
        mail.first.scroll_into_view_if_needed()
        shot(b, "phone-assistant-letter")
        click(mail.last, "不寄")
        click(phone, "確認")
        expect(mail).to_have_count(1)
        click(mail, "修改")
        phone.locator("#letter").fill("週六我帶點心和飲料。")
        click(phone, "預覽全文")
        expect(mail).to_have_count(1)       # the rewritten letter takes the place of the assistant's
        expect(mail).to_contain_text("週六我帶點心和飲料。")
        assistant_writes("另外，停車場在東門旁邊。")
        expect(mail).to_have_count(2)
        click(mail.last, "確認送出這一則")
        expect(mail).to_have_count(1)
        click(mail, "確認送出這一則")
        expect(mail).to_have_count(0)
        expect(b.locator("[data-mecard]")).not_to_contain_text("朋友")
        b.click("[data-metab=cal]")
        expect(b.locator(".mep iframe")).to_have_count(0)

        left = enter(a)
        expect(left.locator("#grid")).to_be_visible()
        expect(left.locator(".letter:not(.mine)")).to_have_count(3)
        assert "這封不寄" not in left.locator("#page").inner_text() and "帶點心。" not in left.locator("#page").inner_text()
        c.goto(local)
        paste = enter(c)
        expect(paste.locator("#setup")).to_be_visible()
        shot(c, "desktop-fresh")
        paste.locator("#first").fill(given["refused"][1])
        click(paste, "核對邀請")
        expect(paste.locator("#error")).to_contain_text("不是 https")
        expect(paste.locator("#offer")).to_be_hidden()
        paste.locator("#first").fill(invite())
        click(paste, "核對邀請")
        offer(paste)
        expect(paste.locator("#error")).to_be_hidden()
        shot(c, "desktop-offer")
        click(paste, "接上這個中繼並接受邀請")
        expect(paste.locator("code")).to_be_visible()
        paste.locator("#join summary").click()
        paste.locator("#inv").fill(given["refused"][0])
        paste.locator("#preview").click()
        expect(paste.locator("#error")).to_contain_text("另一個中繼")
        shot(c, "desktop-refused")

        d.goto(android)
        d.wait_for_function("!!S.ov")
        d.evaluate("link => openPushedRoom(link)", "friends#" + invite().split("#")[1])      # what the App hands over
        app = d.frame_locator("#appPage iframe")
        offer(app)
        click(app, "接上這個中繼並接受邀請")
        expect(app.locator("code")).to_be_visible()
        for p in (b, c, d):
            expect(p.locator(".friend-key")).to_have_count(0)
        assert not errors, errors
        print("PASS 412/1400 cores without configuration or typed key connect by link, paste and App handoff, refusals, owner bearer, deep link, pairing, send, notification route, unread/read, reply and letters written by the assistant (hold, discard, rewrite, approve)", flush=True)


if __name__ == "__main__":
    check()
