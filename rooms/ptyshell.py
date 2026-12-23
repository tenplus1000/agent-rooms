"""輸入外殼：包在 Claude／Codex 視窗外面，平常完全透明，另外開一個本機入口讓房間能替使用者把字打進去。

    python3 -P rooms/ptyshell.py -- claude --resume …

- 子程式跑在一個新的 pty 裡。它的輸出一個位元組都不改就寫到真的終端機，鍵盤輸入也原樣轉給它；視窗大小跟著改。
  不重畫、不切替代螢幕，所以捲動、選取、複製跟沒包一樣（tmux 會接管畫面，所以不用它）。
- 入口是 unix socket：<狀態資料夾>/shell/<子程式的 pid>.sock，資料夾 0700、socket 0600。一次一行 JSON：
    {"op": "state"}                → {"ok": true, "why": 現在為什麼不能送（空字串＝可以）, "box": "empty｜draft｜none", …}
    {"op": "send", "text": "一行"} → {"ok": true, "took": 秒} 或 {"ok": false, "why": 代號, "sent": 字有沒有已經打進去}
  用 pid 不用對話 id：同一個視窗 /clear、/resume 之後會換對話，照 id 找會打進別的對話（見 dispatch.shell_pid）。
- 送字之前先看畫面（rooms/screen.py）：輸入框空著、他一陣子沒按鍵才貼；看到字真的進了輸入框才按 Enter。
  權限詢問、選單開著的時候沒有輸入框，一律不送：那時按 Enter 等於替他按同意。

兩個程序：外層只顧生死（開子程式、等它結束、還原終端機），內層做轉送和入口。內層掛了由外層重開一個，
pty 還在外層手上，子程式不會知道。Windows 原生的 Claude 不包：Windows 沒有 pty，要另外用 ConPTY 寫一套，
而房間本來就只在 WSL、macOS、Linux 開視窗。
"""
import errno
import fcntl
import json
import os
import re
import select
import signal
import socket
import struct
import sys
import termios
import time
import tty

if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from rooms import procs
from rooms.identity import REOPEN_MARKS
from rooms.screen import Screen

CHUNK = 65536
HIGH = 1 << 20             # 對方來不及收時最多先存這麼多，再多就先不讀（跟直接接著一樣會等）
REQUEST_MAX = 8192
TEXT_MAX = 200             # 只送一行短的。長的、好幾行的，Claude Code 會收成 [Pasted text] 並標成「別處貼來的」：
                           # 它不照著做，開頭的標記也被擠到後面，會被當成使用者的原話
QUIET = 1.5                # 他最後一次按鍵過這麼久才送（秒）
SETTLE = 0.03              # 輸出停這麼久才看畫面：不在畫到一半時判斷
SETTLE_MAX = 0.5
ECHO_WAIT = 3.0            # 貼進去後等它出現在輸入框
SUBMIT_AGAIN = 1.0         # 按了 Enter 還在輸入框裡：再按一次
SUBMIT_WAIT = 4.0
PASTE_ON, PASTE_OFF = b"\x1b[200~", b"\x1b[201~"
# 終端機自己回的（焦點、滑鼠、查詢的答案），不是他按的鍵
REPLY = re.compile(rb"\x1b\[[IO]|\x1b\[<[\d;]*[Mm]|\x1b\[M[\s\S]{3}|\x1b\[[?>=][\d;:]*\$?[a-zA-Z]|\x1b\[\d+;\d+R|\x1b\[[\d;]*t"
                   rb"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[P_][^\x1b]*\x1b\\")
CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")     # 夾一個「貼上結束」就能變成按鍵，換行會變成送出


def folder():
    return os.path.expanduser("~/.local/state/agent-rooms/shell")


def sock_path(pid, where=None):
    return os.path.join(where or folder(), f"{int(pid)}.sock")


