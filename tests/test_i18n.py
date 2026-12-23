"""語言切換：字串表齊不齊、核心的設定、網頁、命令列、送給成員的規則、MCP、安裝時選語言。"""
import http.client
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from rooms import cli, i18n, server
from rooms.core import USER, Core, RoomError
from rooms.i18n import tr
from tests.platforms import covers, simulate

REPO = Path(__file__).resolve().parent.parent
HAN = re.compile("[\u3400-\u9fff]")


def load(path):
    spec = importlib.util.spec_from_file_location(Path(path).stem.replace("-", "_") + "_tool", REPO / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Zh(unittest.TestCase):
    """每個測試結束都回到中文，別的測試才不受影響。"""

    def setUp(self):
        self.addCleanup(i18n.set_lang, "zh")
        i18n.set_lang("zh")

    def core(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Core(tmp.name)


class Table(Zh):
    def test_every_string_has_english_and_matching_slots(self):
        self.assertEqual(load("contrib/i18n.py").problems(), [], "跑 python3 contrib/i18n.py wrap，再把缺的補進字串表")

    def test_wrap_has_nothing_left_to_do(self):
        for f in load("contrib/i18n.py").python_files():
            self.assertEqual(f.wrap(), f.src, f.path)

    def test_no_chinese_left_in_the_english(self):
        for name in ("rooms/i18n_en.json", "rooms/web/i18n_en.json"):
            table = json.loads((REPO / name).read_text(encoding="utf-8"))
            left = [v for v in table.values() if HAN.search(v) and v != "Language 語言"]
            self.assertEqual(left, [], name)

    def test_slots_plurals_and_braces(self):
        self.assertEqual(i18n.fill("{0} {0:room|rooms}", (1,)), "1 room")
        self.assertEqual(i18n.fill("{0} {0:room|rooms}", (0,)), "0 rooms")
        self.assertEqual(i18n.fill("{1:.2f} {0!r} {{x}}", ("a", 0.5)), "0.50 'a' {x}")
        self.assertEqual(tr("上下文設定要是 {mode, window, warn}"), "上下文設定要是 {mode, window, warn}")
        self.assertEqual(tr("沒有這間房：{0}", "{1}"), "沒有這間房：{1}")          # 參數裡的大括號不再展開

    def test_unknown_string_falls_back_to_chinese(self):
        i18n.set_lang("en")
        self.assertEqual(tr("字串表裡沒有的字"), "字串表裡沒有的字")


class CoreSetting(Zh):
    def test_new_install_follows_rooms_lang_and_keeps_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, ROOMS_LANG="en"):
                self.assertEqual(Core(tmp).language(), "en")
            self.assertEqual(Core(tmp).language(), "en")                   # 存下來了，之後環境變數不再算數

    def test_new_install_without_rooms_lang_follows_the_system(self):
        for said, want in (("zh_TW.UTF-8", "zh"), ("de_DE.UTF-8", "en")):
            with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, ROOMS_LANG="", LC_ALL=said):
                self.assertEqual(Core(tmp).language(), want)

    def test_data_from_before_the_setting_stays_chinese(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, ROOMS_LANG="", LC_ALL="en_US.UTF-8"):
            state = Core(tmp).state
            state.pop("settings")
            (Path(tmp) / "state.json").write_text(json.dumps(state), encoding="utf-8")
            self.assertEqual(Core(tmp).language(), "zh")

    def test_only_the_user_switches_and_everything_follows(self):
        core = self.core()
        core.register("s-a", "claude", "甲")
        with self.assertRaises(RoomError):
            core.set_language("s-a", "en")
        with self.assertRaises(RoomError):
            core.set_language(USER, "fr")
        core.set_language(USER, "en")
        with self.assertRaisesRegex(RoomError, "No such room: R9"):
            core.room(USER, "R9")
        view = core.overview(USER)
        self.assertEqual(view["settings"]["language"], "en")
        self.assertEqual(view["tool_kinds"]["dashboard"], "Dashboards")
        self.assertEqual(view["role_titles"], {"maintainer": "maintainer", "resident": "resident"})
        self.assertEqual(core.plan(USER)["statuses"]["done"], "closed")
        core.set_language(USER, "zh")
        self.assertEqual(core.overview(USER)["role_titles"]["maintainer"], "維修")

    def test_default_role_names_change_and_both_reach_it(self):
        core = self.core()
        core.register("s-m", "claude", "阿明")
        core.register("s-a", "claude", "甲")
        core.set_global(USER, "s-m", "maintainer")
        room = core.create_room("s-a", "一號")["room_id"]
        core.set_language(USER, "en")
        self.assertEqual(core.overview(USER)["globals"]["s-m"]["alias"], "maintainer")
        for name in ("maintainer", "維修", "阿明"):
            self.assertEqual(core.post("s-a", room, f"@{name} hi")["mentions"], ["s-m"], name)
        self.assertIn("(maintainer)", core.post("s-m", room, "ok")["from_name"].replace("（", "(").replace("）", ")"))

    def test_a_name_the_user_chose_is_left_alone(self):
        core = self.core()
        core.register("s-m", "claude", "阿明")
        core.set_global(USER, "s-m", "maintainer")
        core.set_role_title(USER, "maintainer", "管家")
        core.set_language(USER, "en")
        self.assertEqual(core.overview(USER)["globals"]["s-m"]["alias"], "管家")

    def test_words_sent_by_the_rooms_never_count_as_the_users(self):
        """原話查核：換過語言，兩種語言送進去的房間訊息都不能算使用者說的。"""
        for lang in i18n.LANGS:
            i18n.set_lang(lang)
            sent = [tr("你現在在 {0} 的房間工具裡", cli.USER_NAME) + "…", tr("【房間叫醒】") + "hi",
                    "rules\n\n" + tr("房間的新訊息：\n") + "x"]
            rules = tr(cli.RULES).replace("{user}", cli.USER_NAME)
            for other in i18n.LANGS:
                i18n.set_lang(other)
                for text in sent + [rules]:
                    self.assertTrue(Core._relayed(text), (lang, other, text[:40]))


