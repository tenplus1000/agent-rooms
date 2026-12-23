"""App 外殼的靜態檔：通知 badge 是 96×96 單色透明底剪影、sw.js 帶它、核心送 sw.js 時換入畫面版本雜湊。"""
import json
import re
import tempfile
from unittest import mock
import unittest
from pathlib import Path

from rooms import server

WEB = Path(server.__file__).parent / "web"


class BadgeTest(unittest.TestCase):
    def test_badge_is_mono_white_transparent_96(self):
        from PIL import Image
        im = Image.open(WEB / "badge-96.png").convert("RGBA")
        self.assertEqual(im.size, (96, 96))
        alphas = [a for *_, a in im.getdata()]
        self.assertEqual(alphas[0], 0)                      # 四角透明
        self.assertGreater(sum(1 for a in alphas if a > 0), 400)
        self.assertTrue(all((r, g, b) == (255, 255, 255) for r, g, b, a in im.getdata() if a > 0))

    def test_service_worker_uses_badge_and_color_icon(self):
        sw = (WEB / "sw.js").read_text(encoding="utf-8")
        self.assertIn('badge: "badge-96.png"', sw)
        self.assertIn('icon: "icon-192.png"', sw)
        self.assertIn('"badge-96.png"', re.search(r"const FILES = \[(.*?)\];", sw, re.S).group(1))
        self.assertIn("/badge-96.png", server.ICONS)

    def test_android_status_icon_is_the_same_badge(self):
        app = WEB.parent.parent / "app"
        res = app / "android/app/src/main/res"
        self.assertEqual(list(res.glob("drawable*/ic_notify.xml")), [])     # 舊的是另外畫的線框
        self.assertRegex((app / "prepare.py").read_text(encoding="utf-8"),
                         r'copyfile\(web / "badge-96\.png", .*"ic_notify\.png"\)')


class BuildStampTest(unittest.TestCase):
    def test_build_is_stable_hex(self):
        self.assertRegex(server.web_build(), r"^[0-9a-f]{12}$")
        self.assertEqual(server.web_build(), server.web_build())

    def test_build_changes_when_page_changes(self):
        before = server.web_build()
        original = server.INDEX_HTML
        try:
            with tempfile.TemporaryDirectory() as d:
                fake = Path(d) / "index.html"
                fake.write_bytes(original.read_bytes() + b"<!-- x -->")
                server.INDEX_HTML = fake
                self.assertNotEqual(server.web_build(), before)
        finally:
            server.INDEX_HTML = original
        self.assertEqual(server.web_build(), before)


class AppPagesTest(unittest.TestCase):
    def pages(self, lang):
        src = server.web_index(lang).decode("utf-8")
        self.assertEqual(src.count("</script>"), 1)
        return json.JSONDecoder().raw_decode(src.split("const appPages = ", 1)[1])[0]

    def test_resident_page_uses_the_current_language(self):
        for lang, title in (("zh", "常駐私訊"), ("en", "Resident chat")):
            item = next(p for p in self.pages(lang) if p["name"] == title)
            self.assertTrue(item["icon"])
            self.assertIn("open-resident", item["html"])

    def test_bundled_html_is_data_and_updates_the_build(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(server, "INDEX_HTML", Path(d) / "index.html"):
            server.INDEX_HTML.write_bytes((WEB / "index.html").read_bytes())
            self.assertEqual(self.pages("zh"), [])
            folder = Path(d) / "pages" / "demo"
            folder.mkdir(parents=True)
            info = folder / "page.json"
            info.write_text('{"name":"</script>", "icon":"+"}', encoding="utf-8")
            html = folder / "index.html"
            content = "<script>test()</script>"
            html.write_text(content, encoding="utf-8")
            self.assertEqual(self.pages("en"), [{"name": "</script>", "icon": "+", "html": content}])
            before = server.web_build()
            html.write_text("sample", encoding="utf-8")
            self.assertNotEqual(server.web_build(), before)
            info.write_text("[]", encoding="utf-8")
            with mock.patch("sys.stderr"):
                self.assertEqual(self.pages("zh"), [])

    def test_linked_files_are_not_served(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(server, "INDEX_HTML", Path(d) / "index.html"):
            server.INDEX_HTML.write_bytes((WEB / "index.html").read_bytes())
            folder = Path(d) / "pages" / "demo"
            folder.mkdir(parents=True)
            (folder / "page.json").write_text('{"name":"demo", "icon":"+"}', encoding="utf-8")
            (folder / "index.html").symlink_to(server.INDEX_HTML)
            self.assertEqual(self.pages("zh"), [])


if __name__ == "__main__":
    unittest.main()
