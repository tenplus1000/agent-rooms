"""對話名稱：成員在房間裡的名字照它在 Claude／Codex 裡的對話名稱（使用者手動改過就不動，見 core.set_auto_names）。

Claude（CLI、桌面版都一樣）：<帳號>/projects/*/<對話 id>.jsonl 裡
  custom-title（使用者 /rename 取的）→ agent-name（桌面版顯示的名字）→ ai-title（自動產生的標題），取最新的一筆；
  另外記第一次出現的 cwd（舊對話原本用工作資料夾名稱當名字，用來判斷那個名字是不是自動取的）。
Codex（CLI、桌面版）：<CODEX_HOME>/state_*.sqlite 的 threads 表：name（對話名稱）、cwd。
macOS、Linux 讀家目錄；WSL 另外讀 Windows 那邊桌面版的資料夾（/mnt/c/Users/<名字>/.claude、.codex）。
紀錄檔很大：記住每個檔讀到哪裡，之後只讀新加的部分。
"""
import glob
import json
import os
import sqlite3

from rooms import paths

TITLE_KINDS = (("custom-title", "customTitle"), ("agent-name", "agentName"), ("ai-title", "aiTitle"))
_seen = {}          # 紀錄檔路徑 → {"offset", "titles": {種類: 名稱}, "cwd"}


def claude_dirs(homes):
    """要找 Claude 紀錄的帳號資料夾：給的帳號，加上 WSL 上 Windows 桌面版的資料夾。"""
    dirs = list(homes)
    if paths.system() == "wsl":
        win = paths.windows_home()
        if win and os.path.isdir(os.path.join(str(win), ".claude")):
            dirs.append(os.path.join(str(win), ".claude"))
    return dirs


def codex_dirs(homes):
    dirs = list(homes)
    if paths.system() == "wsl":
        win = paths.windows_home()
        if win and os.path.isdir(os.path.join(str(win), ".codex")):
            dirs.append(os.path.join(str(win), ".codex"))
    return dirs


def _scan(path):
    """讀這個紀錄檔新加的部分，更新它的名稱與 cwd。"""
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    state = _seen.get(path)
    if state is None or size < state["offset"]:
        state = _seen[path] = {"offset": 0, "titles": {}, "cwd": ""}
    if size > state["offset"]:
        with open(path, "rb") as fh:
            fh.seek(state["offset"])
            chunk = fh.read(size - state["offset"])
        end = chunk.rfind(b"\n") + 1                  # 最後一行可能還沒寫完：下次再讀
        for line in chunk[:end].splitlines():
            if b'"cwd"' not in line and b"title" not in line and b"agent-name" not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            for kind, field in TITLE_KINDS:
                if row.get("type") == kind and str(row.get(field) or "").strip():
                    state["titles"][kind] = str(row[field]).strip()
            if not state["cwd"] and row.get("cwd"):
                state["cwd"] = row["cwd"]
        state["offset"] += end
    return state


def claude(sessions, homes):
    """{對話 id: (名稱或 "", cwd 或 "")}，只回找得到紀錄的。"""
    want, got = set(sessions), {}
    for base in claude_dirs(homes):
        for path in glob.glob(os.path.join(base, "projects", "*", "*.jsonl")):
            sid = os.path.basename(path)[:-6]
            if sid not in want or sid in got:
                continue
            state = _scan(path)
            if state is None:
                continue
            title = next((state["titles"][k] for k, _ in TITLE_KINDS if k in state["titles"]), "")
            got[sid] = (title, state["cwd"])
    return got


def codex(sessions, homes):
    """{對話 id: (名稱或 "", cwd 或 "")}，從每個帳號的 state_*.sqlite 讀（唯讀）。"""
    want, got = set(sessions), {}
    if not want:
        return got
    for base in codex_dirs(homes):
        for db in sorted(glob.glob(os.path.join(base, "state_*.sqlite"))):
            try:
                con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
                try:
                    rows = con.execute("select id, coalesce(name, ''), coalesce(cwd, '') from threads").fetchall()
                finally:
                    con.close()
            except sqlite3.Error:
                continue
            for tid, name, cwd in rows:
                if tid in want and (tid not in got or (name and not got[tid][0])):
                    got[tid] = (name.strip(), cwd)
    return got