class Page(Zh):
    def test_chinese_page_is_the_file_itself(self):
        for name in ("index.html", "sw.js", "manifest.webmanifest"):
            path = server.INDEX_HTML.parent / name
            self.assertEqual(i18n.page(path, "zh"), path.read_bytes())

    def test_untranslated_round_trip_changes_nothing(self):
        """認字串的程式只要認錯一個引號，抄出來就會不一樣。"""
        src = server.INDEX_HTML.read_text(encoding="utf-8")
        self.assertEqual(i18n.translate_html(src, {}), src)

    def test_english_page_has_no_chinese_outside_comments(self):
        page = i18n.page(server.INDEX_HTML, "en").decode()
        self.assertIn('<html lang="en">', page)
        seen = []
        i18n.translate_html(page, {}, seen)
        self.assertEqual([s for s in seen if HAN.search(s) and s not in ("Language 語言",)], [])

    @unittest.skipUnless(__import__("shutil").which("node"), "找不到 node，網頁程式的語法沒有查")
    def test_english_script_parses(self):
        page = i18n.page(server.INDEX_HTML, "en").decode()
        script = re.search(r"<script>(.*?)</script>", page, re.S).group(1)
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8") as fh:
            fh.write(script)
            fh.flush()
            got = subprocess.run(["node", "--check", fh.name], capture_output=True, text=True)
        self.assertEqual(got.returncode, 0, got.stderr[:800])

    def test_js_literals(self):
        table = {"關": 'say "off"', "有 {0} 間、{1}": "{1}: {0} {0:room|rooms}", "內": "in", "內/*狀態*/": "state", "外{0}": "out{0}"}
        cases = {
            'a = "關"; // "關"': 'a = "say \\"off\\""; // "關"',
            "x = `有 ${n} 間、${m.a}`": 'x = `${m.a}: ${n} ${(n) == 1 ? "room" : "rooms"}`',
            "x = `外${b ? `內` : \"關\"}`": 'x = `out${b ? `in` : "say \\"off\\""}`',
            "x = /[\"']關/.test(y) / 2 + '內'": "x = /[\"']關/.test(y) / 2 + 'in'",
            'x = [a && "內"/*狀態*/, "內"]': 'x = [a && "state"/*狀態*/, "in"]',
            "/* '關' */ f(`{${o}}`)": "/* '關' */ f(`{${o}}`)",
        }
        for src, want in cases.items():
            self.assertEqual(i18n.translate_js(src, table), want)

    def test_http_serves_the_language_and_says_which(self):
        core = self.core()
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(core))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

        def ask(method, path, body=None):
            conn = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=10)
            conn.request(method, path, json.dumps(body) if body else None, {"Content-Type": "application/json"})
            resp = conn.getresponse()
            text = resp.read().decode()
            conn.close()
            return resp.getheader(i18n.HEADER), text

        lang, page = ask("GET", "/")
        self.assertEqual((lang, '<html lang="zh-Hant">' in page), ("zh", True))
        before = ask("GET", "/sw.js")[1]
        self.assertEqual(json.loads(ask("POST", "/api/settings/language", {"as": USER, "language": "en"})[1])["result"], "en")
        lang, page = ask("GET", "/")
        self.assertEqual((lang, '<html lang="en">' in page, "+ New room" in page), ("en", True, True))
        self.assertNotEqual(re.search(r'BUILD = "(\w+)"', before)[1], re.search(r'BUILD = "(\w+)"', ask("GET", "/sw.js")[1])[1])
        self.assertIn("No such room", ask("GET", f"/api/rooms/R9?as={USER}")[1])


