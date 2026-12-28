"""換埠：local.env 寫了別的埠，頁面、小幫手、命令列和接線程式都要跟著走，不能有一個還去找預設的埠。"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from rooms import isolate

ENV = {"ROOMS_PORT": "8875", "ROOMS_LOCAL_PORT": "8877", "ROOMS_URL": "http://127.0.0.1:8875", "ROOMS_LANG": "zh"}
SHOW = """
import json
from rooms import core, local, server
page = server.web_index("zh")
print(json.dumps([local.PORT, sorted(local.ORIGINS), core.HELPER_PORT, page.count(b"127.0.0.1:8877"), page.count(b"127.0.0.1:8777")]))
"""


def run(code, **env):
    clean = {k: v for k, v in os.environ.items() if not k.startswith("ROOMS_")}
    out = subprocess.run([sys.executable, "-c", code], cwd=isolate.ROOT, env={**clean, **env}, capture_output=True, text=True, check=True)
    return out.stdout


class Ports(unittest.TestCase):
    def test_everything_follows_the_configured_ports(self):
        port, origins, helper, new, old = json.loads(run(SHOW, **ENV))
        self.assertEqual((port, helper, old), (8877, 8877, 0))
        self.assertGreater(new, 0)
        self.assertEqual(origins, ["http://127.0.0.1:8875", "http://localhost:8875"])

    def test_defaults_stay_the_same(self):
        for env in ({}, {"ROOMS_LOCAL_PORT": "0"}):              # 0 是不開小幫手，頁面照舊去問預設的埠
            port, origins, helper, new, old = json.loads(run(SHOW, **env))
            self.assertEqual((helper, new, origins), (8777, 0, ["http://127.0.0.1:8775", "http://localhost:8775"]))
            self.assertGreater(old, 0)

    def test_the_command_line_asks_the_helper_on_its_port(self):
        code = ("from unittest import mock\nfrom rooms import cli\n"
                "with mock.patch('urllib.request.urlopen') as go:\n    go.return_value.__enter__.return_value.read.return_value = b'{}'\n"
                "    cli.accounts_now()\nreq = go.call_args.args[0]\nprint(req.full_url, req.get_header('Origin'))")
        self.assertEqual(run(code, **ENV).split(), ["http://127.0.0.1:8877/local/accounts", "http://127.0.0.1:8875"])

    def test_codex_is_pointed_at_the_configured_core(self):
        with tempfile.TemporaryDirectory() as home:
            Path(home, ".codex").mkdir()
            Path(home, ".codex", "config.toml").write_text("")
            run("import runpy; runpy.run_path('contrib/add-room-hooks.py')", **ENV, HOME=home, ROOMS_WINDOWS_HOME=home + "/none")
            self.assertIn('ROOMS_URL = "http://127.0.0.1:8875"', Path(home, ".codex", "config.toml").read_text())


if __name__ == "__main__":
    unittest.main()
