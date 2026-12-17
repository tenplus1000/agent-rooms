"""Claude Code 自己寫進對話紀錄、會影響使用者用法的東西。

1. 帳號擁有者紀錄（清掉）：Claude Code 會在紀錄裡寫 session-owner（這段對話屬於哪個帳號），開過 Remote Control
   的還有 bridge-session。之後用另一個帳號 resume，它讀到這些就擋下來，只給「離開／換登入／複製一份」。
   對話檔在本機、兩個帳號共用同一個 projects 資料夾，換帳號是使用者自己的選擇，所以對話沒人開著、閒置一陣子之後就把這兩種
   紀錄拿掉，下次用哪個帳號開都能接著用。拿掉的行連同行號存起來（保留 7 天），要還原照行號插回去。
   ROOMS_CLEAR_SESSION_OWNER=0 關掉（例如其中一個帳號是公司的，想留著這道檢查）。

2. 默默改掉的東西（回報）：工具被拿掉（deferred_tools_delta 的 removedNames）、內建子代理加進來
   （agent_listing_delta 的 builtInTypes）、紀錄裡出現沒看過的紀錄種類、新的版本號。第一次掃當基準不回報，
   之後同一件只報一次。2026-11-05 主對話的 WebFetch 被換成 web-fetch 子代理，紀錄裡當下就有
   removedNames: ["WebFetch"]，使用者一個月後才撞到。
"""
import glob
import json
import os
import re
import time

STRIP_PREFIXES = (b'{"type":"session-owner"', b'{"type":"bridge-session"')
IDLE = 10                  # 紀錄檔這麼久沒寫入、也沒有程式開著這個對話，才動它（使用者關掉換帳號重開大多在 30 秒內）
KEEP = 7 * 86400           # 拿掉的行留多久
STATE_DIR = os.path.expanduser(os.environ.get("ROOMS_STATE_DIR", "~/.local/state/agent-rooms"))
TYPE_AT_START = re.compile(rb'^\{"type":\s*"([A-Za-z0-9_-]+)"')
VERSION = re.compile(rb'"version":\s*"(\d+\.\d+\.\d+)"')


def enabled():
    return os.environ.get("ROOMS_CLEAR_SESSION_OWNER", "1").strip().lower() not in ("0", "off", "false", "no")


def files(homes):
    """各帳號的對話紀錄（不含子代理的）；兩個帳號共用資料夾時同一個檔只算一次。"""
    seen = {}
    for home in homes:
        for path in glob.glob(os.path.join(home, "projects", "*", "*.jsonl")):
            try:
                st = os.stat(path)
            except OSError:
                continue
            # 用檔案本身認（裝置＋inode）：兩個帳號的 projects 可能是掛載在一起的同一個資料夾，路徑不同、realpath 也不同
            seen.setdefault((st.st_dev, st.st_ino), path)
    return sorted(seen.values())


def _load(name, default):
    try:
        with open(os.path.join(STATE_DIR, name), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _save(name, data):
    os.makedirs(STATE_DIR, exist_ok=True)
    path = os.path.join(STATE_DIR, name)
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(path + ".tmp", path)


# ── 1. 清掉帳號擁有者紀錄 ──────────────────────────────

def strip_file(path, is_open, now=None):
    """閒置、沒人開著的對話：拿掉 session-owner／bridge-session 行。回拿掉幾行；沒動回 0；
    動到一半檔案被寫了就放棄（回 None，下一輪再試）。"""
    now = now or time.time()
    try:
        st = os.stat(path)
    except OSError:
        return None
    if now - st.st_mtime < IDLE or is_open(os.path.basename(path)[:-len(".jsonl")]):
        return None
    removed = []
    tmp = path + ".owner-strip.tmp"
    try:
        with open(path, "rb") as src, open(tmp, "wb") as out:
            for no, line in enumerate(src, 1):
                if line.startswith(STRIP_PREFIXES):
                    removed.append([no, line.decode("utf-8", "replace")])
                else:
                    out.write(line)
        if not removed:
            os.remove(tmp)
            return 0
        after = os.stat(path)
        if (after.st_size, after.st_mtime_ns) != (st.st_size, st.st_mtime_ns) or is_open(os.path.basename(path)[:-6]):
            os.remove(tmp)                 # 讀的時候有人寫進去：不換，下一輪再來
            return None
        os.makedirs(os.path.join(STATE_DIR, "owner-strip"), exist_ok=True)
        keep = os.path.join(STATE_DIR, "owner-strip", f"{os.path.basename(path)}.{int(now)}.removed.json")
        with open(keep, "w", encoding="utf-8") as fh:
            json.dump({"path": path, "removed": removed}, fh, ensure_ascii=False)
        os.chmod(tmp, st.st_mode & 0o7777)
        os.replace(tmp, path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))   # 不改修改時間：/resume 清單的順序照舊
        return len(removed)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return None


