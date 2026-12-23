"""發布 APK 用的兩支程式：版本號只增不減、內容檢查擋得住私人的東西。"""
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem + "_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class VersionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "repo"
        (self.root / "app").mkdir(parents=True)
        shutil.copy(REPO / "app/version.py", self.root / "app/version.py")
        self.git("init", "-q", "-b", "main")
        self.git("add", "app/version.py")
        self.commit("app/a", "1")

    def tearDown(self):
        self._tmp.cleanup()

    def git(self, *args, where=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(where or self.root), *args],
                       check=True, capture_output=True, env=env)

    def commit(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        self.git("add", name)
        self.git("commit", "-qm", name)

    def code(self, root=None):
        return load((root or self.root) / "app/version.py").code()

    def test_only_what_goes_into_the_apk_counts(self):
        first = self.code()
        self.commit("rooms/core.py", "x")
        self.commit("app/android/app/src/androidTest/T.java", "x")
        self.assertEqual(self.code(), first)
        self.commit("app/a", "2")
        self.commit("rooms/web/badge-96.png", "x")
        self.assertEqual(self.code(), first + 2)

    def test_a_merge_never_lowers_the_number(self):
        self.git("checkout", "-qb", "side")
        self.commit("app/a", "2")
        self.commit("app/a", "1")                        # 改了又改回來：合併後內容跟主線一樣，一般的計數會略過這兩個
        self.git("checkout", "-q", "main")
        self.commit("app/b", "1")
        before = self.code()
        self.git("merge", "-q", "--no-edit", "side")
        self.assertGreaterEqual(self.code(), before + 2)

    def test_the_published_number_wins_and_a_shallow_clone_says_so(self):
        shallow = Path(self._tmp.name) / "shallow"
        self.commit("app/a", "3")
        self.git("clone", "-q", "--depth", "1", self.root.as_uri(), str(shallow))
        with self.assertRaisesRegex(SystemExit, "unshallow"):
            self.code(shallow)
        (shallow / "app/version.properties").write_text("code=41\n")
        self.assertEqual(self.code(shallow), 41)


class ContentTest(unittest.TestCase):
    CLEAN = {"assets/capacitor.config.json": json.dumps({"appId": "a", "appName": "b", "webDir": "www"}).encode(),
             "assets/public/index.html": b"<!doctype html>", "classes.dex": b"\x00https://www.w3.org/2000/svg\x00",
             "resources.arsc": "https://<machine>.ts.net/".encode()}

    def check(self, private=(), **extra):
        with tempfile.TemporaryDirectory() as d:
            apk = Path(d) / "a.apk"
            with zipfile.ZipFile(apk, "w") as z:
                for name, data in {**self.CLEAN, **extra}.items():
                    z.writestr(name, data)
            return load(REPO / "app/check_apk.py").check(apk, private)

    def test_a_clean_apk_passes(self):
        self.assertEqual(self.check(), [])

    def test_each_private_thing_is_found(self):
        import re
        config = json.dumps({"appId": "a", "server": {"url": "x"}}).encode()
        for name, data in {"resources.arsc": b"\x02google_app_id\x00", "classes.dex": b"Lcom/google/firebase/FirebaseApp;",
                           "assets/public/logo.png": b"x", "assets/capacitor.config.json": config,
                           "res/raw/release.jks": b"x", "res/a.xml": "https://core.example.org/".encode("utf-16-le"),
                           "res/b.xml": b"\x01" + "laptop.tail1234.ts.net".encode("utf-16-le"),
                           "res/c.txt": b"/home/someone/project"}.items():
            with self.subTest(name):
                self.assertTrue(self.check(**{name: data}))
        found = self.check([(3, re.compile("secretname", re.I))], **{"res/d.txt": b"SecretName"})
        self.assertEqual(found, ["res/d.txt: private pattern, line 3"])


if __name__ == "__main__":
    unittest.main()