class Members(Zh):
    EVENT = {"seq": 3, "room_id": "R1", "type": "post", "from": "x", "from_name": "乙", "text": "hi",
             "files": [{"name": "a.txt", "rel": "R1/a.txt"}]}

    def test_messages_and_rules_in_english(self):
        i18n.set_lang("en")
        line = cli.line_for(self.EVENT, "docs")
        self.assertTrue(line.startswith("[Room docs (R1) | from 乙] hi\n[Attachment] a.txt: "), line)
        for kind in ("notice", "backlog", "task", "join", "leave", "whiteboard", "linked", "tool_linked", "tool_unlinked", "unlinked",
                     "delivery", "off", "on", "hidden", "shown", "resumed", "owner", "room_created", "room_renamed", "gate"):
            event = {**self.EVENT, "type": kind, "from_name": "b", "count": 2, "since": 1, "task_id": "T1", "action": "claim",
                     "status": "active", "objective": "o", "other_name": "n", "other": "R2", "tool_name": "t", "tool": "K1",
                     "detail": "d", "by_name": "c", "owner_name": "z", "before_name": "y", "name": "r", "mode": "enforce",
                     "before": "off", "released": ["R3"], "quote": {"source": "R2", "at": "2026-12-01T00:00:00+00:00", "prob": 0.9}}
            self.assertIsNone(HAN.search(cli.line_for(event, "docs")), kind)

    def test_rules_keep_every_command_and_fit_the_hook(self):
        """英文的規則要提到跟中文一樣的指令；Claude 的 hook 一段只收 10,000 字元，規則不能吃掉太多。"""
        for rules in (cli.RULES, cli.CODEX_RULES, cli.CODEX_GLOBAL_RULES, cli.MAINTAINER_RULES, cli.RESIDENT_RULES):
            i18n.set_lang("en")
            english = tr(rules)
            self.assertIsNone(HAN.search(english))
            self.assertLess(len(english), 5000)
            for command in set(re.findall(r"`(?:\{room_cmd\} )?([a-z_]{3,})", rules)) | set(re.findall(r"--[a-z]+", rules)):
                self.assertIn(command, english)

    def test_owner_label(self):
        from rooms import identity
        i18n.set_lang("en")
        with mock.patch.object(identity, "OWNER_LABEL", "主持"):
            self.assertEqual(identity.owner_label(), "lead")
        with mock.patch.object(identity, "OWNER_LABEL", "captain"):
            self.assertEqual(identity.owner_label(), "captain")

    def test_programs_follow_the_core(self):
        i18n.heard({i18n.HEADER: "en"})
        self.assertEqual(tr("房間"), "Room")
        i18n.heard({})                            # 舊核心沒有這個標頭：不動
        self.assertEqual(tr("房間"), "Room")

    def test_mcp_tool_list(self):
        mcp = load("adapters/mcp/server.py")
        i18n.set_lang("en")
        tools = mcp.translated(mcp.TOOLS)
        self.assertIsNone(HAN.search(json.dumps(tools, ensure_ascii=False)))
        self.assertEqual([t["name"] for t in tools], [t["name"] for t in mcp.TOOLS])
        i18n.set_lang("zh")
        self.assertEqual(mcp.translated(mcp.TOOLS), mcp.TOOLS)

    def test_command_line_help(self):
        env = {**os.environ, "ROOMS_LANG": "en", "ROOMS_URL": "http://127.0.0.1:9", "PYTHONPATH": str(REPO)}
        for args in (["--help"], ["spawn", "--help"], ["plan", "row", "P1", "set", "--help"], ["read"]):
            got = subprocess.run([sys.executable, "-m", "rooms.cli", *args], env=env, capture_output=True, text=True, timeout=30)
            self.assertIsNone(HAN.search(got.stdout + got.stderr), got.stdout + got.stderr)


