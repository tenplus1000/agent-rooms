"""Browser half of tests.friends_app_check. Only accepts the transient test origins."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys

from playwright.sync_api import expect, sync_playwright


def only_core(base):
    def route(request_route):
        if request_route.request.url.startswith(base):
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
        for width, base, token in json.load(sys.stdin):
            p = browser.new_page(viewport=dict(width=width, height=900))
            # Playwright's service_workers="block" reads navigator.serviceWorker
            # even in the opaque friends iframe, where Chromium throws. Block
            # registration only in the owner page and keep iframe errors visible.
            p.add_init_script("""if (window === top && 'serviceWorker' in navigator)
                navigator.serviceWorker.register = () => Promise.reject(new Error('offline UI test'))""")
            p.set_default_timeout(18000)
            p.on("pageerror", lambda error: errors.append(str(error)))
            p.route("**/*", only_core(base))
            p.add_init_script("if (window === top && location.href.startsWith(" + json.dumps(base) +
                              ")) localStorage.setItem('rooms.key', JSON.stringify(" + json.dumps(token) + "))")
            pages.append((p, base))
        (a, url), (b, dest) = pages

        def enter(p):
            if p.locator("#mobileMenu").is_visible():
                p.click("#mobileMenu")
            p.click("[data-mecard]")
            p.click("[data-metab=friends]")
            frame = p.frame_locator(".mep iframe")
            expect(frame.locator("#grid")).to_be_visible()
            return frame

        def click(frame, label):
            frame.get_by_role("button", name=label, exact=True).first.click()

        def shot(p, name):
            frame = p.frames[-1]
            assert frame.evaluate("document.documentElement.scrollWidth<=innerWidth")
            p.screenshot(path=str(out / (name + ".png")), full_page=True)

        a.goto(url)
        left = enter(a)
        click(left, "邀請朋友")
        invitation = left.locator("#ticket").input_value()
        assert invitation.startswith("agentrooms://friends/#invite=")
        b.goto(dest + "#" + invitation.split("#")[1])
        right = b.frame_locator("#appPage iframe")
        click(right, "接受邀請")
        assert "#" not in b.url
        for frame in (left, right):
            expect(frame.locator("code")).to_be_visible()
        assert left.locator("code").inner_text() == right.locator("code").inner_text()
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
        b.click("[data-metab=cal]")
        expect(b.locator(".mep iframe")).to_have_count(0)
        assert not errors, errors
        print("PASS 412/1400 owner bearer, deep link, pairing, send, notification route, unread/read and reply", flush=True)


if __name__ == "__main__":
    check()
