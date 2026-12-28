"""第一次安裝才會遇到的問題（乾淨安裝檢查抓到的）。整套的檢查在 tests/stranger/。"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from rooms import paths

ROOT = Path(__file__).resolve().parents[1]


class LocalEnv(unittest.TestCase):
    def test_comments_after_values_are_not_part_of_them(self):
        """README 的範例每行後面都有說明；bin/ 用 shell 讀沒事，直接用 Python 讀的（Codex 的 MCP）會把說明當成使用者 id。"""
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {}, clear=True):
            Path(root, "local.env").write_text("ROOMS_USER_ID=alex          # 你在房裡的 id\n# ROOMS_X=1\nROOMS_TZ=Asia/Taipei\n"
                                               "ROOMS_LOCAL_ORIGINS=http://a#b\nROOMS_EMPTY=  # 沒寫\n", encoding="utf-8")
            paths.load_local_env(root)
            self.assertEqual(dict(os.environ), dict(ROOMS_USER_ID="alex", ROOMS_TZ="Asia/Taipei",
                                                    ROOMS_LOCAL_ORIGINS="http://a#b", ROOMS_EMPTY=""))


class HookSetup(unittest.TestCase):
    def test_speaks_the_language_chosen_in_the_step_before(self):
        with tempfile.TemporaryDirectory() as folder:
            repo, home = Path(folder, "repo"), Path(folder, "home")
            (home / ".claude").mkdir(parents=True)
            (home / ".claude/settings.json").write_text("{}")
            repo.mkdir()
            for name in ("rooms", "bin", "adapters"):
                (repo / name).symlink_to(ROOT / name)
            (repo / "contrib").mkdir()
            script = repo / "contrib/add-room-hooks.py"
            script.write_bytes((ROOT / "contrib/add-room-hooks.py").read_bytes())
            # rooms 是連過去的，load_local_env 會找到真的 repo：指到這份假的
            env = {"HOME": str(home), "PATH": os.environ["PATH"], "LANG": "en_US.UTF-8", "ROOMS_WINDOWS_HOME": str(home / "none")}
            run = lambda: subprocess.run([sys.executable, "-c", (
                "import runpy, sys; sys.path.insert(0, sys.argv[1]); from rooms import paths; load = paths.load_local_env\n"
                "paths.load_local_env = lambda: load(sys.argv[1]); runpy.run_path(sys.argv[1] + '/contrib/add-room-hooks.py')"),
                str(repo)], env=env, capture_output=True, text=True, encoding="utf-8")
            (repo / "local.env").write_text("ROOMS_LANG=zh\n")
            done = run()
            self.assertIn("加了 UserPromptSubmit", done.stdout, done.stderr)


class DataFolder(unittest.TestCase):
    def test_the_repo_ships_it(self):
        """沒有這個資料夾，Docker 會用 root 建，核心（uid 1000）寫不進去、一直重啟。"""
        self.assertTrue((ROOT / "data/.gitkeep").is_file())
        rules = (ROOT / ".gitignore").read_text(encoding="utf-8").split()
        self.assertIn("data/*", rules)
        self.assertIn("!data/.gitkeep", rules)


if __name__ == "__main__":
    unittest.main()
