"""隔離開法：Claude 成員只吃自己工作資料夾的設定，不吃使用者層的 CLAUDE.md、記憶、hook、MCP。

成員設定（claude-members/<session>.json）的 isolated 是 true 時，背景那一輪（claude -p）和接回的視窗都帶這裡的參數與環境變數。
使用者層的 hook 也不載入，所以房間自己的 hook 要裝在工作資料夾（room isolate-hooks）。說明見 docs/isolated-members.md。
"""
import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

from rooms import paths, win_claude
from rooms.i18n import tr

ROOT = Path(__file__).resolve().parent.parent
ENV = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}

# 房間 hook 的五個事件（contrib/add-room-hooks.py 裝到使用者層也用這份）。
# Stop／SessionStart 的 hook 在背景等房間，等到 timeout 就被 Claude Code 結束：之後視窗開著也叫不醒。
# 所以設到計時器容得下的最長（JavaScript 計時器上限約 24.8 天，超過會溢位變成馬上結束）。
WAIT = 2_000_000
EVENTS = {"UserPromptSubmit": {"timeout": 5}, "PostToolUse": {"timeout": 5}, "PreToolUse": {"timeout": 5},
          "Stop": {"timeout": WAIT, "asyncRewake": True}, "SessionStart": {"timeout": WAIT, "asyncRewake": True}}


LOCK_SCRIPT = "agent-rooms-lock.cmd"


def args(cwd):
    """claude 要多帶的參數。--mcp-config 後面可以接好幾個值，會把接著的訊息當成設定檔吃掉，所以固定由不收值的 --strict-mcp-config 收尾。"""
    mcp = os.path.join(cwd, ".mcp.json")
    return ["--setting-sources", "project,local"] + (["--mcp-config", mcp] if os.path.isfile(mcp) else []) + ["--strict-mcp-config"]


def _under(path, top):
    path, top = os.path.realpath(path), os.path.realpath(top)
    return path == top or path.startswith(top.rstrip(os.sep) + os.sep)


def warnings(cwd):
    """開成隔離時要提醒的事（不擋）：上層的 CLAUDE.md 會被讀進來、房間 hook 還沒裝。"""
    notes = []
    home = next((str(h) for h in (os.path.expanduser("~"), paths.windows_home()) if h and _under(cwd, h)), None)
    if home:
        notes.append(tr("⚠ 工作資料夾在家目錄 {0} 底下，隔離不完整：Claude Code 會把上層的 CLAUDE.md 和 .claude/CLAUDE.md 當成專案檔讀進來。"
                        "要乾淨就把資料夾放到家目錄外面", home))
    missing = missing_hooks(cwd)
    if missing:
        notes.append(tr("⚠ 工作資料夾還沒接上房間 hook（缺 {0}）：隔離時不載入使用者層的 hook，職位權限的把關和視窗的叫醒都不會動。"
                        "跑 room isolate-hooks {1}", tr("、").join(missing), shlex.quote(cwd)))
    return notes


def _room_hooks(groups, cmd=None):
    return [h for g in groups for h in g.get("hooks", [])
            if h.get("command") == cmd or all(word in h.get("command", "") for word in ("agent-rooms", "room", " hook"))]


def missing_hooks(cwd):
    """這個資料夾的專案設定（settings.json、settings.local.json）還缺哪幾個事件的房間 hook。"""
    have = set()
    for name in ("settings.json", "settings.local.json"):
        try:
            hooks = json.loads(Path(cwd, ".claude", name).read_text(encoding="utf-8-sig")).get("hooks") or {}
            have |= {event for event in EVENTS if _room_hooks(hooks.get(event) or [], command())}
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    return [event for event in EVENTS if event not in have]


def locks_tools(*settings):
    """這幾份 settings.json 裡，有沒有一個管得到每一個工具的房間 PreToolUse hook。沒有就擋不住工具，朋友的信不能交給它。"""
    found = False
    for path in settings:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
            if data.get("disableAllHooks"):
                return False
            groups = [g for g in (data.get("hooks") or {}).get("PreToolUse") or [] if g.get("matcher", "") in ("", "*")]
            found |= bool([h for h in _room_hooks(groups, command()) if not h.get("async") and not h.get("asyncRewake")])
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    return found


