"""安卓 App 開的是核心現在的網頁：APK 裡不包網頁，兩邊各自看得出對方的版本。"""
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from rooms import server
from tests.http_case import JoiningServer, close_feed
from rooms.core import Core

REPO = Path(__file__).resolve().parent.parent
JAVA = REPO / "app/android/app/src/main/java/io/github/agentrooms/mobile"
PAGE = (REPO / "rooms/web/index.html").read_text(encoding="utf-8")


def java(name):
    return (JAVA / f"{name}.java").read_text(encoding="utf-8")


def number(pattern, text):
    return int(re.search(pattern, text).group(1))


class OnlinePage(unittest.TestCase):
    def test_apk_does_not_carry_the_room_page(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            shutil.copytree(REPO / "rooms/web", root / "rooms/web")
            (root / "app/android/app/src/main/res").mkdir(parents=True)
            shutil.copy(REPO / "app/prepare.py", root / "app/prepare.py")
            shutil.copytree(REPO / "rooms", root / "rooms", dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
            driver = root / "app/node_modules/driver.js"
            (driver / "dist").mkdir(parents=True)
            for name in ("dist/driver.css", "dist/driver.js.iife.js", "license"):
                (driver / name).write_text("x")
            old = root / "app/www"
            old.mkdir()
            (old / "en.html").write_text("<title>left by an earlier build</title>")
            subprocess.run([sys.executable, str(root / "app/prepare.py")], check=True)
            for page in old.glob("*.html"):
                self.assertLess(page.stat().st_size, 200, page.name)

    def test_driver_version_is_the_one_the_page_expects(self):
        package = (REPO / "app/package.json").read_text(encoding="utf-8")
        wanted = re.search(r"/ajax/libs/driver\.js/([\d.]+)/", PAGE).group(1)
        self.assertIn(f'"driver.js": "{wanted}"', package)


class Versions(unittest.TestCase):
    def test_page_gates_every_native_call(self):
        table = dict(re.findall(r"(\w+): (\d+)", re.search(r"const APK_SINCE = \{(.*?)\}", PAGE).group(1)))
        self.assertEqual(len(re.findall(r"Capacitor\.Plugins", PAGE)), 1, "原生功能一律經過 apkCall")
        used = set(re.findall(r'apk(?:Call|Can)\("(\w+)"', PAGE))
        native = set(re.findall(r"@PluginMethod public void (\w+)", java("RoomsPlugin")))
        self.assertEqual(used, set(table))
        self.assertEqual(native, set(table))
        self.assertEqual(max(map(int, table.values())), number(r"int VERSION = (\d+)", java("RoomsPlugin")))

    def test_this_app_accepts_this_core(self):
        self.assertLessEqual(number(r"int API = (\d+)", java("CoreInfo")), server.API)
        self.assertIn(f'"{server.API_HEADER}"', java("CoreInfo"))

    def test_native_code_calls_a_function_the_page_has(self):
        names = [n for f in ("MainActivity", "RoomsWebView") for n in re.findall(r'"(\w+)\(" \+ JSONObject', java(f))]
        self.assertEqual(names, ["viewingRoom", "openPushedRoom", "keyboardImage"])
        for name in names:
            self.assertIn(f"function {name}(", PAGE)

    def test_every_answer_tells_the_core_version(self):
        with tempfile.TemporaryDirectory() as d:
            core = Core(Path(d))
            httpd = JoiningServer(("127.0.0.1", 0), server.make_handler(core, remote=True))
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            try:
                key = core.issue_key(server.USER, server.USER, "phone")["key"]
                base = f"http://127.0.0.1:{httpd.server_port}"
                for path, code in (("/", 200), ("/api/push", 401), ("/api/none", 401), ("/api/notifications", 200)):
                    headers = {"Authorization": "Bearer " + key} if path == "/api/notifications" else {}
                    try:
                        resp = urllib.request.urlopen(urllib.request.Request(base + path, headers=headers), timeout=10)
                    except urllib.error.HTTPError as error:
                        resp = error
                    with resp:
                        self.assertEqual(resp.status, code, path)
                        self.assertEqual(resp.headers["X-Rooms-Api"], str(server.API), path)
                        self.assertIn(resp.headers["X-Rooms-Lang"], ("zh", "en"), path)
            finally:
                close_feed(httpd, core)


if __name__ == "__main__":
    unittest.main()
