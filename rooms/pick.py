"""room pick：在終端機裡挑一個這台的 Claude 對話接回（房間畫面上沒列的也找得到），像 claude --resume 的選單。

  room pick [--account 名稱] [--all]

- 列出這台的 Claude 對話（幾個帳號共用同一個 projects 資料夾時同一個檔只列一次），新到舊；
  預設只列目前資料夾對應的那個 project（跟 claude --resume 一樣），--all 列全部。
- 名稱：最後一個 custom-title，沒有就最後一個 ai-title，再沒有就第一句使用者的話。
  每個檔只讀開頭與結尾各一小段，結果快取起來（路徑＋大小＋修改時間），下次只讀有變的。
- 選好後只動選中的那一個：帳號紀錄原地改成要開的帳號、照同帳號／換帳號決定要不要 --remote-control，
  然後在這個終端機直接換成 `claude --resume <id>`。已經有程式開著那個對話就不開。
"""
import json
import os
import re
import sys
import time
import unicodedata

from rooms import claude_records, dispatch
from rooms.i18n import tr

EDGE = 256 * 1024          # 名稱只讀每個檔開頭、結尾各這麼多
CACHE_FILE = "pick-names.json"
NAME_LEN = 120


def project_name(cwd):
    """Claude Code 放這個資料夾對話的 project 資料夾名稱：英數字以外的字元都換成 -。"""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def conversations(homes, cwd=None, every=False):
    """[{path, session, size, mtime}]，新到舊。every=False 只列 cwd 對應的 project。只 stat，不讀內容。"""
    want = project_name(cwd or os.getcwd())
    rows = []
    for path in claude_records.files(homes):
        if not every and os.path.basename(os.path.dirname(path)) != want:
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        rows.append({"path": path, "session": os.path.basename(path)[:-len(".jsonl")],
                     "size": st.st_size, "mtime": st.st_mtime, "mtime_ns": st.st_mtime_ns})
    rows.sort(key=lambda r: r["mtime"], reverse=True)
    return rows


def _lines(blob, cut_head):
    """切成完整的行：最後沒有換行的半行丟掉；cut_head 再丟掉第一行（從檔案中間開始讀到的半行）。"""
    parts = blob.split(b"\n")
    parts.pop()
    if cut_head:
        parts = parts[1:]
    return [p for p in parts if p.strip()]


def _user_text(row):
    if row.get("type") != "user" or row.get("isMeta") or row.get("isSidechain"):
        return ""
    content = (row.get("message") or {}).get("content")
    if isinstance(content, list):
        content = " ".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    if not isinstance(content, str):
        return ""
    text = " ".join(content.split())
    if not text or text.startswith("<"):           # 指令、本機指令輸出、系統附加的提醒：不是使用者打的第一句
        return ""
    return text


def read_summary(path, size):
    """讀開頭與結尾各 EDGE，回 {"name", "cwd"}。"""
    found = {"custom-title": "", "ai-title": ""}
    first, cwd = "", ""
    with open(path, "rb") as fh:
        if size <= 2 * EDGE:
            chunks = [_lines(fh.read(), False)]
        else:
            head = fh.read(EDGE)
            fh.seek(size - EDGE)
            tail = fh.read(EDGE)
            chunks = [_lines(head, False), _lines(tail, True)]
        claude_records._drop_cache(fh.fileno())
    for n, lines in enumerate(chunks):
        for line in lines:
            if b"title" not in line and b'"user"' not in line and b'"cwd"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            kind = row.get("type")
            if kind == "custom-title" and str(row.get("customTitle") or "").strip():
                found["custom-title"] = str(row["customTitle"]).strip()
            elif kind == "ai-title" and str(row.get("aiTitle") or "").strip():
                found["ai-title"] = str(row["aiTitle"]).strip()
            if n == 0:
                cwd = cwd or row.get("cwd") or ""
                first = first or _user_text(row)
    name = found["custom-title"] or found["ai-title"] or first
    return {"name": name[:NAME_LEN], "cwd": cwd}