def command():
    return f"{shlex.quote(str(ROOT / 'bin' / 'room'))} hook"


def windows_command():
    """Windows 版 Claude 的 hook 指令：經 wsl.exe 轉進 WSL，橋接程式先把 C:\\… 的路徑換成 /mnt/c/… 再交給 room hook。
    最後那段：PowerShell 把結束代碼 2 變成 1，Stop hook 就叫不醒對話，要照原樣交出來；Git Bash 裡沒有這個變數，
    單獨的 exit 一樣是交出上一條的結束代碼。"""
    return paths.from_windows(_bridged()) + "; exit $LASTEXITCODE"


def _bridged():
    return f"python3 {shlex.quote(str(ROOT / 'contrib' / 'win_bridge.py'))} {command()}"


def _renew_windows_hooks(path):
    """這支程式以前寫的那一行只有 Git Bash 看得懂（開頭是 MSYS_NO_PATHCONV=1）：換成現在的寫法。
    只認自己寫的那一種；使用者指到別的橋接程式的不動。"""
    data = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    mine = [h for groups in (data.get("hooks") or {}).values() for g in groups for h in g.get("hooks", [])
            if h.get("command", "").startswith("MSYS_NO_PATHCONV=1 wsl.exe ") and h["command"].endswith(f" -- {_bridged()}")]
    if not mine:
        return ""
    for h in mine:
        h["command"] = windows_command()
    shutil.copy2(path, str(path) + ".bak")
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return tr("{0}：房間 hook 換成新的寫法（沒有 Git Bash 也能跑）", path)


LOCK_WAIT = 3600        # 後備鎖等 WSL 回答的上限（秒）：等到時間到，Claude Code 會放行，所以寧可久一點


def _lock_script():
    """讀過朋友的信之後，Windows 那邊把關的那支 .cmd。平常的 PreToolUse hook 逾時或 wsl.exe 跑不起來，Claude Code 會照樣用工具；
    這支只在那個對話鎖著時才問 WSL，沒有得到明確的「可以」就擋（結束代碼 2）。沒鎖的對話馬上放行，不碰 WSL。
    cmd 用系統的編碼讀檔，所以裡面只放 ASCII：路徑寫成 Python 的跳脫碼。"""
    words = ascii(["python3", str(ROOT / "contrib" / "win_bridge.py"), str(ROOT / "bin" / "room"), "hook"]).replace('"', "'").replace("$", "\\x24").replace("%", "%%")
    name = paths.wsl_distro()
    marks = f"%~dp0{win_claude.LOCKS}\\"
    return "\r\n".join([
        "@echo off", "setlocal DisableDelayedExpansion",
        "rem Written by agent-rooms (contrib/add-room-hooks.py). Guards the tools after a friend's letter.",
        f'if defined CLAUDE_CODE_SESSION_ID if not exist "{marks}%CLAUDE_CODE_SESSION_ID%" exit /b 0',
        f'if not exist "{marks}*" exit /b 0',
        "wsl.exe " + (f"-d {name} " if name else "") + f"""-- python3 -c "import os; os.execvp('python3', {words})\"""",
        "if %errorlevel%==0 exit /b 0",
        "echo Tools are locked after a friend's letter, and WSL did not answer. 1>&2",
        "exit /b 2", ""])


def _lock_command(folder):
    """Git Bash 和 PowerShell 都跑得動的寫法：Git Bash 會把單獨的 /C 改寫成 C:\\，寫成 /V:OFF/C 就不會。"""
    script = os.path.join(str(folder), LOCK_SCRIPT)
    try:
        script = subprocess.run(["wslpath", "-w", script], capture_output=True, text=True, timeout=5).stdout.strip() or script
    except (OSError, subprocess.SubprocessError):
        pass
    return f'cmd.exe /V:OFF/C "{script}"; exit $LASTEXITCODE'


def windows_locks_tools(folder):
    """Windows 版 Claude 這個帳號，擋工具的後備鎖有沒有裝好、是不是現在這一版。沒有就擋不住，朋友的信不能交給它。"""
    try:
        data = json.loads(Path(folder, "settings.json").read_text(encoding="utf-8-sig"))
        with open(Path(folder, LOCK_SCRIPT), encoding="ascii", newline="") as fh:
            if data.get("disableAllHooks") or fh.read() != _lock_script():
                return False
        command_ = _lock_command(folder)
        return any(h.get("command") == command_ and (h.get("timeout") or 0) >= LOCK_WAIT and not h.get("async") and not h.get("asyncRewake")
                   for g in data["hooks"]["PreToolUse"] if g.get("matcher", "") in ("", "*") for h in g.get("hooks", []))
    except (OSError, ValueError, AttributeError, TypeError, KeyError):
        return False