def restore(removed_json):
    """把拿掉的行照原本的行號插回去（反悔用）。"""
    with open(removed_json, encoding="utf-8") as fh:
        info = json.load(fh)
    path = info["path"]
    rows = {no: text for no, text in info["removed"]}
    tmp = path + ".restore.tmp"
    with open(path, "rb") as src, open(tmp, "wb") as out:
        no = 1
        for line in src:
            while no in rows:
                out.write(rows.pop(no).encode("utf-8")); no += 1
            out.write(line); no += 1
        for n in sorted(rows):
            out.write(rows[n].encode("utf-8"))
    os.replace(tmp, path)


def prune(now=None):
    now = now or time.time()
    for path in glob.glob(os.path.join(STATE_DIR, "owner-strip", "*.removed.json")):
        try:
            if now - os.path.getmtime(path) > KEEP:
                os.remove(path)
        except OSError:
            pass


def strip_all(homes, is_open, log=print, now=None):
    """掃一輪：上次看過、之後沒變的檔跳過。回 {檔名: 拿掉幾行}。"""
    if not enabled():
        return {}
    done = _load("owner-strip-seen.json", {})
    got = {}
    for path in files(homes):
        try:
            st = os.stat(path)
        except OSError:
            continue
        mark = [st.st_size, st.st_mtime_ns]
        if done.get(path) == mark:
            continue
        n = strip_file(path, is_open, now)
        if n is None:
            continue
        if n:
            got[path] = n
            log("拿掉帳號擁有者紀錄", os.path.basename(path), n, "行")
            st = os.stat(path)
        done[path] = [st.st_size, st.st_mtime_ns]
    _save("owner-strip-seen.json", done)
    prune(now)
    return got


# ── 2. 回報默默改掉的東西 ──────────────────────────────

def _changes_in(path, start):
    """從 start 讀到檔尾，回 (新的位置, [(種類, 內容, 版本, 時間)])。只看整行。"""
    found = []
    version = ""
    with open(path, "rb") as fh:
        fh.seek(start)
        pos = start
        for line in fh:
            if not line.endswith(b"\n"):
                break                                  # 還在寫的最後一行：下次再讀
            pos += len(line)
            m = VERSION.search(line) if b'"userType":' in line else None     # Claude Code 自己的版本（對話訊息上的），不是外掛或其他工具的
            if m:
                version = m.group(1).decode()
                found.append(("version", version, version, ""))
            m = TYPE_AT_START.match(line)
            if m:
                found.append(("record", m.group(1).decode(), version, ""))
            if b"deferred_tools_delta" in line or b"agent_listing_delta" in line:
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                a = o.get("attachment") if isinstance(o.get("attachment"), dict) else o
                when = o.get("timestamp", "")
                for name in a.get("removedNames") or ():
                    if name.startswith("mcp__"):
                        continue                       # MCP 伺服器斷線也會讓它的工具消失：不是 Claude Code 改的
                    found.append(("removed_tool", name, version or o.get("version", ""), when))
                for name in a.get("builtInTypes") or ():
                    found.append(("builtin_agent", name, version or o.get("version", ""), when))
    return pos, found


LABELS = {"removed_tool": "主對話的工具被拿掉", "builtin_agent": "加了內建子代理",
          "record": "紀錄裡出現新的紀錄種類", "version": "開始用新版本"}


def watch(homes, now=None):
    """掃新寫進來的部分。回這次第一次看到的變動 [(種類, 內容, 版本, 時間, 檔名)]；第一次跑只建基準、回空。"""
    state = _load("claude-watch.json", {})
    first = not state
    offsets = state.setdefault("offsets", {})
    known = {tuple(k) for k in state.get("known", [])}
    new = []
    for path in files(homes):
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        start = offsets.get(path, 0)
        if start > size:
            start = 0                                   # 檔案被改短了（例如拿掉擁有者紀錄）：從頭看，已知的不會重報
        if start == size:
            continue
        try:
            pos, found = _changes_in(path, start)
        except OSError:
            continue
        offsets[path] = pos
        for kind, what, version, when in found:
            key = (kind, what)
            if key in known:
                continue
            known.add(key)
            if not first:
                new.append((kind, what, version, when, os.path.basename(path)))
    state["known"] = sorted(known)
    _save("claude-watch.json", state)
    return new


def describe(changes):
    lines = ["（房間自動偵測 Claude Code 的變動，不是維修打的字）"]
    for kind, what, version, when, name in changes:
        extra = "".join([f"，版本 {version}" if version and kind != "version" else "", f"，{when[:16]}" if when else ""])
        lines.append(f"- {LABELS.get(kind, kind)}：{what}{extra}（紀錄檔 {name}）")
    if any(k == "removed_tool" for k, *_ in changes):
        lines.append("工具被拿掉時，先查 code.claude.com 的文件有沒有關掉的方法（例如 web-fetch 子代理用 permissions.deny 的 Agent(web-fetch) 關）。")
    return "\n".join(lines)
