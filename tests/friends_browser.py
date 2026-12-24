"""Optional Playwright smoke test. Run under the shared Chrome flock (see docs)."""
import os
from pathlib import Path
import sys

from playwright.sync_api import expect, sync_playwright

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path=os.environ.get("CHROME"), args=["--disable-background-networking"])
    pages, errors = [], []
    for width in (1400, 412):
        page = browser.new_page(viewport={"width": width, "height": 900})
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", lambda r: r.continue_() if r.request.url.startswith("http://127.0.0.1:") else r.abort())
        pages.append(page)
    a, b = pages

    def click(p, name):
        p.get_by_role("button", name=name, exact=True).first.click(timeout=8000)

    def login(p, url, key):
        p.goto(url)
        p.fill("#key", key)
        click(p, "開啟朋友")
        p.wait_for_selector("#grid", timeout=4000)

    def shot(p, name):
        assert p.evaluate("document.documentElement.scrollWidth<=innerWidth")
        p.screenshot(path=str(out / (name + ".png")), full_page=True)

    login(a, sys.argv[2], sys.argv[3])
    click(a, "邀請朋友")
    link = a.input_value("#ticket")
    assert link.startswith(sys.argv[4] + "#invite=")
    login(b, link, sys.argv[5])
    click(b, "接受邀請")
    for p in pages:
        p.wait_for_selector("code", timeout=6000)
    assert a.inner_text("code") == b.inner_text("code")
    for p in pages:
        click(p, "已核對，號碼相同")
    for p in pages:
        p.wait_for_selector("#composer", timeout=6500)
    b.locator("#prefs summary").click()
    b.select_option("#backup", "alternate")
    b.select_option("#third", "third")
    b.fill("#wakes", "1")
    click(b, "儲存設定")
    b.wait_for_selector("#prefs:not([open])")
    b.get_by_text("模擬助手忙閒", exact=True).click()
    b.select_option("#status-assistant", "busy")
    expect(b.locator('#status-assistant')).to_have_value('busy')
    b.get_by_text("模擬助手忙閒", exact=True).click()
    for n in (1, 2):
        a.fill("#letter", "週六幾點在哪裡集合？" if n == 1 else "也請確認人數")
        click(a, "預覽全文")
        click(a, "確認送出這一則")
        expect(a.locator(".draft")).to_have_count(0, timeout=8000)
        b.wait_for_selector(".letter", timeout=5000)
        expect(b.locator(".letter")).to_have_count(n, timeout=8000)
    assert "已交值班助手" in b.inner_text("#page")
    assert "離席額度用完" in b.inner_text("#page")
    assert b.locator(".draft").count() == 1
    shot(b, "phone")
    click(b, "確認送出這一則")
    expect(a.locator(".letter")).to_have_count(3, timeout=8000)
    shot(a, "desktop")
    b.locator("#prefs summary").click()
    shot(b, "settings")
    b.locator("#prefs summary").click()
    b.get_by_text("模擬助手忙閒", exact=True).click()
    click(b, "模擬主人傳私訊")
    expect(b.locator("#away")).to_contain_text("主人在", timeout=6000)
    click(a, "暫停")
    click(a, "恢復")
    expect(a.locator("#composer")).to_be_visible()
    # A withdrawn invite nobody accepted disappears. A former friend stays as disconnected.
    click(a, "邀請朋友")
    expect(a.locator(".friend")).to_have_count(2)
    expect(a.locator("#page")).to_contain_text("等待對方接受")
    click(a, "撤銷邀請")
    click(a, "確認")
    expect(a.locator(".friend")).to_have_count(1)
    expect(a.locator("#page h2")).to_have_text("小林")
    click(a, "解除連線")
    click(a, "確認")
    expect(a.locator("#page .badge")).to_have_text("已斷開")
    expect(a.locator(".friend")).to_contain_text("已斷開")
    assert "等待對方接受" not in a.inner_text("#page") and "已解除" not in a.inner_text("#grid")
    shot(a, "disconnected")
    assert not errors, errors
    browser.close()
    print("PASS 412/1400 invite, pairing, limits, fallback, approval, reply, presence, pause, withdrawn invite and disconnect", flush=True)