def ask(pid, request, timeout=12, where=None):
    """問 pid 那個視窗的外殼一句話，回它的答案；那個視窗沒包外殼、或外殼沒回應，回 None。"""
    path = sock_path(pid, where)
    if not os.path.exists(path):
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(timeout)
            conn.connect(path)
            conn.sendall(json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n")
            got = b""
            while not got.endswith(b"\n"):
                part = conn.recv(CHUNK)
                if not part:
                    break
                got += part
        return json.loads(got) if got else None
    except (OSError, ValueError):
        return None


def squash(text):
    return "".join(text.split())


def copy_size(source, target):
    try:
        size = fcntl.ioctl(source, termios.TIOCGWINSZ, b"\0" * 8)
        fcntl.ioctl(target, termios.TIOCSWINSZ, size)
        rows, cols = struct.unpack("HHHH", size)[:2]
        return rows or 24, cols or 80
    except OSError:
        return 24, 80


class Pump:
    """內層：真的終端機 ↔ pty，加上給房間用的入口。"""

    def __init__(self, master, child, path, outer):
        self.master, self.child, self.path = master, child, path
        self.outer = outer                     # 外層握著另一頭：讀到底＝外層不在了
        self.to_child, self.to_term = bytearray(), bytearray()
        self.keyboard = True                   # 終端機還在
        self.closing = False                   # 子程式結束了：把剩的輸出送完就走
        self.last_key = self.last_output = 0.0
        self.pasting = False                   # 他貼到一半（一大段會分好幾次讀到）
        self.job = None                        # 正在替房間送的那一句；這段時間他按的鍵先留著，送完照順序給
        self.clients = {}
        self.listener = None
        os.set_blocking(master, False)
        self.out = self._open_out()
        self.screen = Screen(*copy_size(0, master))

    @staticmethod
    def _open_out():
        """寫終端機用的 fd：另外開一個不會卡住的（直接改 fd 1 會連累共用它的程式）；開不了就用原本的。"""
        try:
            return os.open(os.ttyname(1), os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
        except OSError:
            return 1

    def listen(self):
        """開入口。開不了（路徑太長、磁碟滿）就沒有入口，轉送照常。"""
        try:
            os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
            os.chmod(os.path.dirname(self.path), 0o700)
            for name in os.listdir(os.path.dirname(self.path)):
                pid = name[:-len(".sock")]         # 自己的：剛掛掉的內層留下的。別的：當機、斷電時沒收掉的
                if name.endswith(".sock") and pid.isdigit() and (int(pid) == self.child or not procs.alive(pid)):
                    os.unlink(os.path.join(os.path.dirname(self.path), name))
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            old = os.umask(0o177)
            try:
                sock.bind(self.path)
            finally:
                os.umask(old)
            os.chmod(self.path, 0o600)
            sock.listen(8)
            sock.setblocking(False)
            self.listener = sock
        except OSError:
            self.listener = None

    def resized(self, *_):
        self.screen.resize(*copy_size(0, self.master))

    def run(self):
        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_w, False)
        signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)
        signal.signal(signal.SIGWINCH, self.resized)
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "closing", True))
        signal.signal(signal.SIGHUP, signal.SIG_IGN)       # 視窗關了：外層會通知子程式，這裡把它最後的輸出收完
        self.resized()
        while True:
            reads = [wake_r, self.outer] + list(self.clients)
            if self.listener:
                reads.append(self.listener)
            if len(self.to_term) < HIGH:
                reads.append(self.master)
            if self.keyboard and len(self.to_child) < HIGH and not (self.job and self.job["phase"] != "ready"):
                reads.append(0)
            writes = ([self.out] if self.to_term else []) + ([self.master] if self.to_child else [])
            ready, room, _ = select.select(reads, writes, [], 0.1 if self.closing else 0.01 if self.job else None)
            if wake_r in ready:
                os.read(wake_r, 512)
            if self.outer in ready:
                return                                     # 外層被強制結束：跟著走，pty 一關子程式就收到「視窗關了」
            if self.master in ready and not self.from_child():
                break
            if 0 in ready:
                self.from_keyboard()
            if self.to_term:
                self.flush(self.out, self.to_term)
            if self.to_child:
                self.flush(self.master, self.to_child)
            try:
                if self.listener in ready:
                    conn, _ = self.listener.accept()
                    conn.setblocking(False)
                    self.clients[conn] = b""
                for conn in [c for c in ready if c in self.clients]:
                    self.from_client(conn)
                self.step(time.monotonic())
            except Exception:                              # 入口出事不能拖累打字和畫面
                self.done(False, "error", bool(self.job and self.job["phase"] != "ready"))
            if self.closing and self.master not in ready:
                break
        deadline = time.monotonic() + 1                    # 最後幾行（離開時的提示）一定要到畫面上
        while self.to_term and time.monotonic() < deadline:
            select.select([], [self.out], [], 0.1)
            self.flush(self.out, self.to_term)

    def flush(self, fd, data):
        try:
            del data[:os.write(fd, data[:4096 if fd == 1 else CHUNK])]
        except BlockingIOError:
            pass
        except OSError:
            data.clear()                                   # 那一頭沒了：丟掉，不能卡住另一頭

    def from_child(self):
        try:
            data = os.read(self.master, CHUNK)
        except BlockingIOError:
            return True
        except OSError as error:
            if error.errno == errno.EIO:                   # Linux：子程式那一頭全關了；macOS 是讀到空的
                return False
            raise
        if not data:
            return False
        self.to_term += data
        self.flush(self.out, self.to_term)                 # 先給終端機，再看畫面
        self.last_output = time.monotonic()
        try:
            self.screen.feed(data)
        except Exception:                                  # 看不懂就當沒有輸入框（不送），不影響轉送
            self.screen = Screen(self.screen.rows, self.screen.cols)
        return True

    def from_keyboard(self):
        try:
            data = os.read(0, CHUNK)
        except OSError:
            data = b""
        if not data:
            self.keyboard = False
            return
        self.to_child += data
        if REPLY.sub(b"", data):
            self.last_key = time.monotonic()
        on, off = data.rfind(PASTE_ON), data.rfind(PASTE_OFF)
        if on != off:
            self.pasting = on > off

    # ── 入口 ────────────────────────────────────────────

    def from_client(self, conn):
        try:
            part = conn.recv(CHUNK)
        except BlockingIOError:
            return
        except OSError:
            part = b""
        self.clients[conn] += part
        if not part or len(self.clients[conn]) > REQUEST_MAX:
            return self.drop(conn)
        if not self.clients[conn].endswith(b"\n"):
            return
        try:
            request = json.loads(self.clients[conn])
            op = request.get("op")
        except (ValueError, AttributeError):
            return self.answer(conn, ok=False, why="bad")
        if op == "state":
            box, _ = self.screen.prompt()
            quiet = time.monotonic() - self.last_key if self.last_key else None
            return self.answer(conn, ok=True, why=self.blocked(time.monotonic()), box=box, quiet=quiet, child=self.child)
        text = str(request.get("text") or "") if op == "send" else ""
        if CONTROL.search(text) or len(text) > TEXT_MAX:
            return self.answer(conn, ok=False, why="too_long", sent=False)
        if not text.startswith(REOPEN_MARKS):
            # 從這裡進去的字，hook 看起來跟使用者親手打的一樣。一定要有房間的標記，才不會被當成他的原話
            return self.answer(conn, ok=False, why="unmarked", sent=False)
        if self.job:
            return self.answer(conn, ok=False, why="busy", sent=False)
        now = time.monotonic()
        self.job = {"conn": conn, "text": text, "head": squash(text)[:12], "phase": "ready", "began": now, "at": now}

    def drop(self, conn):
        self.clients.pop(conn, None)
        conn.close()

    def answer(self, conn, **reply):
        if conn in self.clients:
            try:
                conn.sendall(json.dumps(reply).encode() + b"\n")
            except OSError:
                pass
            self.drop(conn)

    def done(self, ok, why="", sent=True):
        if self.job:
            job, self.job = self.job, None
            self.answer(job["conn"], ok=ok, why=why, sent=sent, took=round(time.monotonic() - job["began"], 3))

    def blocked(self, now):
        """現在為什麼不能送；能送回空字串。"""
        if not self.keyboard or self.closing:
            return "closed"
        if self.pasting or self.to_child or self.last_key and now - self.last_key < QUIET:
            return "typing"
        box, _ = self.screen.prompt()
        return {"empty": "", "draft": "draft"}.get(box, "no_box")

    def step(self, now):
        """替房間送字，一步一步走，中間照常轉送：ready（看能不能送）→ echo（等字出現）→ submit（等它送出）。"""
        job = self.job
        if not job or now - self.last_output < SETTLE and now - job["at"] < SETTLE_MAX:
            return
        if job["phase"] == "ready":
            why = self.blocked(now)
            if why:
                return self.done(False, why, sent=False)
            self.to_child += PASTE_ON + job["text"].encode("utf-8", "replace") + PASTE_OFF
            job.update(phase="echo", at=now)
            return
        box, text = self.screen.prompt()
        ours = box == "draft" and squash(text).startswith(job["head"])
        if job["phase"] == "echo":
            if ours:
                self.to_child += b"\r"
                job.update(phase="submit", at=now, again=False)
            elif now - job["at"] > ECHO_WAIT:
                self.done(False, "no_echo")
        elif not ours:
            self.done(True)
        elif now - job["at"] > SUBMIT_WAIT:
            self.done(False, "not_submitted")
        elif now - job["at"] > SUBMIT_AGAIN and not job["again"]:
            self.to_child += b"\r"
            job["again"] = True


