"""輸入外殼：包在 Claude／Codex 視窗外面，平常完全透明；房間從本機入口把字打進去。全部用真的 pty 跑。"""
import fcntl
import glob
import json
import os
import select
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from rooms import dispatch, procs, ptyshell
from rooms.identity import REOPEN_MARK
from rooms.screen import Screen

SHELL = os.path.join(dispatch.ROOT, "rooms", "ptyshell.py")

# 假的 Claude：畫一個跟真的一樣的輸入框，收到什麼記什麼。dialog：跳出權限詢問，沒有輸入框；deaf：收了但不畫出來；slow：慢半秒才畫
FAKE = '''
import json, os, signal, sys, time, tty
mode, record = sys.argv[1], sys.argv[2]
def log(**k):
    with open(record, "a") as fh: fh.write(json.dumps(k) + "\\n")
def put(s): sys.stdout.write(s); sys.stdout.flush()
def bye(n, f): log(signal=n); sys.exit(7)
signal.signal(signal.SIGHUP, bye); signal.signal(signal.SIGWINCH, lambda *_: (log(size=list(os.get_terminal_size(0))), draw()))
text = sys.argv[3] if len(sys.argv) > 3 else ""
def draw():
    line = "\\u2500" * os.get_terminal_size(0).columns
    if mode == "dialog": return put("\\x1b[2J\\x1b[H" + line + "\\r\\n Do you want to proceed?\\r\\n \\u276f 1. Yes\\r\\n   2. No\\x1b[3;2H")
    put("\\x1b[2J\\x1b[H" + line + "\\r\\n\\u276f\\u00a0" + (text or "\\x1b[2mTry \\"fix it\\"\\x1b[0m") + "\\r\\n" + line + "\\x1b[2;%dH" % (3 + len(text)))
tty.setraw(0); draw(); log(ready=os.getpid())
while True:
    data = os.read(0, 65536)
    if not data: break
    log(raw=data.decode())
    if mode == "slow": time.sleep(0.5)
    for ch in data.decode().replace("\\x1b[200~", "").replace("\\x1b[201~", ""):
        if ch == "\\r": log(sent=text); text = ""
        elif ch == "\\x04": sys.exit(5)
        else: text += ch
    if mode != "deaf": draw()
'''


def state(pid):
    return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout


class Window:
    """一個真的 pty 當作使用者的終端機，裡面跑外殼。"""

    def __init__(self, test, *command, rows=24, cols=80):
        self.home = tempfile.mkdtemp(dir="/tmp")          # 路徑短一點：unix socket 的路徑有長度上限
        test.addCleanup(shutil.rmtree, self.home, True)
        self.master, slave = os.openpty()
        self.resize(rows, cols)
        self.before = termios.tcgetattr(slave)
        self.slave = os.dup(slave)
        self.proc = subprocess.Popen([sys.executable, "-P", SHELL, "--", *command], stdin=slave, stdout=slave, stderr=slave,
                                     env=dict(os.environ, HOME=self.home), start_new_session=True,
                                     preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
        os.close(slave)
        self.shown = b""
        self.folder = os.path.join(self.home, ".local/state/agent-rooms/shell")
        test.addCleanup(self.close)

    def resize(self, rows, cols):
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass

    def read(self, seconds=0.05):
        end = time.time() + seconds
        while time.time() < end:
            if select.select([self.master], [], [], 0.02)[0]:
                self.shown += os.read(self.master, 65536)
        return self.shown

    def write(self, data):
        while data:
            data = data[os.write(self.master, data[:1024]):]
            self.read(0.001)

    def until(self, ok, cap=8):
        end = time.time() + cap
        while time.time() < end:
            self.read(0.02)
            got = ok()
            if got:
                return got
        raise AssertionError("等不到")

    def sock(self):
        return self.until(lambda: glob.glob(self.folder + "/*.sock"))[0]

    @property
    def child(self):
        return int(os.path.basename(self.sock())[:-5])

    def ask(self, **request):
        """一邊讀畫面一邊問（沒人讀的話，外殼寫不出去）。"""
        got, pid = [], self.child
        thread = threading.Thread(target=lambda: got.append(ptyshell.ask(pid, request, where=self.folder)))
        thread.start()
        while thread.is_alive():
            self.read(0.02)
        return got[0]


class Base(unittest.TestCase):
    def fake(self, mode="box", *more, **size):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        self.record = Path(folder) / "record.jsonl"
        (Path(folder) / "fake.py").write_text(FAKE)
        window = Window(self, sys.executable, folder + "/fake.py", mode, str(self.record), *more, **size)
        window.until(lambda: self.rows("ready"))
        window.read(0.2)
        return window

    def rows(self, key):
        try:
            return [r[key] for r in map(json.loads, self.record.read_text().splitlines()) if key in r]
        except OSError:
            return []

    def inner(self, window):
        """內層的 pid：外層開的兩個程序裡，不是子程式的那個。"""
        rows = [r.split() for r in subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True).stdout.splitlines()]
        found = [int(pid) for pid, parent in rows if int(parent) == window.proc.pid and int(pid) != self.rows("ready")[0]]
        self.assertEqual(len(found), 1)
        return found[0]

    HELLO = REOPEN_MARK + "私訊附在下面，照平常處理。"