def summaries(rows, state_dir=None):
    """幫每一列補上 name、cwd。快取以路徑＋大小＋修改時間為鍵，沒變的不再讀檔。"""
    state_dir = state_dir or claude_records.STATE_DIR
    path = os.path.join(state_dir, CACHE_FILE)
    try:
        with open(path, encoding="utf-8") as fh:
            cache = json.load(fh)
    except (OSError, ValueError):
        cache = {}
    dirty = False
    for r in rows:
        mark = [r["size"], r["mtime_ns"]]
        hit = cache.get(r["path"])
        if not hit or hit.get("mark") != mark:
            try:
                got = read_summary(r["path"], r["size"])
            except OSError:
                got = {"name": "", "cwd": ""}
            hit = cache[r["path"]] = dict(got, mark=mark)
            dirty = True
        r["name"] = hit.get("name") or ""
        r["cwd"] = hit.get("cwd") or ""
    gone = [p for p in cache if not os.path.exists(p)]
    for p in gone:
        del cache[p]
    if dirty or gone:
        os.makedirs(state_dir, exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(cache, fh, ensure_ascii=False)
        os.replace(path + ".tmp", path)
    return rows


def age(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return tr("剛剛")
    if seconds < 3600:
        return tr("{0} 分鐘前", seconds // 60)
    if seconds < 86400:
        return tr("{0} 小時前", seconds // 3600)
    return tr("{0} 天前", seconds // 86400)


def human_size(n):
    for unit in ("B", "KB", "MB"):
        if n < 1024 or unit == "MB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n}B"


def width(text):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def clip(text, cols):
    """照終端機顯示寬度截斷（中文字佔兩格）。"""
    out, used = [], 0
    for c in text:
        w = 2 if unicodedata.east_asian_width(c) in "WF" else 1
        if used + w > cols:
            break
        out.append(c)
        used += w
    return "".join(out)


def label(row, now=None):
    name = row.get("name") or tr("（沒有名稱）")
    return f"{name}  ·  {age((now or time.time()) - row['mtime'])}  ·  {human_size(row['size'])}"


def matches(row, query):
    """打字篩選：空白隔開的每個詞都要出現在名稱或對話 id 裡（不分大小寫）。"""
    hay = (row.get("name", "") + " " + row["session"]).lower()
    return all(term in hay for term in query.lower().split())


class Picker:
    """選單的狀態（跟畫面分開，好測）：key() 回 "open"、"quit" 或 None。"""

    def __init__(self, rows):
        self.rows, self.query, self.at, self.top = rows, "", 0, 0

    @property
    def shown(self):
        return [r for r in self.rows if matches(r, self.query)]

    @property
    def current(self):
        shown = self.shown
        return shown[self.at] if shown else None

    def key(self, k):
        shown = self.shown
        if k in ("ESC",):
            return "quit"
        if k == "ENTER":
            return "open" if shown else None
        if k == "UP":
            self.at = max(0, self.at - 1)
        elif k == "DOWN":
            self.at = min(max(0, len(shown) - 1), self.at + 1)
        elif k == "PGUP":
            self.at = max(0, self.at - 10)
        elif k == "PGDN":
            self.at = min(max(0, len(shown) - 1), self.at + 10)
        elif k == "BACKSPACE":
            self.query = self.query[:-1]
            self.at = 0
        elif isinstance(k, str) and len(k) == 1 and k.isprintable():
            self.query += k
            self.at = 0
        return None


def _key_name(ch):
    import curses
    names = {curses.KEY_UP: "UP", curses.KEY_DOWN: "DOWN", curses.KEY_PPAGE: "PGUP", curses.KEY_NPAGE: "PGDN",
             curses.KEY_ENTER: "ENTER", curses.KEY_BACKSPACE: "BACKSPACE"}
    if isinstance(ch, int):
        return names.get(ch)
    return {"\x1b": "ESC", "\n": "ENTER", "\r": "ENTER", "\x7f": "BACKSPACE", "\b": "BACKSPACE"}.get(ch, ch)


def choose(rows, heading):
    """curses 選單：方向鍵上下選、打字篩選、Enter 開、Esc 離開。回選中的那一列或 None。"""
    import curses
    os.environ.setdefault("ESCDELAY", "25")          # Esc 不用等一秒才生效
    picker = Picker(rows)

    def run(screen):
        curses.curs_set(0)
        while True:
            screen.erase()
            h, w = screen.getmaxyx()
            screen.addstr(0, 0, clip(heading, w - 1), curses.A_BOLD)
            screen.addstr(1, 0, clip(tr("篩選：") + picker.query, w - 1))
            shown, room = picker.shown, max(1, h - 3)
            if picker.at < picker.top:
                picker.top = picker.at
            elif picker.at >= picker.top + room:
                picker.top = picker.at - room + 1
            if not shown:
                screen.addstr(3, 2, clip(tr("（沒有符合的對話）"), w - 3))
            now = time.time()
            for i, r in enumerate(shown[picker.top:picker.top + room]):
                mark = "❯ " if picker.top + i == picker.at else "  "
                screen.addstr(3 + i, 0, clip(mark + label(r, now), w - 1),
                              curses.A_REVERSE if picker.top + i == picker.at else 0)
            screen.refresh()
            try:
                ch = screen.get_wch()
            except curses.error:
                continue
            got = picker.key(_key_name(ch))
            if got == "open":
                return picker.current
            if got == "quit":
                return None

    return curses.wrapper(run)


def resolve_account(name):
    """--account 的名字 → 帳號資料夾。沒給就是預設帳號。名字照額度欄的叫法，也認 ROOMS_CLAUDE_HOMES 取的名字。"""
    if not name:
        return dispatch.CLAUDE_HOME
    home = dispatch.account_home("claude", name)
    if home:
        return home
    try:
        from rooms import quota
        rows = [r for r in quota.accounts() if r.get("kind") == "claude"]
    except Exception:
        rows = []
    for r in rows:
        if r.get("name") == name:
            return os.path.expanduser(r["home"])
    for n, home in dispatch.CLAUDE_NAMES.items():
        if name in (n, n.lstrip(".")):
            return home
    known = sorted({r["name"] for r in rows} | {n.lstrip(".") for n in dispatch.CLAUDE_NAMES})
    raise SystemExit(tr("沒有這個 Claude 帳號：{0}（這台有：{1}）", name, tr('、').join(known) or tr('只有預設帳號')))


def resume(row, home, execute=os.execvpe, out=print):
    """接回選中的那一個對話。已經有程式開著就印說明、回 1；否則改帳號紀錄、決定 RC，換成 claude --resume。"""
    session = row["session"]
    if dispatch.claude_alive(session):
        out(tr("「{0}」已經有程式開著了，不另外開（先關掉那個視窗再接回）。", row.get('name') or session))
        return 1
    got = dispatch.prepare_resume(row["path"], home, session)
    cwd = row.get("cwd")
    alone, alone_env = dispatch.isolation(session, cwd or os.getcwd())
    args = [dispatch.CLAUDE_BIN, "--resume", session] + alone + (["--remote-control"] if got["remote_control"] else [])
    env = dict(os.environ, **alone_env)
    if os.path.realpath(home) != os.path.realpath(dispatch.CLAUDE_HOME):
        env["CLAUDE_CONFIG_DIR"] = home
    else:
        env.pop("CLAUDE_CONFIG_DIR", None)
    if cwd and os.path.isdir(cwd) and os.path.realpath(cwd) != os.path.realpath(os.getcwd()):
        os.chdir(cwd)                                  # claude --resume 照目前資料夾找對話：換到它原本的資料夾
        out(tr("切到 {0}", cwd))
    if not got["same_account"]:
        out(tr("換了帳號：Remote Control 沒有自動打開，要用的話在對話裡打 /remote-control。"))
    args = dispatch.wrapped(args)                    # 包輸入外殼：房間的「立刻送」才打得進這個視窗
    execute(args[0], args, env)
    return 0


def main(account="", every=False, cwd=None, chooser=choose, execute=os.execvpe, out=print):
    home = resolve_account(account)
    homes = dispatch.claude_homes()
    if home not in homes:
        homes = homes + [home]
    rows = conversations(homes, cwd, every)
    if not rows:
        out(tr("這裡沒有 Claude 對話") + ("" if every else tr("（加 --all 列出全部資料夾的）")))
        return 1
    summaries(rows)
    where = tr("全部資料夾") if every else (cwd or os.getcwd())
    heading = tr("接回 Claude 對話（{0}，{1} 個）↑↓ 選・打字篩選・Enter 開・Esc 離開・帳號：{2}", where, len(rows), account or tr('預設'))
    picked = chooser(rows, heading)
    if not picked:
        return 0
    return resume(picked, home, execute=execute, out=out)


if __name__ == "__main__":
    sys.exit(main())
