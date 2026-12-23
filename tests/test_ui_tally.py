"""ui_check.py／ui_check_en.py 中途斷掉不能看起來像通過。

跑的是真的腳本，只把瀏覽器、核心和小幫手換成假的（不需要 Chrome）：第一項檢查印出來之後，
下一次跟瀏覽器要東西就丟指定的例外。
"""
import contextlib, os, re, socket, subprocess, sys, tempfile, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from ui_tally import free_base  # noqa: E402

RUNNER = r"""
import builtins, io, json, runpy, socket, subprocess, sys, time, urllib.request
script, kind = sys.argv[1], sys.argv[2]
sys.path[:0] = [sys.argv[3] + "/tests", sys.argv[3], sys.argv[3] + "/adapters/codex_cli"]
import cli_bridge, ui_tally

# 沒有任何真的服務，假瀏覽器也不該去連別人的埠；實際佔埠另由 test_ui_cleanup 測。
ui_tally.Tally.require_free = lambda *a: None

printed = []
real_print = builtins.print
def spy(*a, **k):
    if a and a[0] in ("✓", "✗"):
        printed.append(1)
    real_print(*a, **k)
builtins.print = spy

class FakeWS:
    def _read(self):
        self.buf = b"\r\n\r\n"
    def send(self, msg):
        self.last = msg
    def recv(self):
        if printed:
            if kind == "exit":
                sys.exit(0)
            raise {"error": RuntimeError, "timeout": TimeoutError, "disconnect": EOFError}[kind]("模擬中斷")
        return {"id": self.last["id"], "result": {"data": "", "targetId": "t", "result": {"value": "開房間"}}}
cli_bridge.WS = FakeWS

class Nothing:
    def __getattr__(self, name):
        return lambda *a, **k: None

def urlopen(req, *a, **k):
    url = getattr(req, "full_url", req)
    if url.endswith("/json"):
        return io.BytesIO(json.dumps([{"id": "t", "type": "page", "webSocketDebuggerUrl": "ws://127.0.0.1:1/x"}]).encode())
    return io.BytesIO(json.dumps({"result": {"room_id": "R1", "id": "P1", "rooms": [], "agents": [], "globals": {}}}).encode())

subprocess.Popen = lambda *a, **k: Nothing()
socket.create_connection = lambda *a, **k: Nothing()
urllib.request.urlopen = urlopen
time.sleep = lambda s: None
sys.argv = [script, "-j", "1"]                # 分組跑的在下面 Sections 測
runpy.run_path(script, run_name="__main__")
"""


class InterruptedRun(unittest.TestCase):
    def run_broken(self, script, kind):
        env = dict(os.environ, UI_CHECK_LOCK="", CHROME="fake-chrome", UI_CHECK_PORT=str(free_base()), PYTHONIOENCODING="utf-8")
        got = subprocess.run([sys.executable, "-c", RUNNER, os.path.join(HERE, script), kind, os.path.dirname(HERE)],
                             env=env, capture_output=True, encoding="utf-8", timeout=120)
        out = got.stdout + got.stderr
        self.assertRegex(out, "(?m)^[✓✗] ", "要先跑到至少一項檢查才算中途斷掉\n" + out)
        self.assertNotEqual(got.returncode, 0, out)
        self.assertNotRegex(out, r"\d+\s*[／/]\s*\d+ 通過", out)
        self.assertRegex(out, r"沒跑完：跑了 \d+ 項，預計 \d+ 項", out)
        return out

    def test_interrupted(self):
        for script in ("ui_check.py", "ui_check_en.py"):
            for kind, name in (("error", "RuntimeError"), ("timeout", "TimeoutError"), ("disconnect", "EOFError"), ("exit", "")):
                with self.subTest(script=script, kind=kind):
                    self.assertIn(name, self.run_broken(script, kind))


# 真的 ui_check，只把段落換成假的、不開 Chrome 和核心；分組跑時每一組也是這支
SECTIONS = r"""
import os, signal, sys, time
sys.path.insert(0, %r)
import ui_check as u
u.__file__ = os.path.abspath(__file__)
u.start_core = u.start_chrome = u.fresh = lambda *a: None
u.tally.require_free = lambda *a: None
u.SECTIONS.clear(); u.SLOW.clear()
how = os.environ["HOW"]

@u.section("甲", 2)
def _():
    u.check("甲一", True); u.check("甲二", how != "fail")

@u.section("乙", 2)
def _():
    u.check("乙一", True)
    if how == "raise": raise KeyError("壞了")
    if how == "missing": return
    if how == "killed" and "--share" in sys.argv: os.kill(os.getpid(), signal.SIGKILL)
    if how == "exit": sys.exit(0)
    u.check("乙二", True)

@u.section("丙", 1)
def _():
    u.check("丙一", True)
    if how == "extra": u.check("丙二", True)

sys.exit(u.main())
""" % HERE