def _add_lock(folder, hooks):
    """把後備鎖補進 hooks；有改到回 True。"""
    script, want = Path(folder, LOCK_SCRIPT), {"type": "command", "command": _lock_command(folder), "timeout": LOCK_WAIT}
    text, changed = _lock_script().encode("ascii"), False
    if not script.exists() or script.read_bytes() != text:
        script.write_bytes(text)
        changed = True
    groups = hooks.setdefault("PreToolUse", [])
    plain = next((g for g in groups if g.get("matcher", "") in ("", "*")), None)
    if plain is None:
        groups.append(plain := {"hooks": []})
    if want in plain.setdefault("hooks", []):
        return changed
    for g in groups:                        # 舊的寫法換掉，不要留兩條
        g["hooks"] = [h for h in g.get("hooks", []) if LOCK_SCRIPT not in h.get("command", "")]
    plain["hooks"].append(want)
    return True


def add_windows_hooks(path):
    """補 Windows 版 Claude 的 settings.json。那份檔裡已經有經 wsl.exe 叫這套房間的 hook，就照抄那一行（可能指到使用者自己的橋接程式）；沒有才自己組。"""
    path = Path(path)
    renewed = _renew_windows_hooks(path)
    data = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    room = f"{ROOT / 'bin' / 'room'} hook"
    old = next((h["command"] for groups in (data.get("hooks") or {}).values() for g in groups for h in g.get("hooks", [])
                if "wsl.exe" in h.get("command", "") and (room in h["command"] or command() in h["command"])), None)
    said = add_hooks(path, old or windows_command(), lock=True)
    return f"{renewed}\n{said}" if renewed else said


def add_hooks(path, cmd, lock=False):
    """把房間 hook 補進一份 settings.json：別的 hook 和設定都留著，已經有的不重複加，改之前備份成 .bak。回傳給人看的一行。
    lock：另外補 Windows 版 Claude 的後備鎖。"""
    path = Path(path)
    data = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    hooks = data.setdefault("hooks", {})
    added, longer = [], []
    for event, extra in EVENTS.items():
        groups = hooks.setdefault(event, [])
        mine = _room_hooks(groups, cmd)
        if mine:
            for h in mine:                  # 舊版裝的等待時間太短（一天）：拉長
                if extra.get("asyncRewake") and (h.get("timeout") or 0) < extra["timeout"]:
                    h["timeout"] = extra["timeout"]
                    longer.append(event)
            continue
        hook = {"type": "command", "command": cmd, **extra}
        plain = next((g for g in groups if not g.get("matcher")), None)
        if plain is None:
            groups.append({"hooks": [hook]})
        else:
            plain.setdefault("hooks", []).append(hook)
        added.append(event)
    locked = lock and _add_lock(path.parent, hooks)
    if added or longer or locked:
        if path.exists():
            shutil.copy2(path, str(path) + ".bak")
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    said = ([tr("加了 {0}", tr('、').join(added))] if added else []) + ([tr("{0} 的等待時間拉長", tr('、').join(longer))] if longer else [])
    said += [tr("裝好收朋友來信要用的後備鎖")] if locked else []
    return tr("{0}：", path) + (tr("；").join(said) if said else tr("房間 hook 都已經在了"))


def install(folder):
    """room isolate-hooks：把房間 hook 寫進這個工作資料夾的 .claude/settings.json。讀不懂原本的檔就停，不動它。"""
    folder = os.path.abspath(os.path.expanduser(folder))
    if not os.path.isdir(folder):
        raise RuntimeError(tr("沒有這個資料夾：{0}", folder))
    path = Path(folder, ".claude", "settings.json")
    path.parent.mkdir(exist_ok=True)
    try:
        return add_hooks(path, command())
    except (ValueError, AttributeError, TypeError) as error:
        raise RuntimeError(tr("{0} 的格式讀不懂，沒有改它：{1}", path, error))