class Transparent(Base):
    def test_output_is_passed_on_byte_for_byte(self):
        data = (bytes(range(256)) * 40 + "中文 🎵 \x1b[31m紅\x1b[0m\x1b]0;標題\x07\x1b[?1049h\x1b[2J\x1b[9;9H\x1b[".encode() + b"\xe4\xb8") * 20
        path = os.path.join(tempfile.mkdtemp(), "out")
        Path(path).write_bytes(data)
        w = Window(self, sys.executable, "-c", "import os,sys,tty; tty.setraw(1); d=open(sys.argv[1],'rb').read()\n"
                                               "while d: d=d[os.write(1,d):]", path)
        w.until(lambda: w.proc.poll() is not None)
        self.assertEqual(w.read(0.2), data)                     # 一個位元組都沒多、沒少、沒改；最後一段也沒掉

    def test_keyboard_is_passed_on_byte_for_byte(self):
        lines = "".join(f"第{i}行 $x `code` 測試\r" for i in range(200))
        keys = (b"\x1b[200~" + lines.encode() + b"\x1b[201~" + "注音輸入法".encode() + b"\x03\x1b\x1a\x1b[A\x1b[13;2u\x7f\x11\x13\x1c")
        path = os.path.join(tempfile.mkdtemp(), "in")
        w = Window(self, sys.executable, "-c", "import os,sys,tty; tty.setraw(0); print('go',flush=True); n=int(sys.argv[2]); d=b''\n"
                                               "while len(d)<n: d+=os.read(0,999)\nopen(sys.argv[1],'wb').write(d)", path, str(len(keys)))
        w.until(lambda: b"go" in w.shown)
        w.write(keys)
        w.until(lambda: w.proc.poll() is not None)
        self.assertEqual(Path(path).read_bytes(), keys)         # Ctrl+C、Ctrl+Z、Ctrl+S 也是送給子程式，外殼不吃

    def test_window_size_exit_code_and_terminal_settings(self):
        w = self.fake(rows=30, cols=100)
        w.resize(20, 61)
        w.until(lambda: [61, 20] in self.rows("size"))
        w.write(b"\x04")
        self.assertEqual(w.proc.wait(5), 5)                     # 子程式的結束碼照傳
        self.assertEqual(termios.tcgetattr(w.slave), w.before)  # 終端機還原
        self.assertEqual(os.listdir(w.folder), [])

    def test_closing_the_window_reaches_the_child(self):
        w = self.fake()
        os.close(w.slave)
        os.close(w.master)
        w.proc.wait(8)
        self.assertEqual(self.rows("signal"), [signal.SIGHUP])  # 跟沒包一樣有機會收尾

    def test_nothing_is_left_behind_when_the_wrapper_is_killed(self):
        w = self.fake()
        child, inner = self.rows("ready")[0], self.inner(w)
        w.proc.kill()                                           # 例如記憶體不夠時被系統砍掉
        w.proc.wait()
        w.until(lambda: self.rows("signal"))
        self.assertEqual(self.rows("signal"), [signal.SIGHUP])
        w.until(lambda: not any(procs.alive(p) and "Z" not in state(p) for p in (child, inner)))

    def test_without_a_terminal_it_just_runs_the_command(self):
        out = subprocess.run([sys.executable, "-P", SHELL, "--", "echo", "好"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual((out.stdout, out.returncode), ("好\n", 0))

    def test_end_of_output_on_macos_reads_as_empty(self):
        pump = ptyshell.Pump.__new__(ptyshell.Pump)
        pump.master, other = os.pipe()                          # Linux 的 pty 是 EIO；macOS 跟這個 pipe 一樣讀到空的
        os.close(other)
        self.assertFalse(pump.from_child())
        os.close(pump.master)


class Crash(Base):
    def test_child_survives_when_the_inner_process_dies(self):
        w = self.fake()
        for _ in range(2):
            os.kill(self.inner(w), signal.SIGKILL)
            time.sleep(0.6)
            w.read(0.3)
        w.write("還能打字\r".encode())
        w.until(lambda: self.rows("sent"))
        self.assertEqual((self.rows("sent"), self.rows("signal")), (["還能打字"], []))      # 同一個子程式，沒收到任何訊號
        time.sleep(ptyshell.QUIET)
        self.assertTrue(w.ask(op="send", text=self.HELLO)["ok"])                            # 入口也回來了


class Entrance(Base):
    def test_only_this_user_can_open_it(self):
        w = self.fake()
        self.assertEqual(stat.S_IMODE(os.stat(w.sock()).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(w.folder).st_mode), 0o700)
        self.assertEqual(w.child, self.rows("ready")[0])        # 用子程式的 pid 找，不用對話 id

    def test_clears_what_a_crash_left_behind(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            for name in ("999999999.sock", f"{os.getpid()}.sock", "別的檔"):
                Path(folder, name).touch()
            pump = ptyshell.Pump.__new__(ptyshell.Pump)
            pump.child, pump.path = 999999998, folder + "/999999998.sock"
            pump.listen()
            pump.listener.close()
            self.assertEqual(sorted(os.listdir(folder)), sorted([f"{os.getpid()}.sock", "999999998.sock", "別的檔"]))   # 還活著的不動

    def test_types_the_line_then_presses_enter_once(self):
        w = self.fake()
        self.assertEqual(w.ask(op="state")["why"], "")
        got = w.ask(op="send", text=self.HELLO)
        self.assertTrue(got["ok"], got)
        self.assertLess(got["took"], 2)
        self.assertEqual(self.rows("sent"), [self.HELLO])
        self.assertEqual(self.rows("raw"), [f"\x1b[200~{self.HELLO}\x1b[201~", "\r"])       # 看到字進了輸入框才按 Enter

    def refused(self, window, why, text=None):
        before = self.rows("raw")
        got = window.ask(op="send", text=text or self.HELLO)
        self.assertEqual((got["ok"], got["why"], got["sent"]), (False, why, False))
        self.assertEqual(self.rows("raw"), before)              # 一個字都沒進去

    def test_never_into_a_half_typed_line(self):
        self.refused(self.fake("box", "打到一半"), "draft")      # 不是從鍵盤打的也看得到（按 Esc 放回來的那句）

    def test_never_while_he_is_typing(self):
        w = self.fake("deaf")
        for _ in range(5):
            began = time.monotonic()
            count = len(self.rows("raw")) + 1
            w.write(b"a")
            w.until(lambda: len(self.rows("raw")) >= count)
            before = self.rows("raw")
            got = w.ask(op="send", text=self.HELLO)             # 剛按鍵，畫面還沒跟上
            if (got["ok"], got["why"], got["sent"]) == (False, "typing", False):
                break
            # 沒擋下來只有一種說得過去：電腦太忙，從按鍵到回答真的過了 QUIET。那就不是「剛按鍵」，換一個視窗重來
            self.assertGreaterEqual(time.monotonic() - began, ptyshell.QUIET, got)
            w = self.fake("deaf")
        else:
            self.fail(f"連續五次剛按鍵都沒被擋下：{got}")
        self.assertEqual(self.rows("raw"), before)              # 一個字都沒進去
        w.until(lambda: w.ask(op="state")["quiet"] >= ptyshell.QUIET)
        replies = "\x1b[I\x1b[<0;3;4M\x1b[?62;4c"               # 終端機自己回的，不算他按鍵
        w.write(replies.encode())
        w.until(lambda: "".join(self.rows("raw")).endswith(replies))
        got = w.ask(op="state")
        self.assertEqual(got["why"], "")
        self.assertGreaterEqual(got["quiet"], ptyshell.QUIET)   # 算成按鍵的話會從零重算

    def test_never_into_a_permission_prompt(self):
        self.refused(self.fake("dialog"), "no_box")             # 那時按 Enter 等於替他按同意

    def test_only_one_short_marked_line(self):
        w = self.fake()
        self.refused(w, "unmarked", "刪掉它")                    # 沒標記的會被當成使用者的原話
        self.refused(w, "too_long", self.HELLO + "\n第二行")
        self.refused(w, "too_long", self.HELLO + "\x1b[201~\r")
        self.refused(w, "too_long", self.HELLO + "長" * 300)

    def test_no_enter_when_the_text_never_shows_up(self):
        w = self.fake("deaf")
        got = w.ask(op="send", text=self.HELLO)
        self.assertEqual((got["ok"], got["why"], got["sent"]), (False, "no_echo", True))
        self.assertEqual(self.rows("sent"), [])

    def test_keys_pressed_meanwhile_come_after(self):
        w = self.fake("slow")
        got = []
        pid = w.child
        thread = threading.Thread(target=lambda: got.append(ptyshell.ask(pid, {"op": "send", "text": self.HELLO}, where=w.folder)))
        thread.start()
        w.until(lambda: self.rows("raw"))
        w.write("我自己的".encode())
        while thread.is_alive():
            w.read(0.02)
        self.assertTrue(got[0]["ok"])
        w.until(lambda: "我自己的" in "".join(self.rows("raw")))
        w.write(b"\r")
        w.until(lambda: len(self.rows("sent")) == 2)
        self.assertEqual(self.rows("sent"), [self.HELLO, "我自己的"])                        # 沒有混在一起，也沒有掉


class PromptBox(unittest.TestCase):
    """從終端機輸出認輸入框。"""
    LINE = "─" * 40

    def see(self, *parts, rows=12, cols=40):
        s = Screen(rows, cols)
        for p in parts:
            for i in range(0, len(p.encode()), 7):              # 切在中文字和控制碼中間也要對
                s.feed(p.encode()[i:i + 7])
        return s.prompt()

    def box(self, inside, x=3):
        return f"● 上一段回答\r\n{self.LINE}\r\n{inside}\r\n{self.LINE}\r\n  ? for shortcuts\x1b[2A\x1b[{x}G"

    def test_states(self):
        self.assertEqual(self.see(self.box("❯\u00a0")), ("empty", ""))
        self.assertEqual(self.see(self.box('\x1b[39m❯\u00a0\x1b[2mTry "fix"\x1b[0m')), ("empty", ""))
        self.assertEqual(self.see(self.box("❯\u00a0打到一半 \x1b[38;5;2m綠\x1b[0m")), ("draft", "打到一半 綠"))   # 38;5;2 是顏色，不是暗色
        self.assertEqual(self.see(self.box("!\u00a0")), ("draft", ""))                        # shell 模式：空的也不能送
        self.assertEqual(self.see(self.box(" ❯ 1. Yes"))[0], "none")
        self.assertEqual(self.see(self.box("❯ 1. Yes"))[0], "none")                           # 選單用普通空白
        self.assertEqual(self.see(self.box("❯\u00a0") + "\x1b[4B")[0], "none")                # 游標不在框裡：是舊的框
        self.assertEqual(self.see("")[0], "none")

    def test_follows_partial_redraws(self):
        typed = self.box("❯\u00a0") + "字\x1b[2D\x1b[2P"
        self.assertEqual(self.see(typed)[0], "empty")
        self.assertEqual(self.see(self.box("❯\u00a0第一行"), "\x1b[1B\x1b[L\r  第二行"), ("draft", "第一行\n  第二行"))
        self.assertEqual(self.see(self.box("❯\u00a0字"), "\x1b[?1049h\x1b[H選單", "\x1b[?1049l"), ("draft", "字"))
        self.assertEqual(self.see(self.box("❯\u00a0"), "\x1b[12;1H\n\n\n\n\n\n\n\n\n\n\n\n")[0], "none")     # 捲出畫面了


class OpenWith(unittest.TestCase):
    """房間開的視窗預設就包外殼。"""

    def script(self, **env):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        with mock.patch.dict(os.environ, {"HOME": folder, **env}), mock.patch.object(dispatch, "launch_window", return_value=None) as launch, \
                mock.patch.object(dispatch.worktree, "ready"), mock.patch.object(dispatch, "claude_transcript_path", return_value=None), \
                mock.patch.object(dispatch, "remember_claude_home"), mock.patch.object(dispatch, "CLAUDE_BIN", "/x/claude"), \
                mock.patch.object(dispatch.paths, "codex_bin", return_value="/x/codex"):
            dispatch.open_claude("s-1", "名字", "/tmp", "auto", prompt=None)
            claude = Path(launch.call_args[0][0]).read_text()
            dispatch.open_codex("t-1", "名字", "/h", "/tmp")
            return claude, Path(launch.call_args[0][0]).read_text()

    def test_claude_and_codex_windows_are_wrapped(self):
        claude, codex = self.script(ROOMS_PTY_SHELL="")
        self.assertIn(f"{shlex.quote(SHELL)} -- /x/claude --resume s-1 --permission-mode auto\n", claude)
        self.assertIn(f"{shlex.quote(SHELL)} -- /x/codex resume t-1\n", codex)
        for text in (claude, codex):
            self.assertEqual(subprocess.run(["bash", "-n"], input=text, text=True).returncode, 0)
        for text in self.script(ROOMS_PTY_SHELL="off"):
            self.assertNotIn("ptyshell", text)

    def test_window_still_opens_when_the_shell_is_gone(self):
        with mock.patch.object(dispatch, "ROOT", "/搬走了"), mock.patch.dict(os.environ, {"ROOMS_PTY_SHELL": ""}):
            text = dispatch.window_exec(["echo", "沒包 也開"])
        self.assertIn("ptyshell", text)
        self.assertEqual(subprocess.run(["bash", "-c", text], capture_output=True, text=True).stdout, "沒包 也開\n")


if __name__ == "__main__":
    unittest.main()
