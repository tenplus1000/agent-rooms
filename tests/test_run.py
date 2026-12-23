"""tests/run.py：自己找 node、跳過的測試逐條寫出來。"""
import os, subprocess, sys, tempfile, textwrap, unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run  # noqa: E402


class NodeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name

    def node(self, *parts):
        folder = os.path.join(self.home, *parts)
        os.makedirs(folder)
        with open(os.path.join(folder, "node"), "w") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(fh.name, 0o755)
        return folder

    def test_node_already_on_the_path_is_left_alone(self):
        self.node(".nvm", "versions", "node", "v24.1.0", "bin")
        self.assertEqual(run.node_path({"HOME": self.home, "PATH": self.node("bin")}, ()), "")

    def test_newest_nvm_version_is_found(self):
        for version in ("v9.11.2", "v18.20.8"):
            self.node(".nvm", "versions", "node", version, "bin")
        newest = self.node(".nvm", "versions", "node", "v24.22.1", "bin")
        self.assertEqual(run.node_path({"HOME": self.home, "PATH": ""}, ()), newest)

    def test_nvm_dir_wins_over_home(self):
        self.node(".nvm", "versions", "node", "v24.22.1", "bin")
        other = self.node("elsewhere", "versions", "node", "v20.0.0", "bin")
        self.assertEqual(run.node_path({"HOME": self.home, "NVM_DIR": os.path.join(self.home, "elsewhere"), "PATH": ""}, ()), other)

    def test_mac_places_are_tried_last(self):
        brew = self.node("homebrew")
        self.assertEqual(run.node_path({"HOME": self.home, "PATH": ""}, (os.path.join(self.home, "none"), brew)), brew)

    def test_nothing_found(self):
        self.assertIsNone(run.node_path({"HOME": self.home, "PATH": ""}, ()))


class SkipTest(unittest.TestCase):
    def test_skipped_tests_are_named_with_the_reason(self):
        with tempfile.TemporaryDirectory() as folder:
            with open(os.path.join(folder, "sample_skip.py"), "w", encoding="utf-8") as fh:
                fh.write(textwrap.dedent('''
                    import unittest
                    class A(unittest.TestCase):
                        def test_runs(self): pass
                        @unittest.skip("少了工具")
                        def test_left_out(self):
                            """有說明的測試也要寫名字"""
                '''))
            done = subprocess.run([sys.executable, "-c", run.ONE, "sample_skip"], capture_output=True, text=True, encoding="utf-8",
                                  env=dict(os.environ, PYTHONPATH=folder, PYTHONIOENCODING="utf-8"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(run.skips(done.stderr), [("sample_skip.A.test_left_out", "少了工具")])

    def test_last_line(self):
        self.assertEqual(run.summary(3, [], [], 2), "跑了 3 個測試，2 秒；全部通過")
        self.assertEqual(run.summary(3, [("test_a.A.test_b", "少了工具")], [], 2),
                         "跑了 3 個測試，2 秒；其餘全部通過；跳過 1 條：test_a.A.test_b（少了工具）")
        self.assertIn("沒過：test_c；跳過 1 條", run.summary(3, [("test_a.A.test_b", "少了工具")], ["test_c"], 2))


if __name__ == "__main__":
    unittest.main()
