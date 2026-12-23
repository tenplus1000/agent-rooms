"""ui_check.py／ui_check_en.py 怎麼結束都不能留下 Chrome 和測試核心；埠有人佔就停下並說是誰。

跑的是真的腳本和真的核心，只有 Chrome 換成一支只會睡覺的假程式（腳本連不到它，會自己出錯）。
"""
import os, shutil, signal, socket, subprocess, sys, tempfile, time, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ui_tally  # noqa: E402

SCRIPTS = ("ui_check.py", "ui_check_en.py")
# 假 Chrome：像真的一樣再開一個子程式，兩個 pid 都記下來
FAKE_CHROME = """#!%s
import os, subprocess, sys, time
kid = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
with open(os.environ["FAKE_PIDS"] + ".tmp", "w") as fh:
    fh.write(f"{os.getpid()} {kid.pid}")
os.replace(fh.name, os.environ["FAKE_PIDS"])
time.sleep(120)
""" % sys.executable


def free_base():
    """連著三個埠加除錯埠都空著的一組。"""
    for base in range(23000 + os.getpid() % 500 * 10, 50000, 10):
        try:
            for port in (base, base + 1, base + 2, 9333 + base - 8795):
                with socket.socket() as s:
                    s.bind(("127.0.0.1", port))
            return base
        except OSError:
            pass
    raise RuntimeError("找不到空的埠")


def listening(port):
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"      # 收掉了、只等人收屍的不算活著
    except FileNotFoundError:
        if os.path.isdir("/proc/self"):
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def eventually(test, cap=15):
    end = time.monotonic() + cap
    while not test():
        if time.monotonic() > end:
            return False
        time.sleep(0.1)
    return True


@unittest.skipUnless(os.name == "posix", "ui_check 只在 Linux、WSL、macOS 跑")
class Cleanup(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="rooms-cleanup-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.chrome = os.path.join(self.dir, "chrome")
        with open(self.chrome, "w") as fh:
            fh.write(FAKE_CHROME)
        os.chmod(self.chrome, 0o755)

    def env(self, port):
        return dict(os.environ, CHROME=self.chrome, UI_CHECK_PORT=str(port), PYTHONIOENCODING="utf-8",
                    FAKE_PIDS=os.path.join(self.dir, f"pids-{port}"), TMPDIR=self.dir)

    def sweep(self, env):
        """沒收乾淨時（測試失敗）自己收：Linux 上照環境變數找這一輪開的所有行程。"""
        mark = f"FAKE_PIDS={env['FAKE_PIDS']}\0".encode()
        for pid in filter(str.isdigit, os.listdir("/proc") if os.path.isdir("/proc") else []):
            try:
                with open(f"/proc/{pid}/environ", "rb") as fh:
                    if mark in fh.read():
                        os.kill(int(pid), signal.SIGKILL)
            except OSError:
                pass

    def test_nothing_left_behind(self):
        for script in SCRIPTS:
            for how in ("error", "SIGTERM", "SIGINT", "SIGKILL"):
                with self.subTest(script=script, how=how):
                    port = free_base()
                    env = self.env(port)
                    run = subprocess.Popen([sys.executable, os.path.join(HERE, script)], env=env,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    try:
                        self.assertTrue(eventually(lambda: os.path.exists(env["FAKE_PIDS"]) and listening(port)), "核心和 Chrome 沒開起來")
                        with open(env["FAKE_PIDS"]) as fh:
                            pids = [int(p) for p in fh.read().split()]
                        if how != "error":
                            run.send_signal(getattr(signal, how))
                        self.assertNotEqual(run.wait(timeout=60), 0)
                        self.assertTrue(eventually(lambda: not any(map(alive, pids))), "Chrome 還活著")
                        self.assertTrue(eventually(lambda: not listening(port)), "測試核心還在聽")
                    finally:
                        run.kill()
                        run.wait()
                        self.sweep(env)

    def test_normal_end(self):
        for code in ("tally.add('一項', True); sys.exit(tally.finish())", "sys.exit(0)"):
            with self.subTest(code=code):
                env = self.env(free_base())
                script = (f"import sys; sys.path.insert(0, {HERE!r}); from ui_tally import Tally\n"
                          "import os, time; tally = Tally(1)\n"
                          f"tally.spawn([{self.chrome!r}])\n"
                          "while not os.path.exists(os.environ['FAKE_PIDS']): time.sleep(0.05)\n" + code)
                try:
                    subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, timeout=60)
                    with open(env["FAKE_PIDS"]) as fh:
                        pids = [int(p) for p in fh.read().split()]
                    self.assertTrue(eventually(lambda: not any(map(alive, pids))), "Chrome 還活著")
                finally:
                    self.sweep(env)

    def test_taken_port_stops_and_names_the_owner(self):
        for script in SCRIPTS:
            for which in ("core", "debug"):
                with self.subTest(script=script, which=which):
                    port = free_base()
                    env = self.env(port)
                    with socket.socket() as holder:
                        holder.bind(("127.0.0.1", port if which == "core" else 9333 + port - 8795))
                        holder.listen(8)
                        try:
                            got = subprocess.run([sys.executable, os.path.join(HERE, script)], env=env,
                                                 capture_output=True, encoding="utf-8", timeout=60)
                        finally:
                            self.sweep(env)
                    out = got.stdout + got.stderr
                    self.assertNotEqual(got.returncode, 0, out)
                    self.assertRegex(out, rf"已經被佔用，pid：{os.getpid()}\b")
                    self.assertFalse(os.path.exists(env["FAKE_PIDS"]), "佔埠時不該開任何東西")


class PortOwner(unittest.TestCase):
    """找佔埠的人：Linux／WSL 讀 /proc，macOS 問 lsof。"""

    def holder(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen()
        self.addCleanup(s.close)
        return s.getsockname()[1]

    @unittest.skipUnless(os.path.exists("/proc/net/tcp"), "沒有 /proc 的系統")
    def test_linux_and_wsl(self):
        self.assertEqual(ui_tally._pids_proc(self.holder()), [os.getpid()])

    @unittest.skipUnless(sys.platform == "darwin", "macOS 實機的 lsof")
    def test_macos(self):
        self.assertIn(os.getpid(), ui_tally.port_pids(self.holder()))

    def test_macos_reads_lsof(self):
        answer = subprocess.CompletedProcess([], 0, stdout="41\n7\n41\n")
        with mock.patch.object(ui_tally.os.path, "exists", return_value=False), \
                mock.patch.object(ui_tally.subprocess, "run", return_value=answer) as run:
            self.assertEqual(ui_tally.port_pids(1234), [7, 41])
        self.assertIn("-iTCP:1234", run.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
