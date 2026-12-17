"""查程式狀態，Linux 與 macOS 共用。

Linux 讀 /proc；macOS 沒有 /proc，改問 ps／lsof。macOS 拿到的指令列是一整串字，
這裡照空白切開，只夠用來比對「有沒有這個參數、這個對話 id」，不保證跟原本的參數一一對應。
"""
import os
import subprocess

LINUX = os.path.isdir("/proc/self")


def _ps(*args):
    try:
        out = subprocess.run(["ps", *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout if out.returncode == 0 else ""


def alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError):
        return False


def args(pid):
    """這個程式的指令列（字串串列）；程式不在或讀不到回 None。"""
    if LINUX:
        try:
            with open(f"/proc/{int(pid)}/cmdline", "rb") as fh:
                raw = fh.read()
        except (OSError, ValueError):
            return None
        return [a.decode(errors="replace") for a in raw.split(b"\0") if a]
    line = _ps("-p", str(int(pid)), "-o", "args=").strip()
    return line.split() if line else None


def start_time(pid):
    """啟動時間的記號（只拿來比對同一個 pid 是不是同一個程式）；讀不到回 None。"""
    if LINUX:
        try:
            with open(f"/proc/{int(pid)}/stat") as fh:
                return fh.read().rsplit(")", 1)[1].split()[19]
        except (OSError, ValueError, IndexError):
            return None
    line = _ps("-p", str(int(pid)), "-o", "lstart=").strip()
    return line or None


def parent(pid):
    if LINUX:
        try:
            with open(f"/proc/{int(pid)}/stat") as fh:
                return int(fh.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return None
    line = _ps("-p", str(int(pid)), "-o", "ppid=").strip()
    return int(line) if line.isdigit() else None


def all_args():
    """每個程式的 (pid, 指令列)。"""
    if LINUX:
        for name in os.listdir("/proc"):
            if name.isdigit():
                got = args(name)
                if got:
                    yield int(name), got
        return
    for line in _ps("-axww", "-o", "pid=,args=").splitlines():
        pid, _, rest = line.strip().partition(" ")
        if pid.isdigit() and rest.strip():
            yield int(pid), rest.split()


def environ(pid):
    """這個程式的環境變數（dict）；讀不到回 None（macOS 不提供別的程式的環境變數）。"""
    if not LINUX:
        return None
    try:
        with open(f"/proc/{int(pid)}/environ", "rb") as fh:
            raw = fh.read()
    except (OSError, ValueError):
        return None
    return {k.decode(errors="replace"): v.decode(errors="replace")
            for k, _, v in (item.partition(b"=") for item in raw.split(b"\0") if b"=" in item)}


def exe(pid):
    if LINUX:
        try:
            return os.readlink(f"/proc/{int(pid)}/exe")
        except (OSError, ValueError):
            return None
    got = args(pid)
    return got[0] if got else None


def holding(fragment):
    """開著路徑裡含有 fragment 的檔案的程式 pid。"""
    found = set()
    if LINUX:
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            fd_dir = f"/proc/{name}/fd"
            try:
                fds = os.listdir(fd_dir)
            except OSError:
                continue
            for fd in fds:
                try:                # 列出來之後才關掉的檔讀不到：跳過那一個，不要整個程式都不算
                    if fragment in os.readlink(os.path.join(fd_dir, fd)):
                        found.add(int(name))
                        break
                except OSError:
                    continue
        return sorted(found)
    try:
        out = subprocess.run(["lsof", "-nP", "-Fpn"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    pid = None
    for line in out.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid and fragment in line:
            found.add(pid)
    return sorted(found)


def open_files():
    """這台機器上程式開著的檔案路徑。Linux／WSL 看 /proc/<pid>/fd，macOS 問 lsof。
    查不到回 None：呼叫的一方要當作「不確定」，不去動那些檔案。"""
    if LINUX:
        got = set()
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                fds = os.listdir(f"/proc/{pid}/fd")
            except OSError:
                continue
            for fd in fds:
                try:
                    got.add(os.readlink(f"/proc/{pid}/fd/{fd}"))
                except OSError:
                    pass
        return got
    try:
        out = subprocess.run(["lsof", "-Fn", "-n", "-P"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    # lsof 讀不到某些程式時也會回非 0，但其他程式的照樣印出來；什麼都沒印才算查不到
    names = {line[1:] for line in out.stdout.splitlines() if line.startswith("n/")}
    return names or None
