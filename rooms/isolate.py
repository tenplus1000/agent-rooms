"""隔離開法：Claude 成員只吃自己工作資料夾的設定，不吃使用者層的 CLAUDE.md、記憶、hook、MCP。

成員設定（claude-members/<session>.json）的 isolated 是 true 時，背景那一輪（claude -p）和接回的視窗都帶這裡的參數與環境變數。
使用者層的 hook 也不載入，所以房間自己的 hook 要裝在工作資料夾（room isolate-hooks）。說明見 docs/isolated-members.md。
"""
import json
import os
import shlex
import shutil
from pathlib import Path

from rooms import paths
from rooms.i18n import tr

ROOT = Path(__file__).resolve().parent.parent
ENV = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}

# 房間 hook 的五個事件（contrib/add-room-hooks.py 裝到使用者層也用這份）。
# Stop／SessionStart 的 hook 在背景等房間，等到 timeout 就被 Claude Code 結束：之後視窗開著也叫不醒。
# 所以設到計時器容得下的最長（JavaScript 計時器上限約 24.8 天，超過會溢位變成馬上結束）。
WAIT = 2_000_000
EVENTS = {"UserPromptSubmit": {"timeout": 5}, "PostToolUse": {"timeout": 5}, "PreToolUse": {"timeout": 5},
          "Stop": {"timeout": WAIT, "asyncRewake": True}, "SessionStart": {"timeout": WAIT, "asyncRewake": True}}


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


def add_windows_hooks(path):
    """補 Windows 版 Claude 的 settings.json。那份檔裡已經有經 wsl.exe 叫這套房間的 hook，就照抄那一行（可能指到使用者自己的橋接程式）；沒有才自己組。"""
    path = Path(path)
    renewed = _renew_windows_hooks(path)
    data = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    room = f"{ROOT / 'bin' / 'room'} hook"
    old = next((h["command"] for groups in (data.get("hooks") or {}).values() for g in groups for h in g.get("hooks", [])
                if "wsl.exe" in h.get("command", "") and (room in h["command"] or command() in h["command"])), None)
    said = add_hooks(path, old or windows_command())
    return f"{renewed}\n{said}" if renewed else said


def add_hooks(path, cmd):
    """把房間 hook 補進一份 settings.json：別的 hook 和設定都留著，已經有的不重複加，改之前備份成 .bak。回傳給人看的一行。"""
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
    if added or longer:
        if path.exists():
            shutil.copy2(path, str(path) + ".bak")
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    said = ([tr("加了 {0}", tr('、').join(added))] if added else []) + ([tr("{0} 的等待時間拉長", tr('、').join(longer))] if longer else [])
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