def start_child(command, slave, master):
    pid = os.fork()
    if pid:
        return pid
    try:
        os.setsid()
        fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
        for fd in (0, 1, 2):
            os.dup2(slave, fd)
        os.close(master)
        if slave > 2:
            os.close(slave)
        for sig in (signal.SIGPIPE, signal.SIGXFSZ):       # Python 開起來會忽略這兩個，還給子程式
            signal.signal(sig, signal.SIG_DFL)
        os.execvp(command[0], command)
    except BaseException as error:
        os.write(2, f"{command[0]}: {error}\r\n".encode("utf-8", "replace"))
    os._exit(127)


def start_pump(master, child, path, entrance):
    """回內層的 pid。外層一直握著 held 那一頭不關，外層不在了內層就讀得到底。"""
    outer, held = os.pipe()
    pid = os.fork()
    if pid:
        os.close(outer)
        return pid
    code = 1
    try:
        os.close(held)
        pump = Pump(master, child, path, outer)
        if entrance:
            pump.listen()
        pump.run()
        code = 0
    except BaseException:
        pass
    os._exit(code)


def run(command, where=None):
    """跑到子程式結束，回它的結束碼。"""
    saved = termios.tcgetattr(0)
    master, slave = os.openpty()
    termios.tcsetattr(slave, termios.TCSANOW, saved)
    copy_size(0, slave)
    child = start_child(command, slave, master)
    os.close(slave)
    path = sock_path(child, where)

    def leave(signum, _):
        """視窗關了、或有人要外殼結束：照樣通知子程式讓它收尾，收太久就不等了（pty 一關它也會收到）。"""
        try:
            os.kill(child, signum)
        except ProcessLookupError:
            pass
        signal.alarm(5)
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, leave)
    signal.signal(signal.SIGALRM, lambda *_: os._exit(1))
    status, pump, crashes = None, None, 0
    try:
        tty.setraw(0, termios.TCSADRAIN)                   # 視窗一開就打的字不能丟（預設會清掉）
        pump = start_pump(master, child, path, True)
        while status is None:
            pid, got = os.waitpid(-1, 0)
            if pid == child:
                status = got
            elif pid == pump:
                crashes += 1
                time.sleep(min(0.05 * crashes, 2))         # 內層掛了：重開；一直掛就不開入口，只轉送
                pump = start_pump(master, child, path, crashes < 5)
                if crashes < 5:
                    redraw(master)
        finish(pump)
    finally:
        try:
            termios.tcsetattr(0, termios.TCSADRAIN, saved)
        except (termios.error, OSError):
            pass                                           # 視窗已經不在了
        try:
            os.unlink(path)
        except OSError:
            pass
    return os.WEXITSTATUS(status) if os.WIFEXITED(status) else 128 + os.WTERMSIG(status)


