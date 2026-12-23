"""ui_check.py／ui_check_en.py 共用的記帳：只有每一項都跑完才印通過。

在腳本最前面建 Tally(預計項數)，每項檢查呼叫 add，整支跑到最後呼叫 finish。分段跑的腳本把哪一段對不上寫進 wrong。
沒走到 finish 就結束（例外、逾時、瀏覽器斷線、sys.exit、被 SIGTERM 停掉）一律印「沒跑完」、結束碼 1。

開子程式（Chrome、核心、假小幫手）一律用 spawn：腳本怎麼結束都會收掉。開跑前用 require_free 確認埠沒人佔，
免得連到上一輪留下的舊 Chrome 或舊核心。
"""
import atexit, contextlib, os, re, shutil, signal, socket, subprocess, sys, tempfile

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


def _running(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass
    return True


def scratch(shm="/dev/shm", need_mb=600):
    """用完就丟的資料夾（Chrome 的設定檔、測試核心的資料）放哪：有 /dev/shm 就放記憶體。
    放硬碟的話，電腦在大量寫入時，Chrome 清資料、核心存檔會卡十幾秒，等待的上限就不夠用。
    macOS 沒有 /dev/shm、或剩的不夠，就照平常的暫存資料夾。名字帶 pid：被 kill -9 留下的，下次開跑時收掉。"""
    try:
        for name in os.listdir(shm):
            old = re.fullmatch(r"rooms-ui-run-(\d+)-\w+", name)
            if old and not _running(int(old[1])):
                shutil.rmtree(os.path.join(shm, name), ignore_errors=True)
        room = os.statvfs(shm)
        if room.f_bavail * room.f_frsize >= need_mb << 20:
            return tempfile.mkdtemp(prefix=f"rooms-ui-run-{os.getpid()}-", dir=shm)
    except OSError:
        pass
    return tempfile.mkdtemp(prefix=f"rooms-ui-run-{os.getpid()}-")


def free_base(start=None, groups=1, *, reserve=None):
    """每組要三個相連的埠（核心、遠端入口、假小幫手）和除錯埠。避開系統配給連線的那一段。
    有傳 ExitStack 時，每組多綁一個不用的埠當記號，直到子程式收完；並跑的檢查就不會挑到同一組。"""
    for base in range(start or 23000 + os.getpid() % 500 * 10, 32000 - (groups - 1) * 10, 10):
        with contextlib.ExitStack() as guards:
            try:
                for k in range(groups):
                    port = base + 10 * k
                    guard = guards.enter_context(socket.socket())
                    guard.bind(("127.0.0.1", port + 3))
                    for number in (port, port + 1, port + 2, 9333 + port - 8795):
                        with socket.socket() as probe:
                            probe.bind(("127.0.0.1", number))
            except OSError:
                continue
            if reserve is not None:
                reserve.enter_context(guards.pop_all())
            return base
    raise RuntimeError("找不到空的埠")


class Tally:
    def __init__(self, expected):
        self.expected, self.ran, self.failed, self.error, self.finished = expected, 0, [], "", False
        self.wrong, self.stopped = [], False          # wrong：哪一段出錯、項數對不上；stopped：外面叫停
        self.children, self.folders = [], []          # folders：子程式都收掉之後刪
        self.ports = contextlib.ExitStack()
        previous = sys.excepthook

        def hook(kind, value, traceback):
            self.error = f"{kind.__name__}: {str(value)[:300]}"
            previous(kind, value, traceback)          # 完整的 traceback 照印

        def stop(signum, frame):
            self.stopped = True
            raise RuntimeError("收到 SIGTERM，被外面停掉")

        sys.excepthook = hook
        signal.signal(signal.SIGTERM, stop)           # 丟成例外：腳本的 finally 收得到子程式，這裡印得出摘要
        atexit.register(self._cut_short)
        atexit.register(self._reap)                   # 後登記的先跑：先收子程式，_cut_short 才 os._exit

    def queue(self):
        """會開 Chrome 的一次只跑一個：同時好幾個會把記憶體用完，系統就從 Chrome 開始砍（12-24 發生過）。
        自己排 /tmp/agent-rooms-uicheck.lock，腳本結束（怎麼結束都算）就放開。外面已經用 flock 包著的不用再排。
        UI_CHECK_LOCK 換別的檔，空字串＝不排。"""
        path = os.environ.get("UI_CHECK_LOCK", "/tmp/agent-rooms-uicheck.lock")
        if not path:
            return
        import fcntl
        self.lock = open(path, "a")
        mine = os.fstat(self.lock.fileno())
        for fd in range(3, 256):                      # flock 指令把鎖住的那個檔留給它開的程式：手上已經有，再鎖一次會等自己
            try:
                got = os.fstat(fd)
            except OSError:
                continue
            if fd != self.lock.fileno() and (got.st_dev, got.st_ino) == (mine.st_dev, mine.st_ino):
                return
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("有別的畫面檢查在跑，排隊中……", flush=True)
            fcntl.flock(self.lock, fcntl.LOCK_EX)

    def base_port(self, groups=1):
        explicit = os.environ.get("UI_CHECK_PORT")
        return int(explicit) if explicit else free_base(groups=groups, reserve=self.ports)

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
        self.ports.close()
        for folder in self.folders:
            shutil.rmtree(folder, ignore_errors=True)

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
        if self.wrong:
            self._incomplete("；".join(self.wrong))
            return 1
        if self.ran != self.expected:
            self._incomplete("有檢查被跳過" if self.ran < self.expected else "比預計多：加了檢查就改腳本裡的 EXPECTED")
            return 1
        print(f"\n{self.ran - len(self.failed)}／{self.ran} 通過{self._failed_text()}")
        return 1 if self.failed else 0
