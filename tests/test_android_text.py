"""安卓 App 原生畫面的文字：中英文逐條對得上，跟網頁、README 用同一個名稱，程式不會繞過房間的語言。"""
import json
import re
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MAIN = REPO / "app/android/app/src"
RES = MAIN / "main/res"
HAN = re.compile("[\u3400-\u9fff]")


def strings(folder):
    """名稱 → 文字，不含標了 translatable="false" 的（兩種語言相同）。"""
    rows = ET.parse(RES / folder / "strings.xml").getroot().iter("string")
    return {r.get("name"): "".join(r.itertext()) for r in rows if r.get("translatable") != "false"}


class AndroidText(unittest.TestCase):
    def setUp(self):
        self.en, self.zh = strings("values"), strings("values-b+zh+Hant")

    def test_every_string_is_in_both_languages(self):
        self.assertEqual(sorted(self.en), sorted(self.zh))
        self.assertEqual([k for k, v in self.zh.items() if not HAN.search(v) and v != self.en[k]], [])
        self.assertEqual([k for k, v in self.en.items() if HAN.search(v)], [])
        slots = re.compile(r"%(?:\d+\$)?[sd]")
        for name in self.en:
            self.assertEqual(sorted(slots.findall(self.en[name])), sorted(slots.findall(self.zh[name])), name)

    def test_only_one_chinese_folder(self):
        # values-zh 沒標文字，安卓當成簡體，繁體手機對不上會退回英文
        self.assertEqual([p.name for p in RES.glob("values-*zh*")], ["values-b+zh+Hant"])

    def test_layouts_have_no_text_of_their_own(self):
        for page in (RES / "layout").glob("*.xml"):
            for text in re.findall(r'android:(?:text|hint|contentDescription)="([^"]*)"', page.read_text(encoding="utf-8")):
                self.assertTrue(text.startswith("@"), f"{page.name}: {text}")

    def test_native_code_goes_through_the_room_language(self):
        # 直接拿 activity／service 的 Context 開視窗或跳提示，會變成手機的語言
        direct = re.compile(r"makeText\(\w+, R\.string|AlertDialog\.Builder\((?:activity|this)\)|(?<![\w.])getString\(R\.string\.(?!app_name)"
                            r"|(?:activity|context|app)\.getString\(|getLayoutInflater\(")
        found = [f"{p.name}: {m.group()}" for p in MAIN.glob("*/java/**/*.java") if "androidTest" not in p.parts
                 for m in direct.finditer(p.read_text(encoding="utf-8"))]
        self.assertEqual(found, [])

    def test_same_names_as_the_page_and_the_readme(self):
        page = json.loads((REPO / "rooms/web/i18n_en.json").read_text(encoding="utf-8"))
        self.assertEqual(page[self.zh["options"]], self.en["options"])
        en, zh = (re.sub(r"\s+", " ", (REPO / f).read_text(encoding="utf-8")) for f in ("README.md", "README.zh-TW.md"))
        for name in ("options", "edit", "forget", "live", "push", "normal", "urgent", "battery", "minutes", "apply"):
            self.assertIn(f"**{self.en[name]}**", en.replace("**Settings → ", "**"), name)
            self.assertIn(f"「{self.zh[name]}」", zh.replace("「設定 → ", "「"), name)


if __name__ == "__main__":
    unittest.main()