def redraw(master):
    """新的內層不知道畫面上有什麼：把大小改一下再改回來，讓子程式自己重畫一次。"""
    time.sleep(0.2)
    rows, cols = copy_size(0, master)
    try:
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, max(cols - 1, 1), 0, 0))
        time.sleep(0.05)
        copy_size(0, master)
    except OSError:
        pass


def finish(pump):
    """子程式結束了：等內層把剩的輸出送完。它開的背景程式可能還握著 pty，所以不等到底。"""
    for step in range(150):
        if os.waitpid(pump, os.WNOHANG)[0]:
            return
        if step == 20:
            os.kill(pump, signal.SIGTERM)
        time.sleep(0.01 if step < 100 else 0.05)
    os.kill(pump, signal.SIGKILL)
    os.waitpid(pump, 0)


def main(argv):
    command = argv[argv.index("--") + 1:] if "--" in argv else argv
    if not command:
        sys.exit("ptyshell.py -- <command> [args…]")
    if not (os.isatty(0) and os.isatty(1)):
        os.execvp(command[0], command)                     # 不是真的終端機：沒有東西可以包
    try:
        termios.tcgetattr(0)
        for fd in os.openpty():
            os.close(fd)
    except (OSError, termios.error):
        os.execvp(command[0], command)                     # 開不了 pty：照沒有外殼的樣子開
    sys.exit(run(command))


if __name__ == "__main__":
    main(sys.argv[1:])