class Install(Zh):
    CLEAN = {"LC_ALL": "", "LC_MESSAGES": "", "LANG": "C.UTF-8", "ROOMS_LANG": ""}

    def test_locale_variables_first(self):
        for said, want in (("zh_TW.UTF-8", "zh"), ("zh_CN", "zh"), ("en_US.UTF-8", "en"), ("ja_JP.UTF-8", "en")):
            with mock.patch.dict(os.environ, {**self.CLEAN, "LANG": said}):
                self.assertEqual(i18n.system_language(), want)

    @covers("rooms.i18n.system_language", os="darwin")
    def test_mac_asks_the_preferred_languages(self):
        for said, want in (('(\n    "zh-Hant-TW",\n    "en-TW"\n)', "zh"), ('(\n    "en-US",\n    "zh-Hant"\n)', "en")):
            with simulate("darwin"), mock.patch.dict(os.environ, self.CLEAN), mock.patch.object(i18n, "_run", return_value=said) as run:
                self.assertEqual(i18n.system_language(), want)
            self.assertEqual(run.call_args.args[0], "defaults")

    @covers("rooms.i18n.system_language", os="wsl")
    def test_wsl_asks_windows(self):
        for said, want in (("zh-TW", "zh"), ("en-GB", "en"), ("", "en")):
            with simulate("wsl"), mock.patch.dict(os.environ, self.CLEAN), mock.patch.object(i18n, "_run", return_value=said) as run:
                self.assertEqual(i18n.system_language(), want)
            self.assertIn("powershell.exe", run.call_args.args[0])

    @covers("rooms.i18n.system_language", os="linux")
    def test_linux_without_a_locale_is_english(self):
        with simulate("linux"), mock.patch.dict(os.environ, self.CLEAN), mock.patch.object(i18n, "_run") as run:
            self.assertEqual(i18n.system_language(), "en")
        run.assert_not_called()

    def test_set_language_writes_local_env(self):
        tool = load("contrib/set-language.py")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(tool, "tell_core", return_value=False), \
                mock.patch.object(tool.paths, "load_local_env"), mock.patch("builtins.print"):
            env = Path(tmp) / "local.env"
            env.write_text("ROOMS_USER_ID=alex", encoding="utf-8")
            self.assertEqual(tool.main(["en"], env), 0)
            self.assertEqual(env.read_text(encoding="utf-8"), "ROOMS_USER_ID=alex\nROOMS_LANG=en\n")
            self.assertEqual(tool.main(["zh-TW"], env), 0)
            self.assertEqual(env.read_text(encoding="utf-8"), "ROOMS_USER_ID=alex\nROOMS_LANG=zh\n")
            self.assertEqual(tool.main(["klingon"], env), 1)
            with mock.patch.dict(os.environ, {**self.CLEAN, "LANG": "fr_FR.UTF-8"}):
                self.assertEqual(tool.main([], env), 0)
            self.assertIn("ROOMS_LANG=en", env.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
