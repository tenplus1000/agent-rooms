"""Windows 版 Claude 的視窗，從 WSL 這邊看。

它的 hook 經 wsl.exe 轉進來：往上找不到 Claude 程式，環境變數也沒跟過來。這裡改看它的帳號資料夾
（從 transcript_path 認出來的 /mnt/c/…/.claude）：sessions/<pid>.json 寫著忙閒和 Windows 的 pid。
2026-12-28 用真的 2.1.331 量過：
- 正常關掉，那個檔會刪；被強制結束，檔還在、還寫著 idle。兩種情況在等房間的 hook 都還活著，
  所以把訊息交出去之前要真的問 Windows 那個程式在不在。
- hook 等到 timeout，Claude Code 就當它沒說話、工具照跑；wsl.exe 失敗也一樣。讀過朋友的信之後不能這樣，
  所以在 Windows 那邊另外放一個記號，由 agent-rooms-lock.cmd 看（見 rooms/isolate.py）。
"""
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

LOCKS = "agent-rooms-locks"         # 帳號資料夾底下，一個讀過朋友來信、工具還鎖著的對話一個檔
_POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"


def home_of(payload):
    """這個 hook 是 Windows 版 Claude 叫的，就回它的帳號資料夾（/mnt/c/…）；不是回空字串。"""
    m = re.fullmatch(r"(/mnt/[^/]+/.+)/projects/[^/]+/[^/]+\.jsonl", str(payload.get("transcript_path") or ""))
    return m[1] if m else ""


class Window:
    def __init__(self, home, session):
        self.home, self.session, self.seen = home, session, False

    def _read(self):
        """(這個對話的登記檔內容, 有沒有哪個檔剛好讀不懂)。強制結束留下的舊檔也在，所以拿最近更新的。"""
        found, torn = [], False
        for path in Path(self.home, "sessions").glob("*.json"):
            try:
                info = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                torn = True
                continue
            if isinstance(info, dict) and info.get("sessionId") == self.session:
                found.append(info)
        return max(found, key=lambda i: i.get("updatedAt") or i.get("startedAt") or 0, default={}), torn

    def info(self):
        for _ in range(4):
            info, torn = self._read()
            if info or not torn:
                break
            time.sleep(0.2)                 # 正在改寫的那一瞬間讀到一半
        self.seen |= bool(info)
        return info

    def status(self):
        return self.info().get("status")

    def closed(self):
        """登記檔看到過、現在沒了：視窗關了，或換到別的對話。沒看到過（還沒寫、舊版不寫）不算。"""
        return not self.info() and self.seen

    def scripted(self):
        """claude -p 這類程式呼叫，不是人開的視窗。"""
        return str(self.info().get("entrypoint") or "").startswith("sdk")

    def running(self):
        """問 Windows：那個程式真的還在嗎。True／False；問不到回 None。"""
        info = self.info()
        if not info:
            return False if self.seen else None
        try:
            script = (f"$p = Get-Process -Id {int(info['pid'])} -ErrorAction SilentlyContinue; if (!$p) {{ 'gone' }} "
                      "else { try { $p.StartTime.ToFileTimeUtc() } catch { $p.ProcessName } }")
            out = subprocess.run([shutil.which("powershell.exe") or _POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", script],
                                 capture_output=True, text=True, errors="replace", timeout=5, stdin=subprocess.DEVNULL,
                                 cwd="/mnt/c" if os.path.isdir("/mnt/c") else None).stdout.strip()
        except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError):
            return None
        if not out:
            return None
        # 以系統管理員身分開的讀不到啟動時間，只看名字
        return out == str(info.get("procStart")) if out.isdigit() else out.lower() == "claude"


def _note(data, session):
    """WSL 這邊記著那個帳號資料夾在哪：轉送程式要看讀信那一輪還在不在跑。"""
    return Path(data, "friends", "turns", session + ".windows")


def hold(data, home, session):
    """在 Windows 那邊放上記號：這個對話的工具，要 WSL 明確說可以才能用。放不上回 False。"""
    try:
        mark = Path(home, LOCKS, session)
        mark.parent.mkdir(exist_ok=True)
        mark.write_text(str(data), encoding="utf-8")
        _note(data, session).write_text(str(home), encoding="utf-8")
        return True
    except OSError:
        return False


def release(data, home, session):
    """核心已經解鎖：拿掉記號。只拿這套房間自己放的。"""
    mark = Path(home, LOCKS, session)
    try:
        if mark.read_text(encoding="utf-8") != str(data):
            return
        mark.unlink()
        _note(data, session).unlink(missing_ok=True)
        mark.parent.rmdir()                 # 還有別的對話鎖著就刪不掉，留著
    except OSError:
        pass


def of_letter(data, session):
    """讀過朋友來信、工具還鎖著的 Windows 視窗；不是 Windows 的回 None。"""
    try:
        return Window(_note(data, session).read_text(encoding="utf-8"), session)
    except OSError:
        return None