class Sections(unittest.TestCase):
    """分段、分組跑：每一種沒跑好都要說出來、結束碼不是 0；全過才是 0。"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.script = os.path.join(self.folder, "fake_ui.py")
        with open(self.script, "w", encoding="utf-8") as fh:
            fh.write(SECTIONS)

    def run_it(self, how, *more, env=None):
        env = {**os.environ, "UI_CHECK_LOCK": "", **(env or {})}
        got = subprocess.run([sys.executable, self.script, *more], capture_output=True, encoding="utf-8", timeout=60,
                             env=dict(env, HOW=how, PYTHONIOENCODING="utf-8", TMPDIR=self.folder))
        return got.returncode, got.stdout + got.stderr

    def test_every_way_to_go_wrong(self):
        for jobs in ("1", "2"):
            for how, code, words in (("ok", 0, ["5／5 通過"]),
                                     ("fail", 1, ["4／5 通過；沒過：甲二"]),
                                     ("raise", 1, ["沒跑完：跑了 4 項，預計 5 項", "「乙」中途出錯", "KeyError", "✓ 丙一"]),
                                     ("missing", 1, ["沒跑完", "「乙」跑了 1 項，預計 2 項"]),
                                     ("extra", 1, ["沒跑完", "「丙」跑了 2 項，預計 1 項"]),
                                     ("exit", 1, ["沒跑完"]),
                                     *([("killed", 1, ["沒跑完", "沒跑到：乙"])] if jobs == "2" else [])):
                with self.subTest(how=how, jobs=jobs):
                    got, out = self.run_it(how, "-j", jobs)
                    self.assertEqual(got, code, out)
                    for word in words:
                        self.assertIn(word, out)
                    self.assertEqual(" 通過" in out, how in ("ok", "fail"), out)

    def test_only(self):
        self.assertIn("3／3 通過", self.run_it("ok", "--only", "甲,丙")[1])
        code, out = self.run_it("ok", "--only", "甲,丁")
        self.assertNotEqual(code, 0)
        self.assertIn("沒有這個段：丁", out)

    def test_one_at_a_time(self):
        """有人拿著鎖就等，放開才跑；外面已經用 flock 包著的直接跑，不會等自己。"""
        import fcntl
        lock = os.path.join(self.folder, "lock")
        with open(lock, "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            waiting = subprocess.Popen([sys.executable, self.script, "-j", "1"], stdout=subprocess.PIPE, encoding="utf-8",
                                       env=dict(os.environ, HOW="ok", UI_CHECK_LOCK=lock, PYTHONIOENCODING="utf-8", TMPDIR=self.folder))
            self.addCleanup(waiting.kill)
            self.assertIn("排隊中", waiting.stdout.readline())
            self.assertIsNone(waiting.poll())
            again = subprocess.run([sys.executable, self.script, "-j", "2"], pass_fds=[held.fileno()], capture_output=True, encoding="utf-8", timeout=60,
                                   env=dict(os.environ, HOW="ok", UI_CHECK_LOCK=lock, PYTHONIOENCODING="utf-8", TMPDIR=self.folder))
            self.assertIn("5／5 通過", again.stdout + again.stderr)
        out, _ = waiting.communicate(timeout=60)
        self.assertIn("5／5 通過", out)

    def test_one_failed_check_is_not_a_success(self):
        """英文版不分段，結尾一樣是 tally.finish()。"""
        got = subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {HERE!r}); from ui_tally import Tally\n"
                              "t = Tally(2); t.add('好', True); t.add('壞', False); sys.exit(t.finish())"],
                             capture_output=True, encoding="utf-8", env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        self.assertEqual((got.returncode, got.stdout.strip()), (1, "1／2 通過；沒過：壞"))

    def test_free_base_needs_all_four_ports(self):
        first = free_base(groups=2)  # 下面模擬別人搶先佔用第二組的埠
        for offset in (0, 1, 2, 9333 - 8795):
            with self.subTest(offset=offset), mock.patch.object(socket, "socket") as sock:
                def bind(address):
                    if address[1] == first + 10 + offset:
                        raise OSError("第二組被佔")
                sock.return_value.__enter__.return_value.bind.side_effect = bind
                self.assertEqual(free_base(first, groups=2), first + 20)

    def test_parallel_runs_do_not_pick_the_same_ports(self):
        with contextlib.ExitStack() as guards:
            first = free_base(groups=2, reserve=guards)
            self.assertGreaterEqual(free_base(first), first + 20)


if __name__ == "__main__":
    unittest.main()
