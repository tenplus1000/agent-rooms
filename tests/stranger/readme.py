"""把 README 的安裝步驟讀成要跑的東西。指令從 README 原文拿，不在這裡抄一份：README 改了，檢查跑的就跟著改。

STEPS 只寫每一段指令「怎麼對待」：照跑、寫進檔案，或不跑和原因。README 多一段、少一段、換了順序，
就對不上、算檢查失敗，逼人決定新的那段該怎麼對待，不會默默漏掉。
"""
import re

START, END = "## 安裝", "### 選用設定"
CLONE_URL = "<這個 repo 的網址>"
# (第幾步, 那一段開頭, 怎麼對待, 不跑的原因)
STEPS = (
    ("2", "git clone", "run", ""),
    ("3", "ROOMS_USER_ID=", "env", ""),
    ("3", "python3 contrib/set-language.py zh", "run", ""),
    ("3", "docker compose up -d --build", "run", ""),
    ("3", "set -a; . ./local.env", "skip", "不用 Docker 的另一種裝法，跟上一段二選一"),
    ("4", "python3 contrib/add-room-hooks.py", "run", ""),
    ("5", "bin/rooms-dispatch", "foreground", ""),
    ("5", "mkdir -p ~/.config/systemd/user", "run", ""),
    ("5", "cp contrib/agent-rooms.dispatch.plist", "skip", "macOS 才有的步驟，要真人照手動清單走"),
    ("6", "cp contrib/rooms-local.service", "skip", "選用；README 寫「通常什麼都不用做」"),
    ("7", "printf '%s' '<你的 OpenRouter 金鑰>'", "skip", "要真的付費金鑰；README 寫不設也照常運作"),
)
# README 說「做完會看到」的字：檢查拿來比對的，README 裡一定要真的有寫
PROMISED = ("語言：中文，寫進", "healthy", '{"ok": true', "加了 UserPromptSubmit、PostToolUse", "加了房間工具（MCP）",
            "房間 hook 都已經在了", "房間工具已經在了", "本機小幫手跟著開了，127.0.0.1: 8777", "active (running)",
            "開一個新對話", "沒進房", "開視窗")


class Changed(Exception):
    """README 跟檢查對不上。"""


def install_section(text):
    if START + "\n" not in text or END not in text:
        raise Changed(f"README 找不到「{START}」到「{END}」這一段")
    return text.split(START + "\n", 1)[1].split(END, 1)[0]


def blocks(text):
    """安裝那一節的每段指令：[(第幾步, 指令)]。"""
    found, step, lines, indent = [], "", None, 0
    for line in install_section(text).splitlines():
        heading = re.match(r"### (\d+)\. ", line)
        if heading and lines is None:
            step = heading[1]
        if re.match(r"\s*```", line):
            if lines is None:
                lines, indent = [], len(line) - len(line.lstrip())
            else:
                found.append((step, "\n".join(lines)))
                lines = None
        elif lines is not None:
            lines.append(line[indent:])
    return found


def plan(text):
    """[{step, how, why, code}]；對不上丟 Changed。"""
    found = blocks(text)
    for n, (step, code) in enumerate(found):
        want = STEPS[n] if n < len(STEPS) else None
        if not want or want[0] != step or not code.startswith(want[1]):
            raise Changed(f"README 第 {step} 步這段指令，檢查還不知道怎麼對待（tests/stranger/readme.py 的 STEPS）：\n{code}")
    if len(found) < len(STEPS):
        raise Changed(f"README 少了一段指令：第 {STEPS[len(found)][0]} 步「{STEPS[len(found)][1]}」")
    for words in PROMISED:
        if words not in install_section(text):
            raise Changed(f"README 的安裝步驟沒有寫會看到「{words}」，檢查和 README 對不上")
    return [dict(step=s, how=how, why=why, code=code) for (s, _, how, why), (_, code) in zip(STEPS, found)]


def broken_links(text, exists):
    """README 裡指到 repo 檔案、但公開版沒有那個檔的連結。"""
    links = re.findall(r"\]\(([^)#\s]+)(?:#[^)\s]*)?\)", re.sub(r"```.*?```", "", text, flags=re.S))
    return sorted({p for p in links if not re.match(r"[a-z]+:", p) and not exists(p)})
