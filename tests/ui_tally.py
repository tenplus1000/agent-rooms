"""ui_check.py／ui_check_en.py 共用的記帳：只有每一項都跑完才印通過。

在腳本最前面建 Tally(預計項數)，每項檢查呼叫 add，整支跑到最後呼叫 finish。
沒走到 finish 就結束（例外、逾時、瀏覽器斷線、sys.exit、被 SIGTERM 停掉）一律印「沒跑完」、結束碼 1。

開子程式（Chrome、核心、假小幫手）一律用 spawn：腳本怎麼結束都會收掉。開跑前用 require_free 確認埠沒人佔，
免得連到上一輪留下的舊 Chrome 或舊核心。
"""
import atexit, os, signal, socket, subprocess, sys

# 每個子程式外面包一個看守程式：它的標準輸入接著腳本，腳本一死（連 kill -9 也算）管線就斷，它收掉自己那一個。
# 子程式另開一個行程群組，整組一起收（Chrome 會再開好幾個）。
KEEPER = """
import os, signal, subprocess, sys, threading
stop = threading.Event()
signal.signal(signal.SIGTERM, lambda *_: stop.set())
signal.signal(signal.SIGINT, signal.SIG_IGN)
child = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL, start_new_session=True)
def watch():
    while os.read(0, 4096):
        pass
    stop.set()
threading.Thread(target=watch, daemon=True).start()
while child.poll() is None and not stop.wait(0.2):
    pass
def group(sig):
    try:
        os.killpg(child.pid, sig)
    except OSError:
        pass
group(signal.SIGTERM)
try:
    child.wait(3)
except subprocess.TimeoutExpired:
    pass
group(signal.SIGKILL)
child.wait()
"""


def _pids_proc(port):
    """Linux／WSL：從 /proc 找在聽這個埠的行程。"""
    inodes = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            rows = open(table).read().splitlines()[1:]
        except OSError:
            continue
        inodes |= {f"socket:[{r[9]}]" for r in (row.split() for row in rows)
                   if r[3] == "0A" and int(r[1].rsplit(":", 1)[1], 16) == port}
    found = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            if any(os.readlink(f"/proc/{pid}/fd/{fd}") in inodes for fd in os.listdir(f"/proc/{pid}/fd")):
                found.append(int(pid))
        except OSError:                                # 別人的行程、剛好結束的
            pass
    return sorted(found)


def _pids_lsof(port):
    """macOS（沒有 /proc）：問 lsof。"""
    try:
        got = subprocess.run(["lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return sorted({int(p) for p in got.stdout.split()})


def port_pids(port):
    return _pids_proc(port) if os.path.exists("/proc/net/tcp") else _pids_lsof(port)


class Tally:
    def __init__(self, expected):
        self.expected, self.ran, self.failed, self.error, self.finished = expected, 0, [], "", False
        self.children = []
        previous = sys.excepthook

        def hook(kind, value, traceback):
            self.error = f"{kind.__name__}: {str(value)[:300]}"
            previous(kind, value, traceback)          # 完整的 traceback 照印

        def stop(signum, frame):
            raise RuntimeError("收到 SIGTERM，被外面停掉")

        sys.excepthook = hook
        signal.signal(signal.SIGTERM, stop)           # 丟成例外：腳本的 finally 收得到子程式，這裡印得出摘要
        atexit.register(self._cut_short)
        atexit.register(self._reap)                   # 後登記的先跑：先收子程式，_cut_short 才 os._exit

    def require_free(self, *ports):
        for port in ports:
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", port)):
                    continue
            who = "、".join(map(str, port_pids(port))) or "查不到（可能是別的使用者或 Windows 那邊的程式）"
            self.error = f"埠 {port} 已經被佔用，pid：{who}。先收掉它，或用 UI_CHECK_PORT 換一組"
            sys.exit(self.error)

    def spawn(self, command, **options):
        """跟 subprocess.Popen 一樣用；回傳的是看守程式，terminate／wait／poll 照常。"""
        child = subprocess.Popen([sys.executable, "-I", "-c", KEEPER, *command], stdin=subprocess.PIPE, **options)
        self.children.append(child)
        return child

    def _reap(self):
        for child in self.children:
            child.terminate()
        for child in self.children:
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()

    def add(self, name, ok):
        self.ran += 1
        if not ok:
            self.failed.append(name)

    def _failed_text(self):
        return "；沒過：" + "、".join(self.failed) if self.failed else ""

    def _incomplete(self, why):
        print(f"\n沒跑完：跑了 {self.ran} 項，預計 {self.expected} 項；{why}{self._failed_text()}", flush=True)

    def _cut_short(self):
        if not self.finished:
            self._incomplete("錯誤：" + (self.error or "中途就結束了"))
            sys.stderr.flush()
            os._exit(1)                               # sys.exit(0) 半路離開也不能算成功

    def finish(self):
        """回傳結束碼：項數對得上而且全過才是 0。"""
        self.finished = True
        if self.ran != self.expected:
            self._incomplete("有檢查被跳過" if self.ran < self.expected else "比預計多：加了檢查就改腳本裡的 EXPECTED")
            return 1
        print(f"\n{self.ran - len(self.failed)}／{self.ran} 通過{self._failed_text()}")
        return 1 if self.failed else 0
