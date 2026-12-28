"""本機路徑：不寫死任何人的帳號。每一項都可以用環境變數蓋掉。"""

import functools
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path


@functools.lru_cache(maxsize=1)
def system():
    """這台跑在哪種系統："darwin"（macOS）、"wsl"、"linux"、"windows"。跟系統有關的分支都問這裡，測試才模擬得了。"""
    import sys
    if sys.platform == "darwin":
        return "darwin"
    if sys.platform.startswith("win"):
        return "windows"
    try:
        if "microsoft" in Path("/proc/version").read_text().lower():
            return "wsl"
    except OSError:
        pass
    return "linux"


@functools.lru_cache(maxsize=1)
def windows_home():
    """WSL 上的 Windows 使用者資料夾（例如 /mnt/c/Users/<名字>）；不是 WSL 就回 None。"""
    given = os.environ.get("ROOMS_WINDOWS_HOME", "").strip()
    if given:
        return Path(given)
    if system() != "wsl":
        return None
    try:
        # 用系統服務啟動時 PATH 裡沒有 Windows 的資料夾，只寫 cmd.exe 會找不到
        cmd = shutil.which("cmd.exe") or "/mnt/c/Windows/System32/cmd.exe"
        win = subprocess.run([cmd, "/c", "echo %USERPROFILE%"], capture_output=True,
                             text=True, timeout=5, cwd="/mnt/c").stdout.strip()
        if not win or "%" in win:
            return None
        path = subprocess.run(["wslpath", "-u", win], capture_output=True, text=True, timeout=5).stdout.strip()
        return Path(path) if path else None
    except Exception:
        return None


@functools.lru_cache(maxsize=1)
def wsl_distro():
    """這個 WSL 發行版在 Windows 那邊的名字（wsl.exe -d 後面要接的，例如 Ubuntu、Ubuntu-24.04）；不是 WSL 或問不到就回 None。"""
    if system() != "wsl":
        return None
    name = os.environ.get("ROOMS_WSL_DISTRO", "").strip() or os.environ.get("WSL_DISTRO_NAME", "").strip()
    if name:
        return name
    try:        # 系統服務、背景開的程式沒有 WSL_DISTRO_NAME：根目錄的 Windows 路徑是 \\wsl.localhost\<名字>\（舊版是 \\wsl$\<名字>\）
        root = subprocess.run(["wslpath", "-w", "/"], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    parts = [p for p in root.split("\\") if p]
    return parts[1] if len(parts) > 1 else None


def from_windows(command):
    """Windows 那邊的 Claude 要怎麼叫 WSL 裡的這條指令。它的 shell 是 Git Bash，沒裝 Git for Windows 時是 PowerShell，要兩邊都看得懂。
    路徑開頭寫兩條斜線：Git Bash 會把 /home/… 改寫成 C:/Program Files/Git/home/…，//home/… 不會動，Linux 當成同一個路徑。
    （原本在前面加 MSYS_NO_PATHCONV=1，PowerShell 不認得，整條指令失敗。）"""
    name = wsl_distro()
    words = ["/" + w if w.startswith("/") and not w.startswith("//") else w for w in shlex.split(command)]
    return "wsl.exe " + (f"-d {shlex.quote(name)} " if name else "") + "-- " + shlex.join(words)


def acc_sessions():
    """acc（Agent Context Controller）的 session 紀錄：用來看使用者最後一次在某個對話講話的時間。"""
    given = os.environ.get("ACC_SESSIONS", "").strip()
    if given:
        return Path(given)
    try:
        root = (Path.home() / ".config" / "acc" / "root").read_text(encoding="utf-8").strip()
        if root:
            return Path(root) / "goals" / "sessions"
    except OSError:
        pass
    return (windows_home() or Path.home()) / ".agent-context" / "goals" / "sessions"


def desktop_codex_sessions():
    """Windows 桌面版 Codex 的對話紀錄；不在 WSL 就回 None。"""
    given = os.environ.get("ROOMS_DESKTOP_SESSIONS", "").strip()
    if given:
        return Path(given)
    home = windows_home()
    return home / ".codex" / "sessions" if home else None


def load_local_env(root=None):
    """把 repo 根目錄 local.env 裡的設定補進環境變數（環境裡已經有的不蓋掉）。給沒有經過 bin/ 包裝就啟動的程式用。
    值後面的「 # 說明」不算值，跟 shell、docker compose 讀同一份檔一樣（README 的範例就有寫說明）。"""
    path = Path(root or Path(__file__).resolve().parent.parent) / "local.env"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        key, sep, value = line.strip().partition("=")
        if sep and key and not key.startswith("#"):
            os.environ.setdefault(key.strip(), re.split(r"(?:^|\s)#", value, maxsplit=1)[0].strip())


# 系統服務（systemd、launchd）的 PATH 很短，常常沒有使用者裝程式的位置：PATH 找不到時再看這些常見的地方。
# macOS：Homebrew 在 /opt/homebrew/bin（Apple 晶片）或 /usr/local/bin（Intel）；npm、bun 的全域安裝在家目錄底下。
_BIN_DIRS = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "~/.npm-global/bin", "~/.bun/bin",
             "~/.volta/bin")


def find_bin(name, env_var=None):
    """執行檔的完整路徑：環境變數（有給的話）→ PATH → 常見的安裝位置；都沒有就回 None。"""
    given = os.environ.get(env_var, "").strip() if env_var else ""
    if given:
        return given
    found = shutil.which(name)
    if found:
        return found
    for d in _BIN_DIRS:
        path = os.path.join(os.path.expanduser(d), name)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def codex_bin(home):
    """那個 Codex 帳號自己裝好的 codex（原生執行檔，不靠 node／PATH）；沒有就照 find_bin 找，再沒有就回 "codex"。"""
    managed = os.path.join(home, "packages", "app-server-daemon", "current", "bin", "codex")
    given = os.environ.get("ROOMS_CODEX_BIN", "").strip()
    return given or (managed if os.path.exists(managed) else find_bin("codex") or "codex")
