"""ui_check.py／ui_check_en.py 中途斷掉不能看起來像通過。

跑的是真的腳本，只把瀏覽器、核心和小幫手換成假的（不需要 Chrome）：第一項檢查印出來之後，
下一次跟瀏覽器要東西就丟指定的例外。
"""
import os, re, socket, subprocess, sys, unittest

HERE = os.path.dirname(os.path.abspath(__file__))

RUNNER = r"""
import builtins, io, json, runpy, socket, subprocess, sys, time, urllib.request
script, kind = sys.argv[1], sys.argv[2]
sys.path[:0] = [sys.argv[3] + "/tests", sys.argv[3], sys.argv[3] + "/adapters/codex_cli"]
import cli_bridge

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
        return {"id": self.last["id"], "result": {"data": "", "result": {"value": "開房間"}}}
cli_bridge.WS = FakeWS

class Nothing:
    def __getattr__(self, name):
        return lambda *a, **k: None

def urlopen(req, *a, **k):
    url = getattr(req, "full_url", req)
    if url.endswith("/json"):
        return io.BytesIO(json.dumps([{"type": "page", "webSocketDebuggerUrl": "ws://127.0.0.1:1/x"}]).encode())
    return io.BytesIO(json.dumps({"result": {"room_id": "R1", "id": "P1", "rooms": [], "agents": [], "globals": {}}}).encode())

subprocess.Popen = lambda *a, **k: Nothing()
socket.create_connection = lambda *a, **k: Nothing()
urllib.request.urlopen = urlopen
time.sleep = lambda s: None
runpy.run_path(script, run_name="__main__")
"""


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class InterruptedRun(unittest.TestCase):
    def run_broken(self, script, kind):
        env = dict(os.environ, CHROME="fake-chrome", UI_CHECK_PORT=str(free_port()), PYTHONIOENCODING="utf-8")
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


if __name__ == "__main__":
    unittest.main()
